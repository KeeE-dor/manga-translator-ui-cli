"""Thread-safe standalone glossary & ephemeral session terminology extraction."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

from cli_anything.manga_translator.utils.manga_backend import find_repo_root

GLOSSARIES_SUBDIR = Path("dict") / "glossaries"
STANDARD_CATEGORIES: tuple[str, ...] = (
    "Person",
    "Location",
    "Org",
    "Item",
    "Skill",
    "Creature",
)
_CATEGORY_MAP: dict[str, str] = {
    "person": "Person",
    "character": "Person",
    "char": "Person",
    "name": "Person",
    "location": "Location",
    "place": "Location",
    "loc": "Location",
    "org": "Org",
    "organization": "Org",
    "organisation": "Org",
    "faction": "Org",
    "group": "Org",
    "team": "Org",
    "item": "Item",
    "object": "Item",
    "weapon": "Item",
    "artifact": "Item",
    "skill": "Skill",
    "ability": "Skill",
    "magic": "Skill",
    "creature": "Creature",
    "monster": "Creature",
    "species": "Creature",
    "animal": "Creature",
}

NEW_TERMS_START_MARKER = "<<<NEW_TERMS_START>>>"
NEW_TERMS_END_MARKER = "<<<NEW_TERMS_END>>>"

_FENCE_LINE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*$")


def _norm_key(text: str) -> str:
    return " ".join(str(text or "").strip().lower().split())


def _canonical_category(raw: Optional[str]) -> str:
    key = _norm_key(raw or "")
    if not key:
        return "Person"
    if key in _CATEGORY_MAP:
        return _CATEGORY_MAP[key]
    for cat in STANDARD_CATEGORIES:
        if cat.lower() == key:
            return cat
    return "Person"


def empty_glossary_data() -> dict[str, list[dict[str, Any]]]:
    """Return an empty 6-category glossary structure."""
    return {cat: [] for cat in STANDARD_CATEGORIES}


def _repo_root_or_none(repo_root: Optional[Path]) -> Optional[Path]:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    try:
        return find_repo_root()
    except Exception:
        return None


def resolve_glossary_path(
    name_or_path: str,
    repo_root: Optional[Path] = None,
    *,
    for_save: bool = False,
) -> Path:
    """Resolve a glossary name or file path to a concrete ``Path``."""
    raw = str(name_or_path or "").strip()
    if not raw:
        raise ValueError("Glossary name or path must not be empty.")
    expanded = Path(raw).expanduser()
    has_sep = ("/" in raw) or ("\\" in raw) or (expanded.parent != Path("."))
    if expanded.is_absolute() or (has_sep and (expanded.exists() or for_save)):
        return expanded.resolve()

    root = _repo_root_or_none(repo_root)
    base_dir = (root / GLOSSARIES_SUBDIR) if root is not None else Path.cwd() / GLOSSARIES_SUBDIR

    if for_save:
        if expanded.suffix.lower() in {".yaml", ".yml", ".json"}:
            return (base_dir / expanded.name).resolve()
        return (base_dir / f"{expanded.name}.yaml").resolve()

    candidates: list[Path] = []
    if expanded.suffix.lower() in {".yaml", ".yml", ".json"}:
        candidates.append(base_dir / expanded.name)
    else:
        candidates.extend(
            [
                base_dir / raw,
                base_dir / f"{raw}.yaml",
                base_dir / f"{raw}.yml",
                base_dir / f"{raw}.json",
            ]
        )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    if expanded.exists():
        return expanded.resolve()
    return candidates[0].resolve()


def _normalize_entry_dict(item: Any, default_cat: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(item, dict):
        return out
    orig = str(item.get("original") or item.get("source") or item.get("src") or "").strip()
    trans = str(item.get("translation") or item.get("target") or item.get("dst") or "").strip()
    cat = _canonical_category(item.get("category") or default_cat)
    if orig and trans:
        entry: dict[str, Any] = {"original": orig, "translation": trans}
        if item.get("note"):
            entry["note"] = str(item["note"]).strip()
        out.append(entry)
    aliases = item.get("aliases")
    if isinstance(aliases, list):
        for alias in aliases:
            if isinstance(alias, dict):
                a_orig = str(alias.get("original") or "").strip()
                a_trans = str(alias.get("translation") or trans).strip()
                if a_orig and a_trans:
                    out.append({"original": a_orig, "translation": a_trans})
            elif isinstance(alias, str) and alias.strip() and trans:
                out.append({"original": alias.strip(), "translation": trans})
    return out


def _normalize_glossary_payload(loaded: Any) -> dict[str, list[dict[str, Any]]]:
    data = empty_glossary_data()
    if not isinstance(loaded, dict):
        return data

    body: Any = loaded.get("glossary") if isinstance(loaded.get("glossary"), dict) else loaded
    if not isinstance(body, dict):
        return data

    has_category_lists = any(
        _norm_key(k) in _CATEGORY_MAP or k in STANDARD_CATEGORIES
        for k in body.keys()
    )
    if has_category_lists:
        for key, val in body.items():
            cat = _canonical_category(key)
            if isinstance(val, list):
                for item in val:
                    data[cat].extend(_normalize_entry_dict(item, cat))
            elif isinstance(val, dict):
                for orig, trans in val.items():
                    if str(orig).strip() and str(trans).strip():
                        data[cat].append({"original": str(orig).strip(), "translation": str(trans).strip()})
        return data

    # Flat {"original": "translation"} map -> Person
    for orig, trans in body.items():
        if isinstance(orig, str) and isinstance(trans, str) and orig.strip() and trans.strip():
            data["Person"].append({"original": orig.strip(), "translation": trans.strip()})
    return data


def load_glossary_file(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Load a glossary YAML/YML/JSON file into the canonical 6-category structure."""
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Glossary file not found: {p}")
    raw = p.read_text(encoding="utf-8")
    suffix = p.suffix.lower()
    loaded: Any = None
    if suffix == ".json":
        loaded = json.loads(raw)
    else:
        try:
            import yaml  # type: ignore

            loaded = yaml.safe_load(raw)
        except Exception:
            loaded = json.loads(raw)
    return _normalize_glossary_payload(loaded)


def _merge_glossary_data(
    base: dict[str, list[dict[str, Any]]],
    incoming: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    merged = empty_glossary_data()
    seen: set[str] = set()
    for src in (base, incoming):
        if not isinstance(src, dict):
            continue
        for cat in STANDARD_CATEGORIES:
            rows = src.get(cat) or []
            if not isinstance(rows, list):
                continue
            for item in rows:
                for norm in _normalize_entry_dict(item, cat):
                    key = _norm_key(norm["original"])
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    merged[cat].append(norm)
    return merged


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".glossary_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def save_glossary_file(
    path: Path,
    glossary_data: dict[str, list[dict[str, Any]]],
) -> Path:
    """Merge with existing glossary file (if any) and atomically write YAML/JSON."""
    target = Path(path).expanduser().resolve()
    incoming = _normalize_glossary_payload({"glossary": glossary_data})
    existing = empty_glossary_data()
    if target.is_file():
        try:
            existing = load_glossary_file(target)
        except Exception:
            existing = empty_glossary_data()
    combined = _merge_glossary_data(existing, incoming)
    payload = {"glossary": combined}

    if target.suffix.lower() == ".json":
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    else:
        try:
            import yaml  # type: ignore

            content = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
        except Exception:
            target = target.with_suffix(".json")
            content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    _atomic_write_text(target, content)
    return target


def list_glossary_files(repo_root: Optional[Path] = None) -> list[dict[str, Any]]:
    """List glossary files under ``<repo_root>/dict/glossaries/``."""
    root = _repo_root_or_none(repo_root)
    if root is None:
        return []
    gloss_dir = root / GLOSSARIES_SUBDIR
    if not gloss_dir.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for p in sorted(gloss_dir.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file() or p.suffix.lower() not in {".yaml", ".yml", ".json"}:
            continue
        term_count = 0
        try:
            loaded = load_glossary_file(p)
            term_count = sum(len(v) for v in loaded.values())
        except Exception:
            term_count = 0
        results.append(
            {
                "name": p.stem,
                "filename": p.name,
                "path": str(p.resolve()),
                "term_count": term_count,
            }
        )
    return results


def _iter_report_strings(obj: Any, depth: int = 0) -> list[str]:
    if depth > 4:
        return []
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        out: list[str] = []
        for item in obj:
            out.extend(_iter_report_strings(item, depth + 1))
        return out
    if isinstance(obj, dict):
        out = []
        for val in obj.values():
            out.extend(_iter_report_strings(val, depth + 1))
        return out
    return []


def parse_new_terms_block(report_data: Any) -> list[dict[str, str]]:
    """Extract TSV term rows delimited by ``<<<NEW_TERMS_START>>>`` and ``<<<NEW_TERMS_END>>>``."""
    if report_data is None:
        return []
    if isinstance(report_data, dict):
        priority_keys = ("summary", "details", "web_reply", "web_reply_excerpt", "result")
        candidates: list[str] = []
        for key in priority_keys:
            if key in report_data:
                candidates.extend(_iter_report_strings(report_data[key]))
        if not candidates:
            candidates.extend(_iter_report_strings(report_data))
    else:
        candidates = _iter_report_strings(report_data)

    terms: list[dict[str, str]] = []
    seen: set[str] = set()
    for text in candidates:
        start_idx = text.find(NEW_TERMS_START_MARKER)
        if start_idx == -1:
            continue
        end_idx = text.find(NEW_TERMS_END_MARKER, start_idx + len(NEW_TERMS_START_MARKER))
        if end_idx == -1:
            continue
        block = text[start_idx + len(NEW_TERMS_START_MARKER) : end_idx]
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or _FENCE_LINE_RE.match(line):
                continue
            parts = [p.strip() for p in line.split("\t")]
            if len(parts) >= 3:
                cat = _canonical_category(parts[0])
                orig = parts[1]
                trans = parts[2]
            elif len(parts) == 2:
                cat = "Person"
                orig = parts[0]
                trans = parts[1]
            else:
                continue
            if not orig or not trans:
                continue
            low_pair = (_norm_key(orig), _norm_key(trans))
            if low_pair == ("original", "translation") or low_pair == ("category", "original"):
                continue
            key = _norm_key(orig)
            if key in seen:
                continue
            seen.add(key)
            terms.append({"category": cat, "original": orig, "translation": trans})
    return terms


def load_extract_glossary_default(repo_root: Optional[Path] = None) -> bool:
    """Read ``translator.extract_glossary`` from ``config/config.json`` (default ``False``)."""
    root = _repo_root_or_none(repo_root)
    if root is None:
        return False
    cfg_path = root / "config" / "config.json"
    if not cfg_path.is_file():
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        translator_cfg = data.get("translator") if isinstance(data, dict) else {}
        if isinstance(translator_cfg, dict):
            return bool(translator_cfg.get("extract_glossary", False))
    except Exception:
        return False
    return False


class SessionGlossary:
    """Thread-safe ephemeral glossary for a single translation/pipeline session."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, list[dict[str, Any]]] = empty_glossary_data()
        self._flat: dict[str, str] = {}
        self._keys_norm: set[str] = set()

    def clear(self) -> None:
        """Destroy all in-memory glossary entries."""
        with self._lock:
            self._data = empty_glossary_data()
            self._flat = {}
            self._keys_norm = set()

    def _add_term_locked(self, category: str, original: str, translation: str) -> bool:
        orig = str(original or "").strip()
        trans = str(translation or "").strip()
        if not orig or not trans:
            return False
        key = _norm_key(orig)
        if key in self._keys_norm:
            return False
        cat = _canonical_category(category)
        self._keys_norm.add(key)
        self._data[cat].append({"original": orig, "translation": trans})
        self._flat[orig] = trans
        return True

    def load_initial(
        self,
        name_or_path: Optional[str],
        repo_root: Optional[Path] = None,
        extra_flat: Optional[dict[str, str]] = None,
    ) -> None:
        """Reset session glossary and optionally load a file plus extra flat terms."""
        with self._lock:
            self.clear()
            if name_or_path:
                resolved = resolve_glossary_path(name_or_path, repo_root=repo_root, for_save=False)
                loaded = load_glossary_file(resolved)
                for cat in STANDARD_CATEGORIES:
                    for item in loaded.get(cat) or []:
                        self._add_term_locked(cat, item.get("original", ""), item.get("translation", ""))
            if isinstance(extra_flat, dict):
                for orig, trans in extra_flat.items():
                    if isinstance(orig, str) and isinstance(trans, str):
                        self._add_term_locked("Person", orig, trans)

    def merge_terms(self, terms: list[dict[str, Any]]) -> int:
        """Merge newly extracted terms without overwriting existing originals; return added count."""
        if not terms:
            return 0
        added = 0
        with self._lock:
            for item in terms:
                if not isinstance(item, dict):
                    continue
                cat = str(item.get("category") or "Person")
                orig = str(item.get("original") or item.get("source") or "")
                trans = str(item.get("translation") or item.get("target") or "")
                if self._add_term_locked(cat, orig, trans):
                    added += 1
        return added

    def match_for_texts(self, texts: Iterable[str]) -> dict[str, str]:
        """Return ``original -> translation`` entries matching any substring in ``texts``."""
        haystack = "\n".join(str(t or "") for t in texts)
        if not haystack:
            return {}
        with self._lock:
            snapshot = list(self._flat.items())
        if not snapshot:
            return {}
        hay_lower = haystack.lower()
        matched: list[tuple[str, str]] = []
        for orig, trans in snapshot:
            if orig in haystack or orig.lower() in hay_lower:
                matched.append((orig, trans))
        matched.sort(key=lambda kv: (-len(kv[0]), kv[0]))
        return dict(matched)

    def to_flat_dict(self) -> dict[str, str]:
        with self._lock:
            return dict(self._flat)

    def count(self) -> int:
        with self._lock:
            return len(self._flat)

    def export_data(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            return {cat: [dict(row) for row in rows] for cat, rows in self._data.items()}

    def save_to(self, name_or_path: str, repo_root: Optional[Path] = None) -> Path:
        """Persist current session glossary to disk (merging if target exists)."""
        with self._lock:
            snapshot = self.export_data()
        target = resolve_glossary_path(name_or_path, repo_root=repo_root, for_save=True)
        return save_glossary_file(target, snapshot)
