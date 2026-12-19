"""Style preset loader and region style application aligned with desktop editor."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.core.session import _locked_save_json
from cli_anything.manga_translator.utils.manga_backend import find_repo_root

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def _normalize_color(value: Any) -> Optional[tuple[str, list[int]]]:
    """Convert a hex string or RGB 3-tuple/list into ``('#rrggbb', [r, g, b])``."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 3:
        try:
            rgb = [max(0, min(255, int(c))) for c in value]
            return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}", rgb
        except (TypeError, ValueError):
            return None
    if isinstance(value, str):
        match = _HEX_RE.match(value.strip())
        if match:
            hex_body = match.group(1).lower()
            rgb = [int(hex_body[i : i + 2], 16) for i in (0, 2, 4)]
            return f"#{hex_body}", rgb
    return None


def _normalize_direction(value: Any) -> Optional[str]:
    """Normalize direction values into editor-compatible labels."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in {"h", "hr", "horizontal", "横", "横排"}:
        return "horizontal"
    if text in {"v", "vr", "vertical", "竖", "竖排"}:
        return "vertical"
    if text in {"auto", "自动"}:
        return "auto"
    return text or None


def _normalize_alignment(value: Any) -> Optional[str]:
    """Normalize alignment values into editor-compatible labels."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in {"left", "center", "right", "auto"}:
        return text
    return text or None


def load_style_presets(repo_root: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """Load saved editor style presets from ``config/config.json`` (``app.saved_style_presets``)."""
    root = repo_root
    if root is None:
        try:
            root = find_repo_root()
        except RuntimeError:
            return {}

    config_path = root / "config" / "config.json"
    if not config_path.is_file():
        return {}
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}

    if not isinstance(data, dict):
        return {}
    app_cfg = data.get("app")
    if not isinstance(app_cfg, dict):
        return {}
    presets = app_cfg.get("saved_style_presets")
    if not isinstance(presets, dict):
        return {}
    return {str(k): copy.deepcopy(v) for k, v in presets.items() if isinstance(v, dict)}


def apply_style_to_region(region: dict[str, Any], style: dict[str, Any]) -> dict[str, Any]:
    """Apply style attributes to a region dictionary while keeping color pairs synchronized.

    Supports ``font_family``, ``font_size``, ``font_color`` / ``fg_colors``,
    ``stroke_color`` / ``bg_colors``, ``stroke_width``, ``line_spacing``,
    ``letter_spacing``, ``direction``, and ``alignment``.
    """
    if not isinstance(style, dict):
        return region

    if "font_family" in style and style["font_family"] is not None:
        region["font_family"] = str(style["font_family"])

    if "font_size" in style and style["font_size"] is not None:
        try:
            region["font_size"] = max(1, int(style["font_size"]))
        except (TypeError, ValueError):
            pass

    fg_raw = style.get("font_color") if "font_color" in style else style.get("fg_colors")
    if fg_raw is not None:
        normalized_fg = _normalize_color(fg_raw)
        if normalized_fg is not None:
            hex_val, rgb_val = normalized_fg
            region["font_color"] = hex_val
            region["fg_colors"] = rgb_val

    bg_raw = style.get("stroke_color") if "stroke_color" in style else style.get("bg_colors")
    if bg_raw is not None:
        normalized_bg = _normalize_color(bg_raw)
        if normalized_bg is not None:
            hex_val, rgb_val = normalized_bg
            region["stroke_color"] = hex_val
            region["bg_colors"] = rgb_val

    for numeric_key in ("stroke_width", "line_spacing", "letter_spacing", "angle"):
        if numeric_key in style and style[numeric_key] is not None:
            try:
                region[numeric_key] = float(style[numeric_key])
            except (TypeError, ValueError):
                pass

    if "direction" in style and style["direction"] is not None:
        norm_dir = _normalize_direction(style["direction"])
        if norm_dir is not None:
            region["direction"] = norm_dir

    if "alignment" in style and style["alignment"] is not None:
        norm_align = _normalize_alignment(style["alignment"])
        if norm_align is not None:
            region["alignment"] = norm_align

    return region


def apply_preset_to_page(
    json_path: Path,
    region_ids: list[int],
    preset_name: str,
    presets: dict[str, dict[str, Any]],
    *,
    all_regions: bool = False,
) -> dict[str, Any]:
    """Apply a named style preset onto selected regions inside one ``*_translations.json`` file."""
    if preset_name not in presets:
        raise ValueError(
            f"Style preset '{preset_name}' not found. Available: {', '.join(sorted(presets)) or '(none)'}"
        )
    target = Path(json_path)
    if not target.is_file():
        raise FileNotFoundError(f"Page JSON not found: {target}")

    with open(target, "r", encoding="utf-8") as handle:
        data = json.load(handle)

    if not isinstance(data, dict) or not data:
        raise ValueError(f"Invalid page JSON payload: {target}")

    image_key = next(iter(data.keys()))
    entry = data[image_key]
    if not isinstance(entry, dict) or not isinstance(entry.get("regions"), list):
        raise ValueError(f"Page JSON does not contain a 'regions' list: {target}")

    regions = entry["regions"]
    style_def = presets[preset_name]
    targets = list(range(len(regions))) if all_regions else sorted(set(int(i) for i in region_ids))
    updated = 0
    missing: list[int] = []
    for rid in targets:
        if 0 <= rid < len(regions) and isinstance(regions[rid], dict):
            apply_style_to_region(regions[rid], style_def)
            updated += 1
        else:
            missing.append(rid)

    _locked_save_json(target, data, ensure_ascii=False, indent=2)
    return {
        "ok": True,
        "json_path": str(target),
        "preset": preset_name,
        "regions_updated": updated,
        "missing": missing,
    }
