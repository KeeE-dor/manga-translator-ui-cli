"""Ultra-low-token Compact TSV manifest export, deduplication, and atomic JSON apply."""

from __future__ import annotations

import datetime as dt
import glob
import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.core.project import parse_pages_spec
from cli_anything.manga_translator.core.session import Session, _locked_save_json
from cli_anything.manga_translator.core.styles import apply_style_to_region, load_style_presets

_LEXICAL_CATEGORIES = frozenset({"Lu", "Ll", "Lt", "Lo"})
_DEDUP_ID_RE = re.compile(r"^D(\d+)$")
_PAGE_HEADER_RE = re.compile(r"^#P(\d+)$")
_STYLE_FIELDS = frozenset(
    {
        "font_family",
        "font_size",
        "font_color",
        "fg_colors",
        "stroke_color",
        "bg_colors",
        "stroke_width",
        "line_spacing",
        "letter_spacing",
        "direction",
        "alignment",
        "angle",
    }
)


_TRAILING_REMOVABLE_PUNCT_CHARS = ".。．｡︒﹒,，︐﹐‚„"
_TRAILING_CLOSERS = "\"'”’)]}）］】〉》」』"
_OPENCC_CACHE: dict[str, Any] = {}
_RESIDUAL_KANA_RE = re.compile(r"[\u3041-\u3096\u30A1-\u30FA]+")


def _panel_center_and_area(panel: tuple[int, int, int, int]) -> tuple[float, float, float]:
    x, y, w, h = panel
    return (x + w * 0.5, y + h * 0.5, float(max(0, w) * max(0, h)))


def _sort_panels_reading_order(
    panels: list[tuple[int, int, int, int]],
    *,
    right_to_left: bool = True,
) -> list[tuple[int, int, int, int]]:
    """Sort panel bounding boxes ``(x, y, w, h)`` in manga reading order using recursive XY-cut."""
    if len(panels) <= 1:
        return list(panels)

    boxes = [tuple(int(v) for v in p) for p in panels]  # type: ignore[misc]
    min_x = min(b[0] for b in boxes)
    max_x = max(b[0] + b[2] for b in boxes)
    min_y = min(b[1] for b in boxes)
    max_y = max(b[1] + b[3] for b in boxes)
    span_w = max(1, max_x - min_x)
    span_h = max(1, max_y - min_y)
    tol_y = min(12, int(0.02 * span_h))
    tol_x = min(12, int(0.02 * span_w))

    # 1. Try clean horizontal gutter cut (top-to-bottom).
    y_cuts = sorted({b[1] for b in boxes} | {b[1] + b[3] for b in boxes})
    best_h_split: tuple[list[tuple[int, int, int, int]], list[tuple[int, int, int, int]]] | None = None
    best_h_gap = float("-inf")
    for split_y in y_cuts:
        top = [b for b in boxes if (b[1] + b[3]) <= split_y + tol_y]
        bot = [b for b in boxes if b[1] >= split_y - tol_y]
        if not top or not bot:
            continue
        if len(top) + len(bot) != len(boxes):
            continue
        if len(set(top) & set(bot)) > 0:
            continue
        top_max = max(b[1] + b[3] for b in top)
        bot_min = min(b[1] for b in bot)
        gap = float(bot_min - top_max)
        if gap > best_h_gap:
            best_h_gap = gap
            best_h_split = (top, bot)

    if best_h_split is not None:
        top, bot = best_h_split
        return _sort_panels_reading_order(top, right_to_left=right_to_left) + _sort_panels_reading_order(
            bot, right_to_left=right_to_left
        )

    # 2. Try clean vertical gutter cut (RTL or LTR).
    x_cuts = sorted({b[0] for b in boxes} | {b[0] + b[2] for b in boxes})
    best_v_split: tuple[list[tuple[int, int, int, int]], list[tuple[int, int, int, int]]] | None = None
    best_v_gap = float("-inf")
    for split_x in x_cuts:
        left = [b for b in boxes if (b[0] + b[2]) <= split_x + tol_x]
        right = [b for b in boxes if b[0] >= split_x - tol_x]
        if not left or not right:
            continue
        if len(left) + len(right) != len(boxes):
            continue
        if len(set(left) & set(right)) > 0:
            continue
        left_max = max(b[0] + b[2] for b in left)
        right_min = min(b[0] for b in right)
        gap = float(right_min - left_max)
        if gap > best_v_gap:
            best_v_gap = gap
            best_v_split = (left, right)

    if best_v_split is not None:
        left, right = best_v_split
        first, second = (right, left) if right_to_left else (left, right)
        return _sort_panels_reading_order(first, right_to_left=right_to_left) + _sort_panels_reading_order(
            second, right_to_left=right_to_left
        )

    # 3. Fallback: band-RTL sorting by (cy, cx).
    if right_to_left:
        return sorted(
            boxes,
            key=lambda b: (
                round((b[1] + b[3] * 0.5) / max(1.0, float(span_h) * 0.15)),
                -(b[0] + b[2] * 0.5),
                b[1],
            ),
        )
    return sorted(
        boxes,
        key=lambda b: (
            round((b[1] + b[3] * 0.5) / max(1.0, float(span_h) * 0.15)),
            (b[0] + b[2] * 0.5),
            b[1],
        ),
    )


def detect_manga_panels(image_path: str | Path) -> list[tuple[int, int, int, int]]:
    """Detect manga panel bounding boxes ``(x, y, w, h)`` using white-gutter contours."""
    if not image_path:
        return []
    path = Path(image_path)
    if not path.is_file():
        return []
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception:
        return []

    try:
        raw_bytes = np.fromfile(str(path), dtype=np.uint8)
        if raw_bytes.size == 0:
            return []
        gray = cv2.imdecode(raw_bytes, cv2.IMREAD_GRAYSCALE)
        if gray is None or gray.size == 0:
            return []
        img_h, img_w = gray.shape[:2]
        page_area = float(img_w * img_h)
        if page_area <= 0:
            return []
        mask = ((gray < 240).astype(np.uint8)) * 255
        contours_info = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contours = contours_info[0] if len(contours_info) == 2 else contours_info[1]
        candidates: list[tuple[int, int, int, int]] = []
        for cnt in contours or []:
            x, y, w, h = cv2.boundingRect(cnt)
            if w < 20 or h < 20:
                continue
            area = float(w * h)
            if area < 0.02 * page_area or area > 0.92 * page_area:
                continue
            candidates.append((int(x), int(y), int(w), int(h)))

        candidates = list(dict.fromkeys(candidates))
        filtered: list[tuple[int, int, int, int]] = []
        for i, (x1, y1, w1, h1) in enumerate(candidates):
            r1, b1 = x1 + w1, y1 + h1
            contained = False
            for j, (x2, y2, w2, h2) in enumerate(candidates):
                if i == j:
                    continue
                r2, b2 = x2 + w2, y2 + h2
                if x2 <= x1 and y2 <= y1 and r2 >= r1 and b2 >= b1 and (w2 * h2) > (w1 * h1):
                    contained = True
                    break
            if not contained:
                filtered.append((x1, y1, w1, h1))

        if len(filtered) < 2:
            return []
        return filtered
    except Exception:
        return []


def _sort_valid_items_band_rtl(
    valid_items: list[tuple[int, float, float, float]],
    *,
    right_to_left: bool = True,
) -> list[int]:
    if not valid_items:
        return []
    heights_sorted = sorted(item[3] for item in valid_items)
    mid = len(heights_sorted) // 2
    if len(heights_sorted) % 2 == 1:
        median_h = heights_sorted[mid]
    else:
        median_h = (heights_sorted[mid - 1] + heights_sorted[mid]) * 0.5
    tol = max(45.0, median_h * 0.6) if median_h > 0 else 45.0

    by_y = sorted(valid_items, key=lambda item: (item[2], item[0]))

    bands: list[tuple[float, list[tuple[int, float, float, float]]]] = []
    for item in by_y:
        _idx, _cx, cy, _h = item
        if not bands:
            bands.append((cy, [item]))
            continue
        anchor_cy, members = bands[-1]
        if cy - anchor_cy <= tol:
            members.append(item)
        else:
            bands.append((cy, [item]))

    ordered: list[int] = []
    for _anchor_cy, members in bands:
        if right_to_left:
            members_sorted = sorted(members, key=lambda item: (-item[1], item[2], item[0]))
        else:
            members_sorted = sorted(members, key=lambda item: (item[1], item[2], item[0]))
        ordered.extend(item[0] for item in members_sorted)
    return ordered


def order_regions_for_reading(
    regions: list[dict[str, Any]],
    *,
    right_to_left: bool = True,
    image_path: str | Path | None = None,
    panels: list[tuple[int, int, int, int]] | None = None,
) -> list[int]:
    """Return a permutation of region indices ordered for natural manga reading.

    Computes each region's center ``(cx, cy)`` and height ``h`` from
    ``region["lines"]`` polygons (regions with missing/empty polygons are
    preserved in original index order at the end). Groups regions into
    horizontal bands using a dynamic y-tolerance
    ``tol = max(45.0, median_h * 0.6)``; within each band, sorts by ``cx``
    descending when ``right_to_left=True`` (ascending when ``False``).
    """
    valid_items: list[tuple[int, float, float, float]] = []
    invalid_indices: list[int] = []
    heights: list[float] = []

    for idx, reg in enumerate(regions):
        if not isinstance(reg, dict):
            invalid_indices.append(idx)
            continue
        lines = reg.get("lines")
        if not isinstance(lines, list) or not lines:
            invalid_indices.append(idx)
            continue
        xs: list[float] = []
        ys: list[float] = []
        for poly in lines:
            if not isinstance(poly, (list, tuple)):
                continue
            for pt in poly:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    try:
                        xs.append(float(pt[0]))
                        ys.append(float(pt[1]))
                    except (TypeError, ValueError):
                        continue
        if not xs or not ys:
            invalid_indices.append(idx)
            continue
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        cx = (min_x + max_x) * 0.5
        cy = (min_y + max_y) * 0.5
        h = max(0.0, max_y - min_y)
        valid_items.append((idx, cx, cy, h))
        heights.append(h)

    if not valid_items:
        return list(range(len(regions)))

    resolved_panels: list[tuple[int, int, int, int]] | None = None
    if panels is not None:
        resolved_panels = [tuple(int(v) for v in p) for p in panels]  # type: ignore[misc]
    elif image_path:
        resolved_panels = detect_manga_panels(image_path)

    if resolved_panels and len(resolved_panels) >= 2:
        sorted_panels = _sort_panels_reading_order(resolved_panels, right_to_left=right_to_left)
        panel_buckets: list[list[tuple[int, float, float, float]]] = [[] for _ in sorted_panels]
        unmatched: list[tuple[int, float, float, float]] = []
        pad = 4.0

        p_min_x = min(p[0] for p in sorted_panels)
        p_max_x = max(p[0] + p[2] for p in sorted_panels)
        p_min_y = min(p[1] for p in sorted_panels)
        p_max_y = max(p[1] + p[3] for p in sorted_panels)
        edge_dist_limit = max(120.0, 0.15 * float(max(p_max_x - p_min_x, p_max_y - p_min_y)))

        for item in valid_items:
            _idx, cx, cy, _h = item
            containing: list[tuple[float, int]] = []
            for p_idx, (px, py, pw, ph) in enumerate(sorted_panels):
                if (px - pad) <= cx <= (px + pw + pad) and (py - pad) <= cy <= (py + ph + pad):
                    containing.append((float(pw * ph), p_idx))
            if containing:
                containing.sort(key=lambda pair: (pair[0], pair[1]))
                panel_buckets[containing[0][1]].append(item)
                continue

            best_p = -1
            best_dist = float("inf")
            for p_idx, (px, py, pw, ph) in enumerate(sorted_panels):
                dx = max(float(px) - cx, 0.0, cx - float(px + pw))
                dy = max(float(py) - cy, 0.0, cy - float(py + ph))
                dist = (dx * dx + dy * dy) ** 0.5
                if dist < best_dist:
                    best_dist = dist
                    best_p = p_idx
            if best_p >= 0 and best_dist <= edge_dist_limit:
                panel_buckets[best_p].append(item)
            else:
                unmatched.append(item)

        ordered: list[int] = []
        for bucket in panel_buckets:
            if bucket:
                ordered.extend(_sort_valid_items_band_rtl(bucket, right_to_left=right_to_left))
        if unmatched:
            ordered.extend(_sort_valid_items_band_rtl(unmatched, right_to_left=right_to_left))
        ordered.extend(invalid_indices)
        return ordered

    ordered = _sort_valid_items_band_rtl(valid_items, right_to_left=right_to_left)
    ordered.extend(invalid_indices)
    return ordered


def load_context_size_default(repo_root: Optional[Path] = None) -> int:
    """Read ``cli.context_size`` from ``config/config.json`` (fallback ``3``, clamped ``>= 0``)."""
    try:
        from cli_anything.manga_translator.utils.manga_backend import find_repo_root

        root = repo_root if repo_root is not None else find_repo_root()
        cfg_path = root / "config" / "config.json"
        if cfg_path.is_file():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cli_cfg = data.get("cli")
                if isinstance(cli_cfg, dict) and "context_size" in cli_cfg:
                    val = cli_cfg.get("context_size")
                    if val is not None:
                        return max(0, int(val))
    except Exception:
        pass
    return 3


def build_prev_context_turns(
    project: dict[str, Any],
    before_page_idx: int,
    *,
    context_size: int = 3,
) -> list[dict[str, Any]]:
    """Return up to ``context_size`` most recent non-empty already-translated pages before ``before_page_idx``."""
    limit = max(0, int(context_size))
    if limit <= 0 or before_page_idx <= 0:
        return []
    pages = project.get("pages") or []
    upper = min(int(before_page_idx), len(pages))
    collected: list[dict[str, Any]] = []

    for pidx in range(upper - 1, -1, -1):
        page = pages[pidx]
        if not isinstance(page, dict):
            continue
        image_path = str(page.get("image_path") or "")
        json_path = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(image_path)
        if not json_path.is_file():
            continue
        try:
            _root, _img_key, _entry, regions = _read_page_json(json_path)
        except Exception:
            continue
        order = order_regions_for_reading(regions, image_path=image_path)
        rows: list[tuple[int, str, str]] = []
        for rid in order:
            if not (0 <= rid < len(regions)):
                continue
            reg = regions[rid]
            if not isinstance(reg, dict):
                continue
            src = str(reg.get("text") or "").strip()
            tr = str(reg.get("translation") or "").strip()
            if src and tr:
                rows.append((rid, src, tr))
        if not rows:
            continue
        user_tsv = format_compact_tsv({}, {pidx: [(rid, src) for rid, src, _tr in rows]})
        assistant_tsv = format_compact_tsv({}, {pidx: [(rid, tr) for rid, _src, tr in rows]})
        collected.append(
            {
                "page_index": pidx,
                "rows": rows,
                "user_tsv": user_tsv,
                "assistant_tsv": assistant_tsv,
            }
        )
        if len(collected) >= limit:
            break

    collected.reverse()
    return collected


def format_prev_context_block(turns: list[dict[str, Any]]) -> str:
    """Format previous context turns into a single-prompt reference block."""
    if not turns:
        return ""
    lines: list[str] = ["PREVIOUS PAGES CONTEXT (READ-ONLY, DO NOT RE-TRANSLATE; for speaker/tone/pronoun continuity):"]
    for turn in turns:
        pidx = turn.get("page_index")
        rows = turn.get("rows") or []
        if not rows:
            continue
        lines.append(f"[Page {pidx}]")
        for _rid, src, tr in rows:
            lines.append(f"- {escape_tsv_field(src)} => {escape_tsv_field(tr)}")
    return "\n".join(lines) if len(lines) > 1 else ""


def _split_text_tail(text: str) -> tuple[str, str]:
    value = str(text or "")
    end = len(value)
    while end > 0 and value[end - 1].isspace():
        end -= 1
    whitespace_suffix = value[end:]
    core = value[:end]
    close_start = len(core)
    while close_start > 0 and core[close_start - 1] in _TRAILING_CLOSERS:
        close_start -= 1
    return core[:close_start], core[close_start:] + whitespace_suffix


def _has_terminal_punctuation(text: str) -> bool:
    body, _suffix = _split_text_tail(text)
    if not body:
        return False
    last_char = body[-1]
    if last_char in _TRAILING_REMOVABLE_PUNCT_CHARS:
        return True
    return unicodedata.category(last_char).startswith("P")


def _remove_trailing_period(source_text: str, translation_text: str) -> str:
    translation = str(translation_text or "")
    if not translation or _has_terminal_punctuation(source_text):
        return translation
    body, suffix = _split_text_tail(translation)
    if not body or body[-1] not in _TRAILING_REMOVABLE_PUNCT_CHARS:
        return translation
    if len(body) >= 2 and body[-2] in _TRAILING_REMOVABLE_PUNCT_CHARS:
        return translation
    return body[:-1] + suffix


def _convert_zh_script(text: str, mode: str) -> str:
    if not text:
        return text
    converter = _OPENCC_CACHE.get(mode)
    if converter is None:
        try:
            import opencc  # type: ignore

            converter = opencc.OpenCC(mode)
            _OPENCC_CACHE[mode] = converter
        except Exception:
            return text
    try:
        return converter.convert(text)
    except Exception:
        return text


def _load_postprocess_flags() -> tuple[bool, bool, bool]:
    """Read (remove_trailing_period, convert_to_simplified, convert_to_traditional) from config.json."""
    try:
        from cli_anything.manga_translator.utils.manga_backend import find_repo_root

        repo_root = find_repo_root()
        cfg_path = repo_root / "config" / "config.json"
        if not cfg_path.is_file():
            cfg_path = repo_root / "config" / "config-example.json"
        if cfg_path.is_file():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            tr = data.get("translator") if isinstance(data, dict) else {}
            if isinstance(tr, dict):
                return (
                    bool(tr.get("remove_trailing_period", False)),
                    bool(tr.get("convert_to_simplified", False)),
                    bool(tr.get("convert_to_traditional", False)),
                )
    except Exception:
        pass
    return (False, False, False)


def clean_translation_text(
    source_text: str,
    translation_text: str,
    *,
    remove_trailing_period: bool = False,
    convert_to_simplified: bool = False,
    convert_to_traditional: bool = False,
) -> str:
    """Apply configured post-translation cleanup (t2s/s2t and trailing period removal)."""
    result = str(translation_text or "")
    if convert_to_simplified and not convert_to_traditional:
        result = _convert_zh_script(result, "t2s")
    elif convert_to_traditional:
        result = _convert_zh_script(result, "s2t")
    if remove_trailing_period:
        result = _remove_trailing_period(source_text, result)
    return result


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def get_work_json_path(image_path: str) -> Path:
    """Return the canonical ``manga_translator_work/json/<stem>_translations.json`` path."""
    img = Path(image_path).expanduser().resolve()
    canonical = img.parent / "manga_translator_work" / "json" / f"{img.stem}_translations.json"
    if canonical.is_file():
        return canonical
    legacy = img.parent / f"{img.stem}_translations.json"
    if legacy.is_file():
        return legacy
    return canonical


def get_original_txt_paths(image_path: str) -> list[Path]:
    """Return existing ``manga_translator_work/originals/<stem>_original.*`` files for an image."""
    img = Path(image_path).expanduser().resolve()
    originals_dir = img.parent / "manga_translator_work" / "originals"
    if not originals_dir.is_dir():
        return []
    hits = sorted(originals_dir.glob(f"{glob.escape(img.stem)}_original.*"))
    return [p for p in hits if p.is_file()]


def is_punctuation_only(text: str) -> bool:
    """Return True if ``text`` has no lexical letters (CJK, Kana, Hangul, Latin, etc.).

    Whitespace, digits, punctuation, symbols, and prolonged sound marks alone
    (e.g. ``…``, ``！？``, ``♡``, ``——``, ``...``, ``01``, ``♪``, ``★``, ``!?``, ``・``)
    return True and are candidates for passthrough.
    """
    stripped = str(text or "").strip()
    if not stripped:
        return True
    for ch in stripped:
        if unicodedata.category(ch) in _LEXICAL_CATEGORIES:
            return False
    return True


def _normalize_source_text(text: str) -> str:
    """Normalize line endings and outer whitespace for cross-page deduplication."""
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def escape_tsv_field(text: str) -> str:
    """Escape multiline text and tabs so every TSV row stays strictly single-line."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return normalized.replace("\t", " ").replace("\n", "\\n")


def unescape_tsv_field(text: str) -> str:
    """Restore literal ``\\n`` escapes back into newline characters."""
    return str(text or "").replace("\\n", "\n")


def format_compact_tsv(
    dedup_texts: dict[str, str],
    page_entries: dict[int, list[tuple[int, str]]],
    *,
    dedup_line_counts: Optional[dict[str, int]] = None,
    page_line_counts: Optional[dict[int, dict[int, int]]] = None,
) -> str:
    """Format deduplicated entries and per-page rows into Compact TSV text.

    When ``dedup_line_counts`` or ``page_line_counts`` is provided, emits an
    ``L<n>`` column indicating ``original_region_count`` for semantic ``[BR]``
    line-break guidance.
    """
    use_lines = dedup_line_counts is not None or page_line_counts is not None
    lines: list[str] = []
    if dedup_texts:
        lines.append("#D")
        for did, text in dedup_texts.items():
            if use_lines:
                lc = max(1, int((dedup_line_counts or {}).get(did, 1)))
                lines.append(f"{did}\tL{lc}\t{escape_tsv_field(text)}")
            else:
                lines.append(f"{did}\t{escape_tsv_field(text)}")
    for page_idx in sorted(page_entries.keys()):
        rows = page_entries[page_idx]
        if not rows:
            continue
        lines.append(f"#P{page_idx}")
        p_counts = (page_line_counts or {}).get(page_idx) or {}
        for region_id, text in rows:
            if use_lines:
                lc = max(1, int(p_counts.get(region_id, 1)))
                lines.append(f"{region_id}\tL{lc}\t{escape_tsv_field(text)}")
            else:
                lines.append(f"{region_id}\t{escape_tsv_field(text)}")
    return "\n".join(lines)


def _read_page_json(json_path: Path) -> tuple[dict[str, Any], str, dict[str, Any], list[dict[str, Any]]]:
    """Load a page ``*_translations.json`` file returning root, image_key, entry, and regions."""
    with open(json_path, "r", encoding="utf-8") as handle:
        root = json.load(handle)
    if not isinstance(root, dict) or not root:
        raise ValueError(f"Invalid translations JSON: {json_path}")
    image_key = next(iter(root.keys()))
    entry = root[image_key]
    if isinstance(entry, list):
        entry = {"regions": entry}
        root[image_key] = entry
    if not isinstance(entry, dict):
        raise ValueError(f"Invalid image entry in JSON: {json_path}")
    regions = entry.get("regions")
    if not isinstance(regions, list):
        raise ValueError(f"Missing 'regions' list in JSON: {json_path}")
    return root, image_key, entry, regions


def _is_page_font_scaling_locked(entry: dict[str, Any]) -> bool:
    """Return True if a manual editor flag locks ``skip_font_scaling`` on this page."""
    return bool(
        entry.get("editor_locked")
        or entry.get("skip_font_scaling_locked")
        or entry.get("lock_font_scaling")
        or entry.get("manual_font_scaling_locked")
    )


def export_manifest(
    project: dict[str, Any],
    *,
    pages_spec: Optional[str] = None,
    untranslated_only: bool = True,
    dedup: bool = True,
    skip_punct: bool = True,
    with_meta: bool = False,
) -> dict[str, Any]:
    """Export minimal, mask-free translation entries as Compact TSV + dedup metadata.

    Updates ``project["dedup_state"]`` in place so a subsequent ``text apply`` call can
    expand ``#D`` entries and fill punctuation passthrough bubbles without extra files.
    """
    pages = project.get("pages") or []
    selected_indices = parse_pages_spec(pages_spec, len(pages))

    candidates: list[tuple[int, int, str, dict[str, Any]]] = []
    punct_passthrough: dict[str, str] = {}
    meta_by_page: dict[str, list[dict[str, Any]]] = {}

    for page_idx in selected_indices:
        page = pages[page_idx]
        image_path = page.get("image_path", "")
        json_path = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(image_path)
        if not json_path.is_file():
            continue
        _root, _img_key, _entry, regions = _read_page_json(json_path)
        page_meta: list[dict[str, Any]] = []

        for region_id in order_regions_for_reading(regions, image_path=image_path):
            if not (0 <= region_id < len(regions)):
                continue
            region = regions[region_id]
            if not isinstance(region, dict):
                continue
            src_text = str(region.get("text") or "")
            existing_trans = str(region.get("translation") or "").strip()
            if untranslated_only and existing_trans:
                continue
            if not src_text.strip():
                continue

            if skip_punct and is_punctuation_only(src_text):
                punct_passthrough[f"{page_idx}:{region_id}"] = src_text
                continue

            candidates.append((page_idx, region_id, src_text, region))
            if with_meta:
                page_meta.append(
                    {
                        "region_id": region_id,
                        "direction": region.get("direction", "auto"),
                        "angle": region.get("angle", 0),
                        "font_size": region.get("font_size"),
                        "char_len": len(src_text.strip()),
                    }
                )
        if with_meta and page_meta:
            meta_by_page[str(page_idx)] = page_meta

    dedup_map: dict[str, list[list[int]]] = {}
    dedup_texts: dict[str, str] = {}
    dedup_line_counts: dict[str, int] = {}
    norm_to_did: dict[str, str] = {}

    if dedup:
        counts: dict[str, int] = {}
        first_sample: dict[str, str] = {}
        first_lines: dict[str, int] = {}
        for _pidx, _rid, src_text, reg in candidates:
            norm = _normalize_source_text(src_text)
            counts[norm] = counts.get(norm, 0) + 1
            first_sample.setdefault(norm, src_text.strip())
            reg_lines = reg.get("lines")
            lc = len(reg_lines) if isinstance(reg_lines, list) and reg_lines else 1
            first_lines.setdefault(norm, lc)

        dedup_counter = 0
        for _pidx, _rid, src_text, _reg in candidates:
            norm = _normalize_source_text(src_text)
            if counts[norm] >= 2 and norm not in norm_to_did:
                did = f"D{dedup_counter}"
                dedup_counter += 1
                norm_to_did[norm] = did
                dedup_texts[did] = first_sample[norm]
                dedup_line_counts[did] = first_lines.get(norm, 1)
                dedup_map[did] = []

    page_entries: dict[int, list[tuple[int, str]]] = {}
    page_line_counts: dict[int, dict[int, int]] = {}
    dedup_saved_regions = 0
    for page_idx, region_id, src_text, reg in candidates:
        norm = _normalize_source_text(src_text)
        reg_lines = reg.get("lines")
        lc = len(reg_lines) if isinstance(reg_lines, list) and reg_lines else 1
        if dedup and norm in norm_to_did:
            did = norm_to_did[norm]
            dedup_map[did].append([page_idx, region_id])
            dedup_saved_regions += 1
        else:
            page_entries.setdefault(page_idx, []).append((region_id, src_text.strip()))
            page_line_counts.setdefault(page_idx, {})[region_id] = lc

    tsv = format_compact_tsv(dedup_texts, page_entries)
    project["dedup_state"] = {
        "dedup_map": dedup_map,
        "dedup_texts": dedup_texts,
        "punct_passthrough": punct_passthrough,
        "last_exported_at": _utc_now_iso(),
    }

    result: dict[str, Any] = {
        "ok": True,
        "pages": selected_indices,
        "total_candidates": len(candidates),
        "dedup_count": len(dedup_texts),
        "dedup_saved_regions": max(0, dedup_saved_regions - len(dedup_texts)),
        "punct_skipped": len(punct_passthrough),
        "dedup_map": dedup_map,
        "dedup_texts": dedup_texts,
        "punct_passthrough": punct_passthrough,
        "tsv": tsv,
        "entries": {
            "dedup": dedup_texts,
            "dedup_lines": dedup_line_counts,
            "pages": {
                str(pidx): [
                    {"id": rid, "text": txt, "lines": (page_line_counts.get(pidx) or {}).get(rid, 1)}
                    for rid, txt in rows
                ]
                for pidx, rows in sorted(page_entries.items())
            },
        },
    }
    if with_meta:
        result["meta"] = meta_by_page
    return result


def _coerce_entry_dict(value: Any) -> dict[str, Any]:
    """Normalize a JSON patch entry (string or dict) into a standard dict."""
    if isinstance(value, str):
        return {"translation": unescape_tsv_field(value)}
    if isinstance(value, dict):
        item = dict(value)
        if "translation" in item and isinstance(item["translation"], str):
            item["translation"] = unescape_tsv_field(item["translation"])
        return item
    return {"translation": str(value)}


def parse_patch_text(content: str) -> dict[str, Any]:
    """Parse either Compact TSV or JSON patch content into normalized dedup/page updates.

    TSV supports optional third-column style preset names (``id<TAB>translation<TAB>preset``).
    Literal ``\\n`` sequences are unescaped into real newlines.
    """
    stripped = str(content or "").lstrip("\ufeff").strip()
    dedup_out: dict[str, dict[str, Any]] = {}
    pages_out: dict[int, dict[int, dict[str, Any]]] = {}

    if not stripped:
        return {"dedup": dedup_out, "pages": pages_out}

    if stripped.startswith("{") or stripped.startswith("["):
        data = json.loads(stripped)
        if isinstance(data, dict):
            if "dedup" in data and isinstance(data["dedup"], dict):
                for did, val in data["dedup"].items():
                    dedup_out[str(did).strip()] = _coerce_entry_dict(val)
            if "pages" in data and isinstance(data["pages"], dict):
                for pkey, regions_map in data["pages"].items():
                    page_idx = int(pkey)
                    if isinstance(regions_map, dict):
                        for rkey, val in regions_map.items():
                            pages_out.setdefault(page_idx, {})[int(rkey)] = _coerce_entry_dict(val)
                    elif isinstance(regions_map, list):
                        for row in regions_map:
                            if isinstance(row, dict) and "id" in row:
                                pages_out.setdefault(page_idx, {})[int(row["id"])] = _coerce_entry_dict(row)
            if "translations" in data and isinstance(data["translations"], list):
                for row in data["translations"]:
                    if not isinstance(row, dict):
                        continue
                    raw_id = str(row.get("id", "")).strip()
                    if _DEDUP_ID_RE.match(raw_id):
                        dedup_out[raw_id] = _coerce_entry_dict(row)
                    elif ":" in raw_id:
                        p_str, r_str = raw_id.split(":", 1)
                        pages_out.setdefault(int(p_str), {})[int(r_str)] = _coerce_entry_dict(row)
            for key, val in data.items():
                if key in {"dedup", "pages", "translations"}:
                    continue
                k_str = str(key).strip()
                if _DEDUP_ID_RE.match(k_str):
                    dedup_out[k_str] = _coerce_entry_dict(val)
                elif ":" in k_str:
                    p_str, r_str = k_str.split(":", 1)
                    if p_str.isdigit() and r_str.isdigit():
                        pages_out.setdefault(int(p_str), {})[int(r_str)] = _coerce_entry_dict(val)
        return {"dedup": dedup_out, "pages": pages_out}

    mode: Optional[str] = None
    current_page: Optional[int] = None
    for raw_line in stripped.splitlines():
        line = raw_line.strip("\r")
        if not line.strip():
            continue
        if line.strip().startswith("//") or line.strip().startswith("# "):
            continue
        if line.strip() == "#D":
            mode = "dedup"
            current_page = None
            continue
        page_match = _PAGE_HEADER_RE.match(line.strip())
        if page_match:
            mode = "page"
            current_page = int(page_match.group(1))
            pages_out.setdefault(current_page, {})
            continue

        parts = line.split("\t")
        if len(parts) < 2:
            continue
        raw_id = parts[0].strip()
        # Tolerate models accidentally echoing the optional L<n> line-count column.
        if len(parts) >= 3 and re.match(r"^L\d+$", parts[1].strip()):
            translation = unescape_tsv_field(parts[2])
            preset_col = parts[3].strip() if len(parts) >= 4 else ""
        else:
            translation = unescape_tsv_field(parts[1])
            preset_col = parts[2].strip() if len(parts) >= 3 else ""
        entry: dict[str, Any] = {"translation": translation}
        if preset_col:
            entry["style_preset"] = preset_col

        if _DEDUP_ID_RE.match(raw_id) or mode == "dedup":
            dedup_out[raw_id] = entry
        elif mode == "page" and current_page is not None and raw_id.isdigit():
            pages_out.setdefault(current_page, {})[int(raw_id)] = entry
        elif ":" in raw_id:
            p_str, r_str = raw_id.split(":", 1)
            if p_str.isdigit() and r_str.isdigit():
                pages_out.setdefault(int(p_str), {})[int(r_str)] = entry

    return {"dedup": dedup_out, "pages": pages_out}


def apply_translations(
    project: dict[str, Any],
    patch: dict[str, Any],
    *,
    keep_original_txt: bool = False,
    styles_presets: Optional[dict[str, dict[str, Any]]] = None,
    session: Optional[Session] = None,
    postprocess: bool = True,
) -> dict[str, Any]:
    """Expand dedup/punctuation mappings and atomically write translations to page JSONs.

    Preserves all mask and editor overlay fields (``mask_raw``, ``mask_is_refined``,
    ``paint_overlay``, ``stamp_overlay``, ``paste_overlays``, image dimensions, etc.).
    Removes stale ``originals/<stem>_original.*`` files unless ``keep_original_txt=True``.
    """
    dedup_state = project.get("dedup_state") or {}
    dedup_map: dict[str, list[list[int]]] = dedup_state.get("dedup_map") or {}
    punct_map: dict[str, str] = dedup_state.get("punct_passthrough") or {}

    presets = styles_presets if styles_presets is not None else load_style_presets()
    rm_period, to_simp, to_trad = _load_postprocess_flags() if postprocess else (False, False, False)

    per_page_updates: dict[int, dict[int, dict[str, Any]]] = {}
    dedup_expanded = 0
    missing: list[str] = []

    patch_dedup = patch.get("dedup") or {}
    for did, targets in dedup_map.items():
        if did not in patch_dedup:
            missing.append(did)
            continue
        entry = patch_dedup[did]
        for pair in targets:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            pidx, rid = int(pair[0]), int(pair[1])
            per_page_updates.setdefault(pidx, {})[rid] = dict(entry)
            dedup_expanded += 1

    # Also allow explicit page entries to override dedup entries cleanly.
    patch_pages = patch.get("pages") or {}
    for pidx_raw, region_updates in patch_pages.items():
        pidx = int(pidx_raw)
        for rid_raw, entry in (region_updates or {}).items():
            rid = int(rid_raw)
            per_page_updates.setdefault(pidx, {})[rid] = dict(entry)

    punct_targets: dict[int, dict[int, str]] = {}
    for key, text in punct_map.items():
        if ":" not in key:
            continue
        p_str, r_str = key.split(":", 1)
        if p_str.isdigit() and r_str.isdigit():
            punct_targets.setdefault(int(p_str), {})[int(r_str)] = text

    pages = project.get("pages") or []
    touched_indices = sorted(set(per_page_updates.keys()) | set(punct_targets.keys()))

    json_paths_to_snapshot: list[Path] = []
    for pidx in touched_indices:
        if 0 <= pidx < len(pages):
            page = pages[pidx]
            jp = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(page["image_path"])
            if jp.is_file():
                json_paths_to_snapshot.append(jp)
    if session is not None and json_paths_to_snapshot:
        session.snapshot("text_apply", page_files=json_paths_to_snapshot)

    pages_updated = 0
    regions_updated = 0
    punct_filled = 0
    original_txt_removed = 0

    for pidx in touched_indices:
        if not (0 <= pidx < len(pages)):
            missing.append(f"page:{pidx}")
            continue
        page = pages[pidx]
        image_path = page.get("image_path", "")
        json_path = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(image_path)
        if not json_path.is_file():
            missing.append(f"json:{pidx}")
            continue

        root, _img_key, entry, regions = _read_page_json(json_path)
        page_changed = False

        for rid, upd in sorted((per_page_updates.get(pidx) or {}).items()):
            if not (0 <= rid < len(regions)) or not isinstance(regions[rid], dict):
                missing.append(f"{pidx}:{rid}")
                continue
            region = regions[rid]
            if "translation" in upd:
                cleaned = clean_translation_text(
                    str(region.get("text") or ""),
                    str(upd["translation"]),
                    remove_trailing_period=rm_period,
                    convert_to_simplified=to_simp,
                    convert_to_traditional=to_trad,
                )
                region["translation"] = cleaned
            preset_name = upd.get("style_preset")
            if preset_name and preset_name in presets:
                apply_style_to_region(region, presets[preset_name])
            style_patch = {k: v for k, v in upd.items() if k in _STYLE_FIELDS}
            if style_patch:
                apply_style_to_region(region, style_patch)
            regions_updated += 1
            page_changed = True

        for rid, punct_text in sorted((punct_targets.get(pidx) or {}).items()):
            if rid in (per_page_updates.get(pidx) or {}):
                continue
            if not (0 <= rid < len(regions)) or not isinstance(regions[rid], dict):
                continue
            region = regions[rid]
            if not str(region.get("translation") or "").strip():
                region["translation"] = punct_text
                punct_filled += 1
                page_changed = True

        if page_changed:
            if not _is_page_font_scaling_locked(entry):
                entry["skip_font_scaling"] = False
            entry["skip_text_replacements"] = False
            _locked_save_json(json_path, root, ensure_ascii=False, indent=2)
            pages_updated += 1

            translated_count = sum(
                1 for reg in regions if isinstance(reg, dict) and str(reg.get("translation") or "").strip()
            )
            page["json_path"] = str(json_path)
            if regions and translated_count == len(regions):
                page["status"] = "translated"
            elif translated_count > 0:
                page["status"] = "partial"

        if not keep_original_txt and image_path:
            for orig_txt in get_original_txt_paths(image_path):
                try:
                    orig_txt.unlink()
                    original_txt_removed += 1
                except OSError:
                    pass

    project["updated_at"] = _utc_now_iso()
    return {
        "ok": True,
        "pages_updated": pages_updated,
        "regions_updated": regions_updated,
        "dedup_expanded": dedup_expanded,
        "punct_filled": punct_filled,
        "original_txt_removed": original_txt_removed,
        "missing": missing,
    }


def audit_project_translations(
    project: dict[str, Any],
    *,
    target_lang: str = "CHS",
    page_indices: Optional[list[int]] = None,
) -> dict[str, Any]:
    """Audit translated regions for empty translations and residual Japanese kana."""
    pages = project.get("pages") or []
    if page_indices is None:
        selected = list(range(len(pages)))
    else:
        selected = [int(i) for i in page_indices if 0 <= int(i) < len(pages)]

    norm_target = str(target_lang or "CHS").strip().upper()
    skip_kana_check = norm_target in {"JPN", "JA", "JP", "JAPANESE"}

    pages_checked = 0
    pages_skipped_missing_json = 0
    regions_checked = 0
    empty_count = 0
    residual_kana_count = 0
    issues: list[dict[str, Any]] = []

    for pidx in selected:
        page = pages[pidx]
        if not isinstance(page, dict):
            continue
        image_path = str(page.get("image_path") or "")
        json_path = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(image_path)
        if not json_path.is_file():
            pages_skipped_missing_json += 1
            continue
        try:
            _root, _img_key, _entry, regions = _read_page_json(json_path)
        except Exception:
            continue
        pages_checked += 1
        for rid, reg in enumerate(regions):
            if not isinstance(reg, dict):
                continue
            src = str(reg.get("text") or "").strip()
            if not src or is_punctuation_only(src):
                continue
            regions_checked += 1
            trans = str(reg.get("translation") or "").strip()
            if not trans:
                empty_count += 1
                issues.append(
                    {
                        "page_index": pidx,
                        "region_id": rid,
                        "kind": "empty_translation",
                        "source": src,
                    }
                )
            elif not skip_kana_check:
                matches = _RESIDUAL_KANA_RE.findall(trans)
                if matches:
                    residual_kana_count += 1
                    issues.append(
                        {
                            "page_index": pidx,
                            "region_id": rid,
                            "kind": "residual_kana",
                            "source": src,
                            "translation": trans,
                            "kana_matches": matches,
                        }
                    )

    total_issues = empty_count + residual_kana_count
    return {
        "ok": total_issues == 0,
        "target_lang": norm_target,
        "pages_checked": pages_checked,
        "pages_skipped_missing_json": pages_skipped_missing_json,
        "regions_checked": regions_checked,
        "empty_count": empty_count,
        "residual_kana_count": residual_kana_count,
        "total_issues": total_issues,
        "issues": issues,
    }
