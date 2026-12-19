"""Zero-popup GemLatch delegation translator for Compact TSV manga manifests."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.core.glossary import (
    SessionGlossary,
    load_extract_glossary_default,
    parse_new_terms_block,
)
from cli_anything.manga_translator.core.manifest import (
    build_prev_context_turns,
    format_compact_tsv,
    format_prev_context_block,
    load_context_size_default,
    parse_patch_text,
)
from cli_anything.manga_translator.utils.manga_backend import (
    find_gemlatch_binary,
    find_repo_root,
)

_START_MARKER = "<<<TRANSLATIONS_START>>>"
_END_MARKER = "<<<TRANSLATIONS_END>>>"
_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n(.*?)\n```\s*$", re.DOTALL)

_EXIT_CODE_LABELS: dict[int, str] = {
    4: "needs_human",
    10: "gateway_unreachable",
    12: "cdp_unavailable",
    13: "gate_mismatch",
    15: "rate_limited",
}

_HARD_FATAL_EXIT_CODES = frozenset({4, 10, 12, 13, 15})
_REFUSAL_PATTERN = re.compile(
    r"(cannot fulfill|can't fulfill|unable to fulfill|cannot translate|can't translate|"
    r"unable to translate|content policy|safety policy|safety filter|safety guidelines|"
    r"violates? (?:our|my|the) (?:policy|guidelines)|blocked by safety|"
    r"permission_denied|guardian_agent_3p_mcp_sensitive_info_policy|"
    r"sexually explicit|not able to help with|i must refuse|i cannot assist|"
    r"无法翻译|不能翻译|无法满足|无法处理|无法协助|触发审核|内容审核|违反.*政策|违反.*准则|不适当内容|涉黄|安全策略|被拦截)",
    re.IGNORECASE,
)

_LOG_LOCK = threading.Lock()


def create_gemlatch_log_path(
    prefix: str = "cli_gemlatch",
    repo_root: Optional[Path] = None,
) -> Optional[Path]:
    """Create a timestamped JSONL log path under ``<repo_root>/result/`` (best-effort)."""
    try:
        root = repo_root if repo_root is not None else find_repo_root()
        log_dir = root / "result"
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        return log_dir / f"{prefix}_{ts}.jsonl"
    except Exception:
        return None


def append_gemlatch_log(log_path: Optional[Path], event: dict[str, Any]) -> None:
    """Append one structured JSON event line to ``log_path`` (thread-safe, best-effort)."""
    if log_path is None:
        return
    record = {"ts": datetime.now().isoformat(timespec="seconds"), **event}
    try:
        line = json.dumps(record, ensure_ascii=False, default=str)
        with _LOG_LOCK:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
    except Exception:
        pass


def _is_moderation_refusal(payload: Any) -> bool:
    """Return True if a GemLatch report or error message looks like a safety/moderation refusal."""
    if payload is None:
        return False
    if isinstance(payload, str):
        return bool(_REFUSAL_PATTERN.search(payload))
    if isinstance(payload, dict):
        texts = _iter_strings(payload, depth=0)
        return any(_REFUSAL_PATTERN.search(t) for t in texts)
    return bool(_REFUSAL_PATTERN.search(str(payload)))


class GemlatchError(RuntimeError):
    """Structured error raised when GemLatch delegation cannot complete."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = 1,
        error: str = "gemlatch_error",
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = int(exit_code)
        self.error = error
        self.details = details or {}


def check_gemlatch_health(port: int = 3006, timeout_sec: float = 5.0) -> dict[str, Any]:
    """Check local GemLatch gateway health bypassing system proxies."""
    url = f"http://127.0.0.1:{int(port)}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="GET")
    try:
        with opener.open(request, timeout=timeout_sec) as response:
            status_code = getattr(response, "status", 200)
            body = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return {
            "ok": False,
            "error": "gateway_unreachable",
            "exit_code": 10,
            "url": url,
            "detail": str(exc),
        }

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "error": "gateway_invalid_response",
            "exit_code": 10,
            "url": url,
            "status_code": status_code,
            "detail": f"Non-JSON response: {exc}",
        }

    is_ok = (
        status_code == 200
        and isinstance(payload, dict)
        and payload.get("status") == "ok"
        and payload.get("delegate") is True
    )
    return {
        "ok": is_ok,
        "error": None if is_ok else "gateway_delegate_disabled",
        "exit_code": 0 if is_ok else 10,
        "url": url,
        "status_code": status_code,
        "payload": payload,
    }


_DEFAULT_PROMPT_FILENAME = "system_prompt_hq.yaml"


def resolve_default_prompt_file(
    prompt_file: Optional[str],
    repo_root: Optional[Path] = None,
) -> Optional[str]:
    """Return explicit ``prompt_file`` or fall back to ``dict/system_prompt_hq.yaml`` if present.

    Passing an empty string ``""`` explicitly disables the default prompt file.
    """
    if prompt_file is not None:
        return prompt_file or None
    try:
        root = repo_root if repo_root is not None else find_repo_root()
    except Exception:
        return None
    candidate = root / "dict" / _DEFAULT_PROMPT_FILENAME
    if candidate.is_file():
        return str(candidate)
    return None


def load_prompt_instructions(prompt_file: Optional[str], *, repo_root: Optional[Path] = None) -> str:
    """Load optional translation guidelines from YAML, JSON, Markdown, or text files."""
    resolved = resolve_default_prompt_file(prompt_file, repo_root=repo_root)
    if not resolved:
        return ""
    path = Path(resolved).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Prompt file not found: {path}")

    raw = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        try:
            import yaml  # type: ignore

            loaded = yaml.safe_load(raw)
            if isinstance(loaded, dict):
                sys_prompt = loaded.get("system_prompt")
                if isinstance(sys_prompt, str) and sys_prompt.strip():
                    return sys_prompt.strip()
                parts: list[str] = []
                for key, val in loaded.items():
                    if isinstance(val, str) and val.strip():
                        parts.append(f"[{key}]\n{val.strip()}")
                    elif val:
                        parts.append(f"[{key}]\n{json.dumps(val, ensure_ascii=False)}")
                return "\n\n".join(parts)
            if isinstance(loaded, str):
                return loaded.strip()
        except Exception:
            return raw.strip()
    elif suffix == ".json":
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                sys_prompt = loaded.get("system_prompt")
                if isinstance(sys_prompt, str) and sys_prompt.strip():
                    return sys_prompt.strip()
            if isinstance(loaded, str):
                return loaded.strip()
            return json.dumps(loaded, ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            return raw.strip()
    return raw.strip()


def _load_semantic_linebreak_config(repo_root: Optional[Path] = None) -> tuple[bool, str]:
    """Read ``render.semantic_linebreak`` from config.json and ``dict/system_prompt_line_break.yaml``."""
    try:
        root = repo_root if repo_root is not None else find_repo_root()
    except Exception:
        return False, ""

    enabled = False
    cfg_path = root / "config" / "config.json"
    if not cfg_path.is_file():
        cfg_path = root / "config" / "config-example.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            render_cfg = data.get("render") if isinstance(data, dict) else {}
            if isinstance(render_cfg, dict):
                enabled = bool(render_cfg.get("semantic_linebreak", False))
        except Exception:
            enabled = False

    lb_prompt = ""
    lb_path = root / "dict" / "system_prompt_line_break.yaml"
    if lb_path.is_file():
        try:
            lb_prompt = load_prompt_instructions(str(lb_path))
        except Exception:
            lb_prompt = ""
    return enabled, lb_prompt


def _make_batch_obj(
    dedup_entries: dict[str, str],
    pages: dict[int, list[tuple[int, str]]],
    *,
    dedup_line_counts: Optional[dict[str, int]] = None,
    page_line_counts: Optional[dict[int, dict[int, int]]] = None,
) -> dict[str, Any]:
    """Assemble one batch descriptor with expected keys and Compact TSV payload."""
    expected_regions = [
        [pidx, rid]
        for pidx in sorted(pages.keys())
        for rid, _text in pages[pidx]
    ]
    return {
        "dedup_entries": dedup_entries,
        "pages": pages,
        "dedup_line_counts": dedup_line_counts,
        "page_line_counts": page_line_counts,
        "expected_dedup_ids": list(dedup_entries.keys()),
        "expected_page_regions": expected_regions,
        "region_count": len(dedup_entries) + len(expected_regions),
        "tsv": format_compact_tsv(
            dedup_entries,
            pages,
            dedup_line_counts=dedup_line_counts,
            page_line_counts=page_line_counts,
        ),
    }


def slice_manifest_batches(
    manifest_data: dict[str, Any],
    max_regions_per_batch: int = 150,
    *,
    include_line_counts: bool = False,
    max_pages: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Split a manifest into bounded batches while trying to keep whole pages intact."""
    limit = max(1, int(max_regions_per_batch))
    page_limit = max(1, int(max_pages)) if max_pages is not None else None
    entries = manifest_data.get("entries") or {}
    dedup_texts: dict[str, str] = dict(entries.get("dedup") or manifest_data.get("dedup_texts") or {})
    all_dedup_lines: dict[str, int] = dict(entries.get("dedup_lines") or {})
    raw_pages = entries.get("pages") or {}

    parsed_pages: list[tuple[int, list[tuple[int, str]]]] = []
    all_page_lines: dict[int, dict[int, int]] = {}
    for pkey, rows in sorted(raw_pages.items(), key=lambda kv: int(kv[0])):
        pidx = int(pkey)
        tuples = [(int(row["id"]), str(row["text"])) for row in rows if isinstance(row, dict)]
        if tuples:
            parsed_pages.append((pidx, tuples))
            all_page_lines[pidx] = {
                int(row["id"]): max(1, int(row.get("lines") or 1))
                for row in rows
                if isinstance(row, dict)
            }

    def _emit_batch(d_map: dict[str, str], p_map: dict[int, list[tuple[int, str]]]) -> dict[str, Any]:
        if not include_line_counts:
            return _make_batch_obj(d_map, p_map)
        d_lines = {did: all_dedup_lines.get(did, 1) for did in d_map}
        p_lines = {pidx: all_page_lines.get(pidx, {}) for pidx in p_map}
        return _make_batch_obj(d_map, p_map, dedup_line_counts=d_lines, page_line_counts=p_lines)

    batches: list[dict[str, Any]] = []
    cur_dedup: dict[str, str] = {}
    cur_pages: dict[int, list[tuple[int, str]]] = {}
    cur_count = 0

    if limit == 1:
        if dedup_texts:
            batches.append(_emit_batch(dedup_texts, {}))
        for pidx, rows in parsed_pages:
            batches.append(_emit_batch({}, {pidx: rows}))
        return batches

    for did, text in dedup_texts.items():
        if cur_count >= limit and (cur_dedup or cur_pages):
            batches.append(_emit_batch(cur_dedup, cur_pages))
            cur_dedup, cur_pages, cur_count = {}, {}, 0
        cur_dedup[did] = text
        cur_count += 1

    for pidx, rows in parsed_pages:
        if len(rows) > limit:
            # Flush previous batch first so a huge single page splits cleanly.
            if cur_dedup or cur_pages:
                batches.append(_emit_batch(cur_dedup, cur_pages))
                cur_dedup, cur_pages, cur_count = {}, {}, 0
            for start in range(0, len(rows), limit):
                chunk = rows[start : start + limit]
                batches.append(_emit_batch({}, {pidx: chunk}))
            continue

        page_cap_reached = page_limit is not None and len(cur_pages) >= page_limit
        if (cur_count + len(rows) > limit or page_cap_reached) and (cur_dedup or cur_pages):
            batches.append(_emit_batch(cur_dedup, cur_pages))
            cur_dedup, cur_pages, cur_count = {}, {}, 0
        cur_pages[pidx] = rows
        cur_count += len(rows)

    if cur_dedup or cur_pages:
        batches.append(_emit_batch(cur_dedup, cur_pages))

    return batches


def _iter_strings(obj: Any, depth: int = 0) -> list[str]:
    """Collect candidate text fields recursively from a GemLatch report dict."""
    if depth > 4:
        return []
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        out: list[str] = []
        for item in obj:
            out.extend(_iter_strings(item, depth + 1))
        return out
    if isinstance(obj, dict):
        out = []
        for val in obj.values():
            out.extend(_iter_strings(val, depth + 1))
        return out
    return []


def extract_translation_block(report_data: dict[str, Any]) -> Optional[str]:
    """Extract the delimited TSV translation block from a GemLatch report JSON."""
    if not isinstance(report_data, dict):
        return None
    priority_keys = ("summary", "details", "web_reply", "web_reply_excerpt", "result")
    candidates: list[str] = []
    for key in priority_keys:
        if key in report_data:
            candidates.extend(_iter_strings(report_data[key]))
    if not candidates:
        candidates.extend(_iter_strings(report_data))

    for text in candidates:
        start_idx = text.find(_START_MARKER)
        if start_idx == -1:
            continue
        end_idx = text.find(_END_MARKER, start_idx + len(_START_MARKER))
        if end_idx == -1:
            continue
        block = text[start_idx + len(_START_MARKER) : end_idx].strip()
        fence_match = _FENCE_RE.match(block)
        if fence_match:
            block = fence_match.group(1).strip()
        return block
    return None


def find_missing_entries(
    expected_batch: dict[str, Any],
    parsed_patch: dict[str, Any],
) -> dict[str, Any]:
    """Compare expected dedup IDs and ``(page_index, region_id)`` items against parsed results."""
    parsed_dedup = parsed_patch.get("dedup") or {}
    parsed_pages = parsed_patch.get("pages") or {}

    missing_dedup: list[str] = []
    for did in expected_batch.get("expected_dedup_ids") or []:
        entry = parsed_dedup.get(did)
        if not isinstance(entry, dict) or not str(entry.get("translation") or "").strip():
            missing_dedup.append(did)

    missing_regions: list[list[int]] = []
    for pair in expected_batch.get("expected_page_regions") or []:
        pidx, rid = int(pair[0]), int(pair[1])
        entry = (parsed_pages.get(pidx) or {}).get(rid)
        if not isinstance(entry, dict) or not str(entry.get("translation") or "").strip():
            missing_regions.append([pidx, rid])

    return {
        "missing_dedup": missing_dedup,
        "missing_regions": missing_regions,
        "missing_count": len(missing_dedup) + len(missing_regions),
    }


def _build_subset_batch(
    original_batch: dict[str, Any],
    missing_info: dict[str, Any],
) -> dict[str, Any]:
    """Create a retry batch containing strictly the missing entries."""
    missing_dedup_set = set(missing_info.get("missing_dedup") or [])
    dedup_subset = {
        did: text
        for did, text in (original_batch.get("dedup_entries") or {}).items()
        if did in missing_dedup_set
    }
    missing_pair_set = {
        (int(p[0]), int(p[1])) for p in (missing_info.get("missing_regions") or [])
    }
    pages_subset: dict[int, list[tuple[int, str]]] = {}
    for pidx, rows in (original_batch.get("pages") or {}).items():
        kept = [(rid, text) for rid, text in rows if (pidx, rid) in missing_pair_set]
        if kept:
            pages_subset[pidx] = kept
    return _make_batch_obj(
        dedup_subset,
        pages_subset,
        dedup_line_counts=original_batch.get("dedup_line_counts"),
        page_line_counts=original_batch.get("page_line_counts"),
    )


def _build_task_prompt(
    batch: dict[str, Any],
    *,
    target_lang: str,
    prompt_instructions: str,
    glossary: dict[str, str],
    batch_index: int,
    total_batches: int,
    is_retry: bool,
    include_guidelines: bool = True,
    line_break_instructions: str = "",
    multimodal: bool = False,
    extract_glossary: bool = False,
) -> str:
    """Build a crisp, zero-ambiguity translation task specification for GemLatch."""
    use_lb = bool(line_break_instructions)
    mm_note = (
        "Attached manga page image(s) provide visual context (speakers, expressions, gender, SFX, layout). "
        "Use them to make translations accurate and natural.\n"
        if multimodal
        else ""
    )
    if include_guidelines:
        lb_input_note = (
            "Input rows include `L<n>` (original_region_count): `<ID>\\tL<n>\\t<source>`. "
            "Output strictly `<ID>\\t<translation>` (do NOT repeat `L<n>`), inserting `[BR]` markers per the line-break rules below.\n"
            if use_lb
            else "Use strictly TAB-separated format: `<ID>\\t<translation>`. Escape multiline text with literal `\\n`.\n"
        )
        header = (
            f"You are translating manga dialogue into target language: {target_lang}.\n"
            f"Batch: {batch_index}/{total_batches}" + (" (MISSING-ENTRY RETRY)" if is_retry else "") + "\n"
            + mm_note
            + "\n"
            "STRICT RULES:\n"
            "1. Translate ONLY. Do NOT call any file-write, edit, or patch tools.\n"
            "2. Preserve the EXACT structure and IDs (#D with D0, D1... and #P<n> with integer region IDs).\n"
            f"3. {lb_input_note}"
            "4. Do NOT skip any ID. Output ONLY translated text (no notes, no original text, and NEVER echo the task JSON).\n"
            f"5. Put the complete translated TSV strictly between `{_START_MARKER}` and `{_END_MARKER}` directly in your final assistant message (inside the required GL_RESULT delimiters if requested). Do NOT call `report_task_done`.\n"
            "COHERENCE RULES:\n"
            "- Read all bubbles on the page together first; when adjacent bubbles form a split sentence (e.g., ending with `を/が/て/から/けど/のに/…`), translate as one natural Chinese sentence and split cleanly back into their original IDs WITHOUT repeating subjects/conjunctions.\n"
            "- Use Japanese first-person pronouns (`俺/僕/私/あたし`) and sentence endings to keep speaker identity, gender tone, and honorifics consistent.\n"
        )
        parts = [header]
        if prompt_instructions:
            rendered_prompt = prompt_instructions.replace("{{{target_lang}}}", target_lang)
            parts.append(f"STYLE / TRANSLATION GUIDELINES:\n{rendered_prompt}\n")
        if use_lb:
            parts.append(f"SEMANTIC LINE-BREAK RULES ([BR]):\n{line_break_instructions}\n")
        if glossary:
            gloss_lines = "\n".join(f"- {k} => {v}" for k, v in glossary.items())
            parts.append(f"GLOSSARY:\n{gloss_lines}\n")
        if extract_glossary:
            parts.append(
                "GLOSSARY EXTRACTION:\n"
                "If new proper nouns (Person/Location/Org/Item/Skill/Creature) appear in this batch, "
                "append <<<NEW_TERMS_START>>> ... <<<NEW_TERMS_END>>> after the translation block with "
                "lines `Category\\tOriginal\\tTranslation` (omit if none).\n"
            )
    else:
        header = (
            f"Continue translating manga dialogue into {target_lang} using the EXACT same style, glossary, "
            + ("`[BR]` line-break rules (L<n> = original_region_count), " if use_lb else "")
            + "and rules from batch 1.\n"
            + mm_note
            + f"Batch: {batch_index}/{total_batches}" + (" (MISSING-ENTRY RETRY)" if is_retry else "") + "\n"
            f"Do NOT echo the task JSON or call `report_task_done`. Put ONLY the translated TSV strictly between `{_START_MARKER}` and `{_END_MARKER}` in your final assistant message.\n"
        )
        parts = [header]
        if glossary:
            gloss_lines = "\n".join(f"- {k} => {v}" for k, v in glossary.items())
            parts.append(f"GLOSSARY:\n{gloss_lines}\n")
        if extract_glossary:
            parts.append(
                "Continue outputting <<<NEW_TERMS_START>>> ... <<<NEW_TERMS_END>>> with `Category\\tOriginal\\tTranslation` for any new proper nouns.\n"
            )
    parts.append(f"SOURCE TSV TO TRANSLATE:\n{batch['tsv']}\n")
    return "\n".join(parts)


def _prepare_batch_attachments(
    project: dict[str, Any],
    batch: dict[str, Any],
    tmp_dir: Path,
    max_size: int = 1280,
) -> list[str]:
    """Prepare lightweight resized JPEG attachments for the pages present in ``batch``."""
    pages_list = project.get("pages") or []
    page_indices = sorted(int(k) for k in (batch.get("pages") or {}).keys())
    attachments: list[str] = []
    for pidx in page_indices:
        if not (0 <= pidx < len(pages_list)):
            continue
        raw_path = pages_list[pidx].get("image_path")
        if not raw_path:
            continue
        img_path = Path(raw_path)
        if not img_path.is_file():
            continue
        try:
            from PIL import Image  # type: ignore

            out_jpg = tmp_dir / f"page_{pidx:04d}.jpg"
            with Image.open(img_path) as im:
                rgb = im.convert("RGB")
                if max_size > 0 and max(rgb.size) > max_size:
                    rgb.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                rgb.save(out_jpg, format="JPEG", quality=85, optimize=True)
            attachments.append(str(out_jpg))
        except Exception:
            attachments.append(str(img_path))
    return attachments


def _local_no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _list_cdp_pages(cdp_port: int, timeout_sec: float = 2.0) -> list[dict[str, Any]]:
    """Return all open page targets from Chrome CDP ``/json/list`` (best-effort)."""
    if not cdp_port or int(cdp_port) <= 0:
        return []
    url = f"http://127.0.0.1:{int(cdp_port)}/json/list"
    try:
        opener = _local_no_proxy_opener()
        with opener.open(url, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict) and item.get("type") == "page"]
    except Exception:
        pass
    return []


def _list_cdp_gemini_tab_ids(cdp_port: int, timeout_sec: float = 2.0) -> list[str]:
    """Return IDs of open ``gemini.google.com`` page tabs on the CDP browser."""
    ids: list[str] = []
    for page in _list_cdp_pages(cdp_port, timeout_sec=timeout_sec):
        tab_id = str(page.get("id") or "").strip()
        tab_url = str(page.get("url") or "").lower()
        if tab_id and "gemini.google.com" in tab_url:
            ids.append(tab_id)
    return ids


def _close_stale_cdp_gemini_tabs(
    cdp_port: int,
    old_tab_ids: list[str],
    *,
    keep_chat_url: Optional[str] = None,
    timeout_sec: float = 2.0,
) -> int:
    """Close previous Gemini tabs after ``--new-chat``, always keeping at least one page open."""
    if not old_tab_ids:
        return 0
    old_set = set(old_tab_ids)
    current_pages = _list_cdp_pages(cdp_port, timeout_sec=timeout_sec)
    if len(current_pages) <= 1:
        return 0

    keep_norm = str(keep_chat_url or "").strip().rstrip("/").lower()
    remaining_total = len(current_pages)
    closed = 0
    for page in current_pages:
        if remaining_total <= 1:
            break
        tab_id = str(page.get("id") or "").strip()
        tab_url = str(page.get("url") or "").strip()
        tab_url_norm = tab_url.rstrip("/").lower()
        if not tab_id or tab_id not in old_set:
            continue
        if "gemini.google.com" not in tab_url_norm:
            continue
        if keep_norm and (tab_url_norm == keep_norm or keep_norm in tab_url_norm):
            continue
        try:
            close_url = f"http://127.0.0.1:{int(cdp_port)}/json/close/{tab_id}"
            opener = _local_no_proxy_opener()
            with opener.open(close_url, timeout=timeout_sec):
                pass
            closed += 1
            remaining_total -= 1
        except Exception:
            continue
    return closed


def _extract_gemini_chat_id(chat_url: Optional[str]) -> Optional[str]:
    """Extract the conversation ID from a ``https://gemini.google.com/app/<id>`` URL."""
    text = str(chat_url or "").strip()
    if not text:
        return None
    m = re.search(r"/app/([A-Za-z0-9_-]{6,})", text)
    return m.group(1) if m else None


async def _delete_cdp_gemini_chat_async(ws_url: str, chat_id: str, timeout_sec: float = 8.0) -> bool:
    """Use Chrome CDP Runtime.evaluate on an open Gemini tab to delete ``chat_id`` from sidebar."""
    import websockets  # type: ignore

    js = f"""(async () => {{
      const sleep = (ms) => new Promise(r => setTimeout(r, ms));
      const chatId = {json.dumps(chat_id)};
      const findLink = () => Array.from(document.querySelectorAll('a[href*="/app/"]'))
        .find(a => (a.getAttribute('href') || '').includes('/app/' + chatId));

      let link = findLink();
      if (!link) {{
        const openBtn = document.querySelector(
          'button[data-test-id="side-nav-sparkle-button"], button[aria-label*="Open sidebar"], button[aria-label*="打开侧边栏"], button[aria-label*="Menu"]'
        );
        if (openBtn) {{
          openBtn.click();
          await sleep(450);
          link = findLink();
        }}
      }}
      if (!link) return {{ ok: false, reason: 'link_not_found' }};

      const container = link.closest('[data-test-id="conversation"]') || link.parentElement;
      const menuBtn = container && container.querySelector('button[data-test-id="actions-menu-button"]');
      if (!menuBtn) return {{ ok: false, reason: 'menu_btn_not_found' }};
      menuBtn.click();
      await sleep(300);

      const isDeleteText = (el) => {{
        const t = ((el.innerText || el.textContent || '') + ' ' + (el.getAttribute('aria-label') || '')).trim().toLowerCase();
        return t === 'delete' || t === '删除' || t.includes('delete') || t.includes('删除');
      }};
      let delBtn = document.querySelector('[data-test-id="delete-button"]');
      if (!delBtn) {{
        const candidates = Array.from(document.querySelectorAll('[role="menuitem"], [role="menu"] button, .mat-mdc-menu-content button'));
        delBtn = candidates.find(isDeleteText) || null;
      }}
      if (!delBtn) return {{ ok: false, reason: 'delete_btn_not_found' }};
      delBtn.click();
      await sleep(300);

      let confirmBtn = document.querySelector('[data-test-id="confirm-button"]');
      if (!confirmBtn) {{
        const dialogs = Array.from(document.querySelectorAll('[role="dialog"], mat-dialog-container, [aria-modal="true"]'));
        for (const dlg of dialogs) {{
          const btns = Array.from(dlg.querySelectorAll('button'));
          confirmBtn = btns.find(isDeleteText) || null;
          if (confirmBtn) break;
        }}
      }}
      if (!confirmBtn) return {{ ok: false, reason: 'confirm_btn_not_found' }};
      confirmBtn.click();
      await sleep(350);
      return {{ ok: true }};
    }})()"""

    async with websockets.connect(ws_url, open_timeout=timeout_sec, close_timeout=2.0, max_size=4 * 1024 * 1024) as ws:
        req = {
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": js, "awaitPromise": True, "returnByValue": True},
        }
        await ws.send(json.dumps(req))
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout_sec)
        resp = json.loads(raw)
        val = ((resp.get("result") or {}).get("result") or {}).get("value")
        return bool(isinstance(val, dict) and val.get("ok"))


def _delete_cdp_gemini_chat(cdp_port: int, chat_url_or_id: Optional[str], timeout_sec: float = 8.0) -> bool:
    """Best-effort delete a specific Gemini conversation ID from the sidebar via CDP."""
    chat_id = _extract_gemini_chat_id(chat_url_or_id) or (
        str(chat_url_or_id).strip()
        if chat_url_or_id and re.fullmatch(r"[A-Za-z0-9_-]{6,}", str(chat_url_or_id).strip())
        else None
    )
    if not chat_id:
        return False
    pages = _list_cdp_pages(cdp_port, timeout_sec=2.0)
    target = next(
        (
            p
            for p in pages
            if "gemini.google.com" in str(p.get("url") or "").lower()
            and p.get("webSocketDebuggerUrl")
        ),
        None,
    )
    if not target:
        return False
    try:
        return bool(
            asyncio.run(
                _delete_cdp_gemini_chat_async(
                    str(target["webSocketDebuggerUrl"]),
                    chat_id,
                    timeout_sec=timeout_sec,
                )
            )
        )
    except Exception:
        return False


def _invoke_gemlatch(
    binary: str,
    task_text: str,
    *,
    port: int,
    cdp_port: int,
    timeout_sec: int,
    continue_chat: bool,
    mention: str,
    web_model: Optional[str],
    ui_mode: Optional[str],
    attach_files: Optional[list[str]] = None,
    delete_old_chat_url: Optional[str] = None,
) -> dict[str, Any]:
    """Execute one ``gemlatch delegate`` invocation and return its parsed report JSON."""
    old_gemini_tabs = _list_cdp_gemini_tab_ids(cdp_port) if not continue_chat else []
    new_chat_url: Optional[str] = None
    try:
        with tempfile.TemporaryDirectory(prefix="mt_gemlatch_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            task_file = tmp_dir / "task.md"
            report_file = tmp_dir / "report.json"
            task_file.write_text(task_text, encoding="utf-8")

            cmd = [
                binary,
                "delegate",
                "--template",
                "recon",
                "--task-file",
                str(task_file),
                "--report-path",
                str(report_file),
                "--port",
                str(int(port)),
                "--cdp-port",
                str(int(cdp_port)),
                "--timeout-sec",
                str(int(timeout_sec)),
                "--format",
                "json",
                "--allow-text-sentinel",
            ]
            if continue_chat:
                cmd.append("--continue")
            else:
                cmd.extend(["--new-chat", "--mention", mention])
            if web_model:
                cmd.extend(["--web-model", web_model])
            if ui_mode:
                cmd.extend(["--ui-mode", ui_mode])
            if attach_files:
                for att in attach_files:
                    cmd.extend(["--attach", str(att)])
                cmd.append("--attach-any")

            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=int(timeout_sec) + 60,
                check=False,
            )

            if proc.returncode != 0:
                code_label = _EXIT_CODE_LABELS.get(proc.returncode, "gemlatch_failed")
                detail_payload: dict[str, Any] = {
                    "returncode": proc.returncode,
                    "stdout": proc.stdout.strip()[:1000],
                    "stderr": proc.stderr.strip()[:1000],
                }
                if report_file.is_file():
                    try:
                        detail_payload["report"] = json.loads(report_file.read_text(encoding="utf-8"))
                        if isinstance(detail_payload["report"], dict):
                            new_chat_url = detail_payload["report"].get("chat_url")
                    except (OSError, json.JSONDecodeError):
                        pass
                raise GemlatchError(
                    f"GemLatch exited with code {proc.returncode} ({code_label}).",
                    exit_code=proc.returncode,
                    error=code_label,
                    details=detail_payload,
                )

            if report_file.is_file():
                try:
                    loaded = json.loads(report_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        new_chat_url = loaded.get("chat_url")
                        return loaded
                except json.JSONDecodeError:
                    pass

            if proc.stdout.strip():
                try:
                    loaded = json.loads(proc.stdout.strip())
                    if isinstance(loaded, dict):
                        new_chat_url = loaded.get("chat_url")
                        return loaded
                except json.JSONDecodeError:
                    return {"summary": proc.stdout}

            raise GemlatchError(
                "GemLatch completed without producing a readable report JSON.",
                exit_code=1,
                error="missing_report",
            )
    finally:
        if not continue_chat and delete_old_chat_url:
            old_id = _extract_gemini_chat_id(delete_old_chat_url)
            new_id = _extract_gemini_chat_id(new_chat_url)
            if old_id and old_id != new_id:
                _delete_cdp_gemini_chat(cdp_port, old_id)
        if old_gemini_tabs:
            _close_stale_cdp_gemini_tabs(cdp_port, old_gemini_tabs, keep_chat_url=new_chat_url)


def _merge_patch(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Merge ``incoming`` normalized patch into ``target`` in place."""
    target.setdefault("dedup", {}).update(incoming.get("dedup") or {})
    for pidx, region_map in (incoming.get("pages") or {}).items():
        target.setdefault("pages", {}).setdefault(int(pidx), {}).update(region_map)


def _format_combined_tsv(combined_patch: dict[str, Any]) -> str:
    """Format a normalized combined patch back into Compact TSV."""
    dedup_texts = {
        did: str(entry.get("translation") or "")
        for did, entry in (combined_patch.get("dedup") or {}).items()
    }
    page_entries: dict[int, list[tuple[int, str]]] = {}
    for pidx, region_map in sorted((combined_patch.get("pages") or {}).items()):
        page_entries[int(pidx)] = [
            (int(rid), str(entry.get("translation") or ""))
            for rid, entry in sorted(region_map.items())
        ]
    return format_compact_tsv(dedup_texts, page_entries)


def translate_via_gemlatch(
    project: dict[str, Any],
    manifest_data: dict[str, Any],
    *,
    target_lang: str = "CHS",
    prompt_file: Optional[str] = None,
    batch_regions: int = 150,
    cdp_port: int = 9333,
    port: int = 3006,
    mention: str = "Gemlatch",
    web_model: Optional[str] = None,
    ui_mode: Optional[str] = None,
    timeout_sec: int = 600,
    max_retries: int = 3,
    gemlatch_bin: Optional[str] = None,
    repo_root: Optional[Path] = None,
    on_batch_done: Optional[Any] = None,
    prompt_refresh_every: int = 30,
    skip_on_refusal: bool = True,
    semantic_linebreak: Optional[bool] = None,
    multimodal: bool = False,
    multimodal_max_size: int = 1280,
    delete_old_chat: bool = True,
    batch_pages: Optional[int] = None,
    glossary_file: Optional[str] = None,
    extract_glossary: Optional[bool] = None,
    save_glossary: bool = False,
    save_glossary_name: Optional[str] = None,
    context_size: Optional[int] = None,
) -> dict[str, Any]:
    """Translate a Compact TSV manifest end-to-end via GemLatch with missing-line retries.

    Never falls back silently if the gateway is unreachable or returns a non-zero exit code.
    """
    health = check_gemlatch_health(port=port)
    if not health.get("ok"):
        raise GemlatchError(
            f"GemLatch gateway unavailable at http://127.0.0.1:{port}/health "
            f"({health.get('error')}: {health.get('detail', '')}).",
            exit_code=10,
            error="gateway_unreachable",
            details=health,
        )

    binary = find_gemlatch_binary(gemlatch_bin)
    resolved_prompt = resolve_default_prompt_file(prompt_file, repo_root=repo_root)
    prompt_instructions = load_prompt_instructions(prompt_file, repo_root=repo_root)
    cfg_lb_enabled, cfg_lb_prompt = _load_semantic_linebreak_config(repo_root)
    use_semantic_lb = cfg_lb_enabled if semantic_linebreak is None else bool(semantic_linebreak)
    lb_instructions = cfg_lb_prompt if use_semantic_lb else ""
    extra_glossary = project.get("glossary") if isinstance(project.get("glossary"), dict) else {}
    use_extract_glossary = (
        load_extract_glossary_default(repo_root) if extract_glossary is None else bool(extract_glossary)
    )
    session_glossary = SessionGlossary()
    session_glossary.load_initial(glossary_file, repo_root=repo_root, extra_flat=extra_glossary)

    def _batch_source_texts(b_obj: dict[str, Any]) -> list[str]:
        texts: list[str] = []
        for _did, t in (b_obj.get("dedup_entries") or {}).items():
            texts.append(str(t or ""))
        for _pidx, rows in (b_obj.get("pages") or {}).items():
            for _rid, t in rows:
                texts.append(str(t or ""))
        return texts

    extracted_terms_count = 0
    saved_glossary_path = ""
    if batch_pages is not None and int(batch_pages) > 0:
        pages_per_batch = int(batch_pages)
        entries = manifest_data.get("entries") or {}
        dedup_texts: dict[str, str] = dict(entries.get("dedup") or manifest_data.get("dedup_texts") or {})
        all_dedup_lines: dict[str, int] = dict(entries.get("dedup_lines") or {})
        raw_pages = entries.get("pages") or {}
        parsed_pages: list[tuple[int, list[tuple[int, str]]]] = []
        all_page_lines: dict[int, dict[int, int]] = {}
        for pkey, rows in sorted(raw_pages.items(), key=lambda kv: int(kv[0])):
            pidx = int(pkey)
            tuples = [(int(row["id"]), str(row["text"])) for row in rows if isinstance(row, dict)]
            if tuples:
                parsed_pages.append((pidx, tuples))
                all_page_lines[pidx] = {
                    int(row["id"]): max(1, int(row.get("lines") or 1))
                    for row in rows
                    if isinstance(row, dict)
                }
        batches = []
        if dedup_texts:
            d_lines = {did: all_dedup_lines.get(did, 1) for did in dedup_texts} if use_semantic_lb else None
            batches.append(_make_batch_obj(dedup_texts, {}, dedup_line_counts=d_lines, page_line_counts=None))
        for start in range(0, len(parsed_pages), pages_per_batch):
            chunk = parsed_pages[start : start + pages_per_batch]
            p_map = {pidx: rows for pidx, rows in chunk}
            p_lines = {pidx: all_page_lines.get(pidx, {}) for pidx, _ in chunk} if use_semantic_lb else None
            batches.append(_make_batch_obj({}, p_map, dedup_line_counts=None, page_line_counts=p_lines))
    else:
        batches = slice_manifest_batches(
            manifest_data,
            max_regions_per_batch=batch_regions,
            include_line_counts=use_semantic_lb,
        )
    log_path = create_gemlatch_log_path("cli_gemlatch", repo_root=repo_root)
    append_gemlatch_log(
        log_path,
        {
            "event": "session_start",
            "batches": len(batches),
            "target_lang": target_lang,
            "prompt_file": resolved_prompt,
            "prompt_chars": len(prompt_instructions),
            "semantic_linebreak": use_semantic_lb,
            "multimodal": bool(multimodal),
            "delete_old_chat": bool(delete_old_chat),
            "max_retries": int(max_retries),
            "prompt_refresh_every": int(prompt_refresh_every),
        },
    )

    if not batches:
        empty_patch: dict[str, Any] = {"dedup": {}, "pages": {}}
        append_gemlatch_log(log_path, {"event": "session_end", "batches": 0, "translated_regions": 0})
        return {
            "ok": True,
            "batches": 0,
            "translated_dedup": 0,
            "translated_regions": 0,
            "missing": {"missing_dedup": [], "missing_regions": [], "missing_count": 0},
            "skipped_batches": [],
            "log_file": str(log_path) if log_path else "",
            "patch": empty_patch,
            "tsv": "",
        }

    combined_patch: dict[str, Any] = {"dedup": {}, "pages": {}}
    final_missing_dedup: list[str] = []
    final_missing_regions: list[list[int]] = []
    skipped_batches: list[dict[str, Any]] = []

    def _record_skipped_batch(b_idx: int, b_obj: dict[str, Any], reason: str) -> None:
        page_keys = sorted(b_obj.get("pages", {}).keys())
        skipped_batches.append(
            {
                "batch": b_idx,
                "pages": page_keys,
                "dedup_ids": list(b_obj.get("expected_dedup_ids") or []),
                "region_count": b_obj.get("region_count", 0),
                "reason": reason,
            }
        )
        final_missing_dedup.extend(b_obj.get("expected_dedup_ids") or [])
        final_missing_regions.extend(b_obj.get("expected_page_regions") or [])
        print(
            f"[batch {b_idx}/{len(batches)}] skipped (pages={page_keys}): {reason}",
            file=sys.stderr,
        )
        append_gemlatch_log(
            log_path,
            {
                "event": "batch_skipped",
                "batch": b_idx,
                "pages": page_keys,
                "region_count": b_obj.get("region_count", 0),
                "reason": reason,
            },
        )

    refresh_interval = max(0, int(prompt_refresh_every))
    effective_ctx_size = (
        load_context_size_default(repo_root) if context_size is None else max(0, int(context_size))
    )
    active_chat_url: Optional[str] = None
    try:
        for batch_idx, batch in enumerate(batches, start=1):
            include_guidelines = (
                batch_idx == 1
                or (refresh_interval > 0 and (batch_idx - 1) % refresh_interval == 0)
            )
            batch_glossary = session_glossary.match_for_texts(_batch_source_texts(batch))
            task_text = _build_task_prompt(
                batch,
                target_lang=target_lang,
                prompt_instructions=prompt_instructions,
                glossary=batch_glossary,
                batch_index=batch_idx,
                total_batches=len(batches),
                is_retry=False,
                include_guidelines=include_guidelines,
                line_break_instructions=lb_instructions,
                multimodal=bool(multimodal and batch.get("pages")),
                extract_glossary=use_extract_glossary,
            )
            batch_page_keys = sorted(int(k) for k in (batch.get("pages") or {}).keys())
            if batch_idx == 1 and batch_page_keys and min(batch_page_keys) > 0 and effective_ctx_size > 0:
                ctx_turns = build_prev_context_turns(project, min(batch_page_keys), context_size=effective_ctx_size)
                ctx_block = format_prev_context_block(ctx_turns)
                if ctx_block:
                    task_text = f"{ctx_block}\n\n{task_text}"
            with tempfile.TemporaryDirectory(prefix="mt_mm_") as mm_dir:
                batch_attachments = (
                    _prepare_batch_attachments(project, batch, Path(mm_dir), max_size=multimodal_max_size)
                    if multimodal
                    else []
                )
                append_gemlatch_log(
                    log_path,
                    {
                        "event": "batch_request",
                        "batch": batch_idx,
                        "attempt": 0,
                        "pages": sorted(batch.get("pages", {}).keys()),
                        "region_count": batch.get("region_count", 0),
                        "continue_chat": bool(batch_idx > 1),
                        "include_guidelines": bool(include_guidelines),
                        "prompt_chars": len(task_text),
                        "attachments": len(batch_attachments),
                    },
                )
                try:
                    report = _invoke_gemlatch(
                        binary,
                        task_text,
                        port=port,
                        cdp_port=cdp_port,
                        timeout_sec=timeout_sec,
                        continue_chat=(batch_idx > 1),
                        mention=mention,
                        web_model=web_model,
                        ui_mode=ui_mode,
                        attach_files=batch_attachments or None,
                        delete_old_chat_url=(active_chat_url if (delete_old_chat and batch_idx == 1) else None),
                    )
                    if isinstance(report, dict) and report.get("chat_url"):
                        active_chat_url = str(report["chat_url"])
                except GemlatchError as exc:
                    append_gemlatch_log(
                        log_path,
                        {
                            "event": "batch_error",
                            "batch": batch_idx,
                            "attempt": 0,
                            "exit_code": exc.exit_code,
                            "error": exc.error,
                            "message": str(exc)[:500],
                        },
                    )
                    if isinstance(exc.details, dict):
                        rep = exc.details.get("report")
                        if isinstance(rep, dict) and rep.get("chat_url"):
                            active_chat_url = str(rep["chat_url"])
                    if not skip_on_refusal or exc.exit_code in _HARD_FATAL_EXIT_CODES:
                        raise
                    report = {"summary": str(exc)}

            if use_extract_glossary:
                extracted_terms_count += session_glossary.merge_terms(parse_new_terms_block(report))

            block = extract_translation_block(report)
            batch_patch = parse_patch_text(block) if block else {"dedup": {}, "pages": {}}
            _merge_patch(combined_patch, batch_patch)

            missing_info = find_missing_entries(batch, batch_patch)
            retry_round = 0
            last_refusal = (not block) and _is_moderation_refusal(report)
            append_gemlatch_log(
                log_path,
                {
                    "event": "batch_response",
                    "batch": batch_idx,
                    "attempt": 0,
                    "has_block": bool(block),
                    "missing_count": missing_info["missing_count"],
                    "refusal": last_refusal,
                    "chat_url": report.get("chat_url") if isinstance(report, dict) else None,
                    "reply_excerpt": str(report.get("summary") or "")[:600] if isinstance(report, dict) else "",
                },
            )
            batch_pages_dict = batch.get("pages") or {}
            if len(batch_pages_dict) > 1 and missing_info["missing_count"] > 0:
                missing_pairs = {(int(p[0]), int(p[1])) for p in (missing_info.get("missing_regions") or [])}
                fallback_pages = [pidx for pidx in sorted(batch_pages_dict.keys()) if any((pidx, int(rid)) in missing_pairs for rid, _ in batch_pages_dict[pidx])]
                if fallback_pages:
                    append_gemlatch_log(
                        log_path,
                        {
                            "event": "batch_fallback_to_single_page",
                            "batch": batch_idx,
                            "batch_pages": sorted(batch_pages_dict.keys()),
                            "fallback_pages": fallback_pages,
                            "refusal": last_refusal,
                        },
                    )
                    print(
                        f"[batch {batch_idx}/{len(batches)}] fallback to single-page retry for {fallback_pages}",
                        file=sys.stderr,
                    )
                    for fpidx in fallback_pages:
                        f_rows = batch_pages_dict[fpidx]
                        f_lines = (batch.get("page_line_counts") or {}).get(fpidx) if batch.get("page_line_counts") else None
                        f_batch = _make_batch_obj({}, {fpidx: f_rows}, page_line_counts={fpidx: f_lines} if f_lines else None)
                        f_patch: dict[str, Any] = {"dedup": {}, "pages": {}}
                        existing_fp = (batch_patch.get("pages") or {}).get(fpidx)
                        if existing_fp:
                            f_patch["pages"][fpidx] = dict(existing_fp)
                        f_missing = find_missing_entries(f_batch, f_patch)
                        f_refusal = last_refusal
                        f_attempts = max(1, int(max_retries))
                        for f_attempt in range(1, f_attempts + 1):
                            if f_missing["missing_count"] == 0:
                                break
                            f_sub = _build_subset_batch(f_batch, f_missing) if f_attempt > 1 else f_batch
                            f_glossary = session_glossary.match_for_texts(_batch_source_texts(f_sub))
                            f_task = _build_task_prompt(
                                f_sub,
                                target_lang=target_lang,
                                prompt_instructions=prompt_instructions,
                                glossary=f_glossary,
                                batch_index=batch_idx,
                                total_batches=len(batches),
                                is_retry=True,
                                include_guidelines=True,
                                line_break_instructions=lb_instructions,
                                extract_glossary=use_extract_glossary,
                            )
                            try:
                                f_report = _invoke_gemlatch(
                                    binary,
                                    f_task,
                                    port=port,
                                    cdp_port=cdp_port,
                                    timeout_sec=timeout_sec,
                                    continue_chat=False,
                                    mention=mention,
                                    web_model=web_model,
                                    ui_mode=ui_mode,
                                    delete_old_chat_url=(active_chat_url if delete_old_chat else None),
                                )
                                if isinstance(f_report, dict) and f_report.get("chat_url"):
                                    active_chat_url = str(f_report["chat_url"])
                            except GemlatchError as exc:
                                if isinstance(exc.details, dict):
                                    rep = exc.details.get("report")
                                    if isinstance(rep, dict) and rep.get("chat_url"):
                                        active_chat_url = str(rep["chat_url"])
                                if not skip_on_refusal or exc.exit_code in _HARD_FATAL_EXIT_CODES:
                                    raise
                                f_refusal = f_refusal or _is_moderation_refusal(str(exc)) or _is_moderation_refusal(exc.details)
                                continue
                            if use_extract_glossary:
                                extracted_terms_count += session_glossary.merge_terms(parse_new_terms_block(f_report))
                            f_block = extract_translation_block(f_report)
                            if (not f_block) and _is_moderation_refusal(f_report):
                                f_refusal = True
                                continue
                            f_p = parse_patch_text(f_block) if f_block else {"dedup": {}, "pages": {}}
                            _merge_patch(f_patch, f_p)
                            _merge_patch(batch_patch, f_p)
                            _merge_patch(combined_patch, f_p)
                            f_missing = find_missing_entries(f_batch, f_patch)
                        if f_missing["missing_count"] == len(f_rows) and not (f_patch.get("pages") or {}).get(fpidx) and skip_on_refusal:
                            reason = "moderation_refusal" if f_refusal else "no_translation_returned"
                            _record_skipped_batch(batch_idx, f_batch, f"{reason} (after {f_attempts} retries)")
                    missing_info = find_missing_entries(batch, batch_patch)
                    existing_dedup = set(final_missing_dedup)
                    for item in missing_info["missing_dedup"]:
                        key = item if isinstance(item, str) else json.dumps(item, sort_keys=True, ensure_ascii=False)
                        if key not in existing_dedup:
                            existing_dedup.add(key)
                            final_missing_dedup.append(item)
                    existing_regions = {
                        (r.get("page"), r.get("index")) if isinstance(r, dict) else (tuple(r) if isinstance(r, list) else r)
                        for r in final_missing_regions
                    }
                    for r in missing_info["missing_regions"]:
                        rkey = (r.get("page"), r.get("index")) if isinstance(r, dict) else (tuple(r) if isinstance(r, list) else r)
                        if rkey not in existing_regions:
                            existing_regions.add(rkey)
                            final_missing_regions.append(r)
            else:
                while missing_info["missing_count"] > 0 and retry_round < max(0, int(max_retries)):
                    retry_round += 1
                    subset_batch = _build_subset_batch(batch, missing_info)
                    retry_glossary = session_glossary.match_for_texts(_batch_source_texts(subset_batch))
                    retry_task = _build_task_prompt(
                        subset_batch,
                        target_lang=target_lang,
                        prompt_instructions=prompt_instructions,
                        glossary=retry_glossary,
                        batch_index=batch_idx,
                        total_batches=len(batches),
                        is_retry=True,
                        include_guidelines=True,
                        line_break_instructions=lb_instructions,
                        extract_glossary=use_extract_glossary,
                    )
                    append_gemlatch_log(
                        log_path,
                        {
                            "event": "batch_request",
                            "batch": batch_idx,
                            "attempt": retry_round,
                            "pages": sorted(subset_batch.get("pages", {}).keys()),
                            "region_count": subset_batch.get("region_count", 0),
                            "continue_chat": False,
                            "include_guidelines": True,
                            "prompt_chars": len(retry_task),
                            "delete_old_chat_url": active_chat_url if delete_old_chat else None,
                        },
                    )
                    try:
                        retry_report = _invoke_gemlatch(
                            binary,
                            retry_task,
                            port=port,
                            cdp_port=cdp_port,
                            timeout_sec=timeout_sec,
                            continue_chat=False,
                            mention=mention,
                            web_model=web_model,
                            ui_mode=ui_mode,
                            delete_old_chat_url=(active_chat_url if delete_old_chat else None),
                        )
                        if isinstance(retry_report, dict) and retry_report.get("chat_url"):
                            active_chat_url = str(retry_report["chat_url"])
                    except GemlatchError as exc:
                        append_gemlatch_log(
                            log_path,
                            {
                                "event": "batch_error",
                                "batch": batch_idx,
                                "attempt": retry_round,
                                "exit_code": exc.exit_code,
                                "error": exc.error,
                                "message": str(exc)[:500],
                            },
                        )
                        if isinstance(exc.details, dict):
                            rep = exc.details.get("report")
                            if isinstance(rep, dict) and rep.get("chat_url"):
                                active_chat_url = str(rep["chat_url"])
                        if not skip_on_refusal or exc.exit_code in _HARD_FATAL_EXIT_CODES:
                            raise
                        print(
                            f"[batch {batch_idx}/{len(batches)}] retry {retry_round}/{max(0, int(max_retries))} failed: {exc}",
                            file=sys.stderr,
                        )
                        last_refusal = last_refusal or _is_moderation_refusal(str(exc)) or _is_moderation_refusal(exc.details)
                        continue
                    if use_extract_glossary:
                        extracted_terms_count += session_glossary.merge_terms(parse_new_terms_block(retry_report))
                    retry_block = extract_translation_block(retry_report)
                    retry_refusal = (not retry_block) and _is_moderation_refusal(retry_report)
                    if retry_refusal:
                        last_refusal = True
                        print(
                            f"[batch {batch_idx}/{len(batches)}] retry {retry_round}/{max(0, int(max_retries))} hit moderation refusal",
                            file=sys.stderr,
                        )
                        append_gemlatch_log(
                            log_path,
                            {
                                "event": "batch_response",
                                "batch": batch_idx,
                                "attempt": retry_round,
                                "has_block": False,
                                "missing_count": missing_info["missing_count"],
                                "refusal": True,
                                "chat_url": retry_report.get("chat_url") if isinstance(retry_report, dict) else None,
                                "reply_excerpt": str(retry_report.get("summary") or "")[:600] if isinstance(retry_report, dict) else "",
                            },
                        )
                        continue
                    retry_patch = parse_patch_text(retry_block) if retry_block else {"dedup": {}, "pages": {}}
                    _merge_patch(combined_patch, retry_patch)
                    _merge_patch(batch_patch, retry_patch)
                    missing_info = find_missing_entries(batch, batch_patch)
                    append_gemlatch_log(
                        log_path,
                        {
                            "event": "batch_response",
                            "batch": batch_idx,
                            "attempt": retry_round,
                            "has_block": bool(retry_block),
                            "missing_count": missing_info["missing_count"],
                            "refusal": False,
                            "chat_url": retry_report.get("chat_url") if isinstance(retry_report, dict) else None,
                            "reply_excerpt": str(retry_report.get("summary") or "")[:600] if isinstance(retry_report, dict) else "",
                        },
                    )

            if (
                skip_on_refusal
                and missing_info["missing_count"] == batch.get("region_count", 0)
                and batch.get("region_count", 0) > 0
                and not batch_patch.get("dedup")
                and not any(batch_patch.get("pages", {}).values())
            ):
                reason = "moderation_refusal" if last_refusal else "no_translation_returned"
                _record_skipped_batch(batch_idx, batch, f"{reason} (after {retry_round} retries)")
                continue

            existing_dedup = set(final_missing_dedup)
            for item in missing_info["missing_dedup"]:
                key = item if isinstance(item, str) else json.dumps(item, sort_keys=True, ensure_ascii=False)
                if key not in existing_dedup:
                    existing_dedup.add(key)
                    final_missing_dedup.append(item)
            existing_regions = {
                (r.get("page"), r.get("index")) if isinstance(r, dict) else (tuple(r) if isinstance(r, list) else r)
                for r in final_missing_regions
            }
            for r in missing_info["missing_regions"]:
                rkey = (r.get("page"), r.get("index")) if isinstance(r, dict) else (tuple(r) if isinstance(r, list) else r)
                if rkey not in existing_regions:
                    existing_regions.add(rkey)
                    final_missing_regions.append(r)

            if callable(on_batch_done):
                on_batch_done(batch_idx, len(batches), batch_patch, missing_info)

        if delete_old_chat and active_chat_url:
            deleted_final = _delete_cdp_gemini_chat(cdp_port, active_chat_url)
            append_gemlatch_log(
                log_path,
                {"event": "final_chat_cleanup", "chat_url": active_chat_url, "deleted": deleted_final},
            )
    finally:
        if save_glossary and session_glossary.count() > 0:
            default_name = save_glossary_name or str(project.get("name") or "session_glossary")
            try:
                saved_path = session_glossary.save_to(default_name, repo_root=repo_root)
                saved_glossary_path = str(saved_path)
            except Exception:
                saved_glossary_path = ""
        session_glossary.clear()

    translated_regions = sum(len(v) for v in combined_patch["pages"].values())
    append_gemlatch_log(
        log_path,
        {
            "event": "session_end",
            "batches": len(batches),
            "translated_dedup": len(combined_patch["dedup"]),
            "translated_regions": translated_regions,
            "missing_count": len(final_missing_dedup) + len(final_missing_regions),
            "skipped_batches": len(skipped_batches),
            "extracted_terms_count": extracted_terms_count,
            "saved_glossary_path": saved_glossary_path,
        },
    )
    return {
        "ok": True,
        "batches": len(batches),
        "translated_dedup": len(combined_patch["dedup"]),
        "translated_regions": translated_regions,
        "missing": {
            "missing_dedup": final_missing_dedup,
            "missing_regions": final_missing_regions,
            "missing_count": len(final_missing_dedup) + len(final_missing_regions),
        },
        "skipped_batches": skipped_batches,
        "extracted_terms_count": extracted_terms_count,
        "saved_glossary_path": saved_glossary_path,
        "log_file": str(log_path) if log_path else "",
        "patch": combined_patch,
        "tsv": _format_combined_tsv(combined_patch),
    }
