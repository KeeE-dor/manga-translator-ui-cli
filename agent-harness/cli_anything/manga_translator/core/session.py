"""Stateful session manager with undo/redo and cross-platform locked JSON writes."""

from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path
from typing import Any, Optional

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def _acquire_file_lock(handle: Any, timeout_sec: float = 5.0) -> None:
    """Acquire an exclusive advisory lock on an open file handle."""
    if os.name == "nt":
        deadline = time.monotonic() + timeout_sec
        while True:
            try:
                handle.seek(0)
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(" ")
                    handle.flush()
                    handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except (OSError, PermissionError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.03)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _release_file_lock(handle: Any) -> None:
    """Release an exclusive advisory lock acquired via ``_acquire_file_lock``."""
    if os.name == "nt":
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _locked_save_json(path: str | Path, data: Any, **dump_kwargs: Any) -> None:
    """Save JSON to ``path`` safely using ``r+`` mode under an exclusive file lock.

    Opens without truncating prior to lock acquisition, then performs ``seek(0)``,
    writes serialized UTF-8 content, calls ``truncate()``, ``flush()``, and ``fsync()``.
    """
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    if not target.exists():
        # Create atomically only if absent so concurrent writers never truncate an existing file.
        try:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
            os.close(fd)
        except FileExistsError:
            pass

    kwargs = {"ensure_ascii": False, "indent": 2}
    kwargs.update(dump_kwargs)
    serialized = json.dumps(data, **kwargs)

    with open(target, "r+", encoding="utf-8") as handle:
        _acquire_file_lock(handle)
        try:
            handle.seek(0)
            handle.write(serialized)
            handle.truncate()
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            _release_file_lock(handle)


def capture_page_snapshot(json_path: str | Path) -> Optional[dict[str, Any]]:
    """Capture a lightweight snapshot of editable region fields for one page JSON."""
    target = Path(json_path)
    if not target.is_file():
        return None
    try:
        with open(target, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None

    if not isinstance(raw, dict) or not raw:
        return None
    image_key = next(iter(raw.keys()))
    entry = raw[image_key]
    if not isinstance(entry, dict):
        return None

    regions = entry.get("regions")
    if not isinstance(regions, list):
        return None

    editable_keys = (
        "text",
        "translation",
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
    )
    region_states: list[dict[str, Any]] = []
    for reg in regions:
        if isinstance(reg, dict):
            region_states.append({k: copy.deepcopy(reg[k]) for k in editable_keys if k in reg})
        else:
            region_states.append({})

    return {
        "json_path": str(target),
        "image_key": image_key,
        "skip_font_scaling": entry.get("skip_font_scaling"),
        "skip_text_replacements": entry.get("skip_text_replacements"),
        "region_states": region_states,
        "regions_full": copy.deepcopy(regions),
        "region_count": len(regions),
    }


def _apply_page_snapshot(snapshot: dict[str, Any]) -> bool:
    """Restore lightweight editable region fields onto disk while preserving masks/overlays."""
    target = Path(snapshot["json_path"])
    if not target.is_file():
        return False
    with open(target, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    if not isinstance(raw, dict) or not raw:
        return False
    image_key = snapshot.get("image_key")
    if image_key not in raw:
        image_key = next(iter(raw.keys()))
    entry = raw[image_key]
    if not isinstance(entry, dict):
        return False
    regions = entry.get("regions")
    if not isinstance(regions, list):
        return False

    saved_regions_full = snapshot.get("regions_full")
    if isinstance(saved_regions_full, list) and len(saved_regions_full) != len(regions):
        entry["regions"] = copy.deepcopy(saved_regions_full)
    else:
        saved_states = snapshot.get("region_states") or []
        for idx, state in enumerate(saved_states):
            if idx >= len(regions) or not isinstance(regions[idx], dict):
                break
            for key in (
                "text",
                "translation",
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
            ):
                if key in state:
                    regions[idx][key] = copy.deepcopy(state[key])

    if snapshot.get("skip_font_scaling") is not None:
        entry["skip_font_scaling"] = snapshot["skip_font_scaling"]
    if snapshot.get("skip_text_replacements") is not None:
        entry["skip_text_replacements"] = snapshot["skip_text_replacements"]

    _locked_save_json(target, raw, ensure_ascii=False, indent=2)
    return True


class Session:
    """In-memory session container holding the active project and undo/redo history."""

    def __init__(
        self,
        project: Optional[dict[str, Any]] = None,
        project_path: Optional[str | Path] = None,
        *,
        max_history: int = 50,
    ) -> None:
        """Initialize a session with an optional preloaded project."""
        self.project: Optional[dict[str, Any]] = project
        self.project_path: Optional[Path] = Path(project_path).expanduser().resolve() if project_path else None
        self.undo_stack: list[dict[str, Any]] = []
        self.redo_stack: list[dict[str, Any]] = []
        self._modified: bool = False
        self.max_history: int = max(1, int(max_history))

    def has_project(self) -> bool:
        """Return True if a project dictionary is currently loaded."""
        return self.project is not None

    def set_project(
        self,
        project: dict[str, Any],
        path: Optional[str | Path] = None,
        *,
        modified: bool = False,
    ) -> None:
        """Load a new project into this session and reset undo/redo stacks."""
        self.project = project
        self.project_path = Path(path).expanduser().resolve() if path else None
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._modified = bool(modified)

    def mark_modified(self, modified: bool = True) -> None:
        """Explicitly update the dirty flag for the active project."""
        self._modified = bool(modified)

    def snapshot(
        self,
        label: str = "edit",
        *,
        page_files: Optional[list[str | Path]] = None,
    ) -> None:
        """Record the current project state (and optional page region snapshots) onto ``undo_stack``."""
        if self.project is None:
            return

        page_snapshots: list[dict[str, Any]] = []
        for p in page_files or []:
            snap = capture_page_snapshot(p)
            if snap is not None:
                page_snapshots.append(snap)

        entry: dict[str, Any] = {
            "label": label,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "project": copy.deepcopy(self.project),
            "page_snapshots": page_snapshots,
        }
        self.undo_stack.append(entry)
        if len(self.undo_stack) > self.max_history:
            self.undo_stack = self.undo_stack[-self.max_history :]
        self.redo_stack.clear()
        self._modified = True

    def undo(self) -> dict[str, Any]:
        """Restore the most recent snapshot from ``undo_stack`` and push current state to ``redo_stack``."""
        if self.project is None:
            raise RuntimeError("No project is currently loaded.")
        if not self.undo_stack:
            return {"ok": False, "error": "Nothing to undo.", "undo_depth": 0, "redo_depth": len(self.redo_stack)}

        previous = self.undo_stack.pop()
        prev_page_paths = [snap["json_path"] for snap in previous.get("page_snapshots") or []]
        current_page_snapshots = [
            snap
            for path in prev_page_paths
            if (snap := capture_page_snapshot(path)) is not None
        ]
        self.redo_stack.append(
            {
                "label": previous["label"],
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "project": copy.deepcopy(self.project),
                "page_snapshots": current_page_snapshots,
            }
        )

        self.project = copy.deepcopy(previous["project"])
        restored_pages = 0
        for snap in previous.get("page_snapshots") or []:
            if _apply_page_snapshot(snap):
                restored_pages += 1
        self._modified = True
        return {
            "ok": True,
            "label": previous["label"],
            "restored_pages": restored_pages,
            "undo_depth": len(self.undo_stack),
            "redo_depth": len(self.redo_stack),
        }

    def redo(self) -> dict[str, Any]:
        """Reapply the most recently undone snapshot from ``redo_stack``."""
        if self.project is None:
            raise RuntimeError("No project is currently loaded.")
        if not self.redo_stack:
            return {"ok": False, "error": "Nothing to redo.", "undo_depth": len(self.undo_stack), "redo_depth": 0}

        next_entry = self.redo_stack.pop()
        next_page_paths = [snap["json_path"] for snap in next_entry.get("page_snapshots") or []]
        current_page_snapshots = [
            snap
            for path in next_page_paths
            if (snap := capture_page_snapshot(path)) is not None
        ]
        self.undo_stack.append(
            {
                "label": next_entry["label"],
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "project": copy.deepcopy(self.project),
                "page_snapshots": current_page_snapshots,
            }
        )

        self.project = copy.deepcopy(next_entry["project"])
        restored_pages = 0
        for snap in next_entry.get("page_snapshots") or []:
            if _apply_page_snapshot(snap):
                restored_pages += 1
        self._modified = True
        return {
            "ok": True,
            "label": next_entry["label"],
            "restored_pages": restored_pages,
            "undo_depth": len(self.undo_stack),
            "redo_depth": len(self.redo_stack),
        }

    def history(self) -> dict[str, Any]:
        """Return summary metadata of undo and redo stacks."""
        return {
            "undo": [
                {"index": i, "label": item["label"], "timestamp": item["timestamp"], "pages": len(item.get("page_snapshots") or [])}
                for i, item in enumerate(self.undo_stack)
            ],
            "redo": [
                {"index": i, "label": item["label"], "timestamp": item["timestamp"], "pages": len(item.get("page_snapshots") or [])}
                for i, item in enumerate(self.redo_stack)
            ],
            "modified": self._modified,
        }

    def save_session(self, path: Optional[str | Path] = None) -> Path:
        """Persist the active project to disk and clear the dirty flag."""
        if self.project is None:
            raise RuntimeError("No project is currently loaded.")
        target = Path(path).expanduser().resolve() if path else self.project_path
        if target is None:
            raise ValueError("No project path specified. Pass --project or specify an output path.")
        self.project["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _locked_save_json(target, self.project, ensure_ascii=False, indent=2)
        self.project_path = target
        self._modified = False
        return target
