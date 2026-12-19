"""Project creation, scanning, profiles, and persistence for cli-anything-manga-translator."""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.core.session import _locked_save_json

SCHEMA_VERSION = 1

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
)

_SKIP_SUBDIRS: frozenset[str] = frozenset(
    {"chinese", "manga_translator_work", ".git", "__pycache__"}
)

PROJECT_PROFILES: dict[str, dict[str, Any]] = {
    "default": {
        "name": "default",
        "description": "Inherit repository config/config.json settings without overrides.",
        "config_overrides": {},
    },
    "hayai_fast": {
        "name": "hayai_fast",
        "description": "Fast extraction profile using hayai_ocr_v2_7.",
        "config_overrides": {
            "ocr": {"ocr": "hayai_ocr_v2_7"},
        },
    },
    "baberu_jp": {
        "name": "baberu_jp",
        "description": "Japanese OCR profile using baberu_ocr.",
        "config_overrides": {
            "ocr": {"ocr": "baberu_ocr"},
        },
    },
    "hq_blur": {
        "name": "hq_blur",
        "description": "Blur inpainter profile with blur_radius=15.",
        "config_overrides": {
            "inpainter": {"inpainter": "blur", "blur_radius": 15},
        },
    },
}

_NATURAL_CHUNK_RE = re.compile(r"(\d+)")


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _natural_sort_key(path: Path) -> list[Any]:
    """Build a case-insensitive natural sort key splitting numeric runs as integers."""
    text = path.name.lower()
    return [int(part) if part.isdigit() else part for part in _NATURAL_CHUNK_RE.split(text)]


def _empty_dedup_state() -> dict[str, Any]:
    """Return an empty cross-page deduplication and punctuation passthrough state."""
    return {
        "dedup_map": {},
        "dedup_texts": {},
        "punct_passthrough": {},
        "last_exported_at": None,
    }


def list_profiles() -> list[dict[str, Any]]:
    """Return available project profiles as a list of dictionaries."""
    return [copy.deepcopy(spec) for spec in PROJECT_PROFILES.values()]


def scan_input_images(inputs: list[str]) -> list[Path]:
    """Expand files and directories into a naturally sorted, deduplicated image list.

    Subdirectories named ``Chinese``, ``chinese``, ``manga_translator_work``, or ``.git``
    are skipped during recursion unless directly supplied as the root input directory.
    """
    collected: list[Path] = []
    seen: set[str] = set()

    def _add_if_image(candidate: Path) -> None:
        if candidate.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return
        resolved = candidate.resolve()
        norm_key = os.path.normcase(str(resolved))
        if norm_key not in seen:
            seen.add(norm_key)
            collected.append(resolved)

    for raw_input in inputs:
        target = Path(raw_input).expanduser()
        if not target.exists():
            raise FileNotFoundError(f"Input path does not exist: {raw_input}")

        if target.is_file():
            _add_if_image(target)
            continue

        root_dir = target.resolve()
        dir_images: list[Path] = []
        for current_root, dirnames, filenames in os.walk(root_dir):
            current_path = Path(current_root).resolve()
            # Skip generated/internal subdirectories, but never skip the root explicitly passed by user.
            dirnames[:] = sorted(
                [
                    d
                    for d in dirnames
                    if d.lower() not in _SKIP_SUBDIRS
                    or (current_path / d).resolve() == root_dir
                ],
                key=lambda name: [int(p) if p.isdigit() else p.lower() for p in _NATURAL_CHUNK_RE.split(name)],
            )
            for fname in sorted(
                filenames,
                key=lambda name: [int(p) if p.isdigit() else p.lower() for p in _NATURAL_CHUNK_RE.split(name)],
            ):
                candidate = current_path / fname
                if candidate.suffix.lower() in SUPPORTED_EXTENSIONS:
                    dir_images.append(candidate)

        dir_images.sort(key=lambda p: ([int(x) if x.isdigit() else x.lower() for x in _NATURAL_CHUNK_RE.split(str(p.relative_to(root_dir)))]))
        for img in dir_images:
            _add_if_image(img)

    return collected


def resolve_page_artifacts(image_path: str | Path, *, output_format: Optional[str] = None) -> dict[str, Optional[str]]:
    """Compute canonical work JSON, inpainted image, and Chinese output paths for one page."""
    img = Path(image_path).expanduser().resolve()
    parent = img.parent
    work_dir = parent / "manga_translator_work"

    canonical_json = work_dir / "json" / f"{img.stem}_translations.json"
    legacy_json = parent / f"{img.stem}_translations.json"
    json_path: Optional[str]
    if canonical_json.is_file():
        json_path = str(canonical_json)
    elif legacy_json.is_file():
        json_path = str(legacy_json)
    else:
        json_path = str(canonical_json)

    inpainted_candidate = work_dir / "inpainted" / f"{img.stem}_inpainted{img.suffix}"
    inpainted_path = str(inpainted_candidate) if inpainted_candidate.is_file() else None

    chinese_dir = parent if parent.name.lower() == "chinese" else parent / "Chinese"
    out_ext = f".{output_format.lstrip('.')}" if output_format and output_format.lower() != "none" else img.suffix
    output_candidate = chinese_dir / f"{img.stem}{out_ext}"
    output_path = str(output_candidate) if output_candidate.is_file() else None

    return {
        "json_path": json_path,
        "inpainted_path": inpainted_path,
        "output_path": output_path,
    }


def _infer_page_status(image_path: str, json_path: Optional[str], output_path: Optional[str], inpainted_path: Optional[str]) -> str:
    """Infer a concise lifecycle status label for a project page."""
    if output_path and Path(output_path).is_file():
        return "rendered"
    if json_path and Path(json_path).is_file():
        try:
            with open(json_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
            if isinstance(raw, dict) and raw:
                entry = next(iter(raw.values()))
                regions = entry.get("regions", []) if isinstance(entry, dict) else (entry if isinstance(entry, list) else [])
                if regions:
                    translated = sum(
                        1
                        for reg in regions
                        if isinstance(reg, dict) and str(reg.get("translation") or "").strip()
                    )
                    if translated == len(regions):
                        return "translated"
                    if translated > 0:
                        return "partial"
                return "extracted"
        except (OSError, json.JSONDecodeError, ValueError):
            return "extracted"
    if inpainted_path and Path(inpainted_path).is_file():
        return "inpainted"
    if Path(image_path).is_file():
        return "pending"
    return "missing"


def create_project(
    source_inputs: list[str],
    *,
    name: Optional[str] = None,
    profile: str = "default",
    config_overrides: Optional[dict[str, Any]] = None,
    output_path: Optional[str] = None,
) -> dict[str, Any]:
    """Create a new manga-translator project dictionary from input files/directories.

    Args:
        source_inputs: One or more image paths or directories to scan.
        name: Optional display name for the project.
        profile: Profile name from ``PROJECT_PROFILES``.
        config_overrides: Additional nested overrides merged on top of the profile.
        output_path: Optional JSON file path to immediately persist the new project.

    Returns:
        Project dictionary conforming to ``schema_version == 1``.
    """
    if profile not in PROJECT_PROFILES:
        raise ValueError(
            f"Unknown profile '{profile}'. Available profiles: {', '.join(sorted(PROJECT_PROFILES))}"
        )

    images = scan_input_images(source_inputs)
    if not images:
        raise ValueError("No supported image files found in the provided input paths.")

    now = _utc_now_iso()
    merged_overrides = copy.deepcopy(PROJECT_PROFILES[profile]["config_overrides"])
    if config_overrides:
        for key, value in config_overrides.items():
            if isinstance(value, dict) and isinstance(merged_overrides.get(key), dict):
                merged_overrides[key].update(copy.deepcopy(value))
            else:
                merged_overrides[key] = copy.deepcopy(value)

    resolved_name = name or (
        Path(source_inputs[0]).resolve().name if source_inputs else "manga_project"
    )
    pages: list[dict[str, Any]] = []
    for idx, img_path in enumerate(images):
        artifacts = resolve_page_artifacts(img_path)
        status = _infer_page_status(
            str(img_path),
            artifacts["json_path"],
            artifacts["output_path"],
            artifacts["inpainted_path"],
        )
        pages.append(
            {
                "page_index": idx,
                "image_path": str(img_path),
                "json_path": artifacts["json_path"],
                "output_path": artifacts["output_path"],
                "inpainted_path": artifacts["inpainted_path"],
                "status": status,
            }
        )

    project: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "name": resolved_name,
        "profile": profile,
        "created_at": now,
        "updated_at": now,
        "source_inputs": [str(Path(p).expanduser().resolve()) for p in source_inputs],
        "config_overrides": merged_overrides,
        "pages": pages,
        "dedup_state": _empty_dedup_state(),
        "glossary": {},
    }

    if output_path:
        save_project(project, output_path)
    return project


def open_project(path: str | Path) -> dict[str, Any]:
    """Load and validate an existing project JSON file."""
    project_path = Path(path).expanduser().resolve()
    if not project_path.is_file():
        raise FileNotFoundError(f"Project file not found: {project_path}")

    with open(project_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)

    if not isinstance(data, dict):
        raise ValueError(f"Invalid project file structure: {project_path}")
    if "pages" not in data or not isinstance(data["pages"], list):
        raise ValueError(f"Project file is missing a valid 'pages' list: {project_path}")

    data.setdefault("schema_version", SCHEMA_VERSION)
    data.setdefault("profile", "default")
    data.setdefault("config_overrides", {})
    data.setdefault("dedup_state", _empty_dedup_state())
    data.setdefault("glossary", {})
    return data


def save_project(project: dict[str, Any], path: str | Path) -> Path:
    """Persist ``project`` atomically to ``path`` using locked JSON write."""
    project["updated_at"] = _utc_now_iso()
    target = Path(path).expanduser().resolve()
    _locked_save_json(target, project, ensure_ascii=False, indent=2)
    return target


def refresh_project_pages(project: dict[str, Any]) -> dict[str, Any]:
    """Refresh on-disk artifact paths and statuses for all pages in ``project``."""
    fmt = ((project.get("config_overrides") or {}).get("cli") or {}).get("format")
    for page in project.get("pages", []):
        img_path = page.get("image_path", "")
        if not img_path:
            continue
        artifacts = resolve_page_artifacts(img_path, output_format=fmt)
        page["json_path"] = artifacts["json_path"]
        if artifacts["inpainted_path"] is not None:
            page["inpainted_path"] = artifacts["inpainted_path"]
        if artifacts["output_path"] is not None:
            page["output_path"] = artifacts["output_path"]
        page["status"] = _infer_page_status(
            img_path,
            page.get("json_path"),
            page.get("output_path"),
            page.get("inpainted_path"),
        )
    project["updated_at"] = _utc_now_iso()
    return project


def parse_pages_spec(spec: Optional[str], total_pages: int) -> list[int]:
    """Parse a page selection expression such as ``"0,2-4"`` into sorted page indices."""
    if not spec or not spec.strip():
        return list(range(total_pages))

    indices: set[int] = set()
    for token in spec.split(","):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            start = int(bounds[0].strip())
            end = int(bounds[1].strip())
            if start > end:
                start, end = end, start
            for idx in range(start, end + 1):
                if 0 <= idx < total_pages:
                    indices.add(idx)
        else:
            idx = int(part)
            if 0 <= idx < total_pages:
                indices.add(idx)

    if not indices and total_pages > 0:
        raise ValueError(f"Page specification '{spec}' matched no valid pages (0..{total_pages - 1}).")
    return sorted(indices)


def project_info(project: dict[str, Any], project_path: Optional[Path] = None) -> dict[str, Any]:
    """Return a concise summary dictionary describing a loaded project."""
    pages = project.get("pages", [])
    status_counts: dict[str, int] = {}
    for page in pages:
        status = str(page.get("status") or "pending")
        status_counts[status] = status_counts.get(status, 0) + 1

    dedup_state = project.get("dedup_state") or {}
    return {
        "schema_version": project.get("schema_version", SCHEMA_VERSION),
        "name": project.get("name", ""),
        "project_path": str(project_path) if project_path else None,
        "profile": project.get("profile", "default"),
        "created_at": project.get("created_at"),
        "updated_at": project.get("updated_at"),
        "source_inputs": list(project.get("source_inputs") or []),
        "page_count": len(pages),
        "status_counts": status_counts,
        "config_overrides": copy.deepcopy(project.get("config_overrides") or {}),
        "dedup_keys": len(dedup_state.get("dedup_map") or {}),
        "punct_passthrough_count": len(dedup_state.get("punct_passthrough") or {}),
        "glossary_terms": len(project.get("glossary") or {}),
    }
