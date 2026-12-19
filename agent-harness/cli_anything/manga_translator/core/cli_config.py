"""Global CLI preferences loader/saver (config/cli_config.json + config/cli_config.example.json)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.utils.manga_backend import find_repo_root

CLI_CONFIG_FILENAME = "cli_config.json"
CLI_CONFIG_EXAMPLE_FILENAME = "cli_config.example.json"

DEFAULT_CLI_CONFIG: dict[str, Any] = {
    "via": "agent",
    "self_translate": True,
    "concurrent": True,
    "target_lang": "CHS",
    "prompt_file": None,
    "batch_pages": 5,
    "batch_regions": 150,
    "max_retries": 3,
    "prompt_refresh_every": 30,
    "skip_on_refusal": True,
    "semantic_linebreak": None,
    "multimodal": False,
    "multimodal_max_size": 1280,
    "delete_old_chat": True,
    "glossary": None,
    "extract_glossary": None,
    "save_glossary": False,
    "save_glossary_name": None,
    "preset": "chinese_png",
    "inpaint": True,
    "render": True,
    "overwrite": True,
    "port": 3006,
    "cdp_port": 9333,
    "mention": "Gemlatch",
    "web_model": None,
    "ui_mode": None,
    "gemlatch_bin": None,
    "timeout_sec": 3600,
    "gemlatch_timeout_sec": 600,
    "daemon_idle_timeout": 600,
    "api_provider": None,
    "api_model": None,
    "api_base": None,
    "context_size": None,
}

GEMLATCH_ONLY_OPTIONS = frozenset(
    {
        "port",
        "cdp_port",
        "mention",
        "web_model",
        "ui_mode",
        "gemlatch_bin",
        "delete_old_chat",
        "gemlatch_timeout_sec",
    }
)


def get_cli_config_paths(repo_root: Optional[Path] = None) -> tuple[Path, Path]:
    """Return ``(user_config_path, example_config_path)`` under ``<repo_root>/config/``."""
    root = repo_root if repo_root is not None else find_repo_root()
    cfg_dir = root / "config"
    return cfg_dir / CLI_CONFIG_FILENAME, cfg_dir / CLI_CONFIG_EXAMPLE_FILENAME


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return loaded
    except Exception:
        pass
    return {}


def load_cli_config(repo_root: Optional[Path] = None) -> dict[str, Any]:
    """Load merged CLI config: ``DEFAULT_CLI_CONFIG`` <- ``cli_config.example.json`` <- ``cli_config.json``."""
    merged = dict(DEFAULT_CLI_CONFIG)
    try:
        user_path, example_path = get_cli_config_paths(repo_root)
    except Exception:
        return merged

    if example_path.is_file():
        merged.update(_read_json_dict(example_path))
    if user_path.is_file():
        merged.update(_read_json_dict(user_path))
    return merged


def save_cli_config(config_data: dict[str, Any], repo_root: Optional[Path] = None) -> Path:
    """Atomically write user CLI preferences to ``config/cli_config.json``."""
    user_path, _example_path = get_cli_config_paths(repo_root)
    user_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = user_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(config_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(user_path)
    return user_path


def validate_cli_mode_exclusivity(
    *,
    via: str,
    self_translate: bool,
    via_from_cli: bool,
    self_translate_from_cli: bool,
    explicit_gemlatch_opts: Optional[list[str]] = None,
) -> tuple[str, bool]:
    """Resolve effective ``(via, self_translate)`` while enforcing strict mutual exclusion.

    Raises:
        ValueError: When Agent self-translation and GemLatch outsourcing are requested together.
    """
    norm_via = str(via or "gemlatch").strip().lower()
    if norm_via not in {"agent", "gemlatch", "api", "cmd", "builtin"}:
        raise ValueError(
            f"Unsupported --via mode '{via}'. Expected agent, gemlatch, api, cmd, or builtin."
        )
    explicit_gl = list(explicit_gemlatch_opts or [])

    if norm_via == "api":
        if self_translate and (self_translate_from_cli or not via_from_cli):
            raise ValueError(
                "--self-translate / self_translate=true cannot be combined with --via api; direct API mode and Agent self-translation are mutually exclusive."
            )
        if explicit_gl:
            flags = ", ".join(f"--{k.replace('_', '-')}" for k in sorted(explicit_gl))
            raise ValueError(
                f"Direct API mode (--via api) is mutually exclusive with GemLatch-only option(s): {flags}."
            )
        return "api", False

    # Both flags explicitly passed on the command line in conflict
    if via_from_cli and self_translate_from_cli:
        if self_translate and norm_via != "agent":
            raise ValueError(
                f"--self-translate cannot be combined with --via {norm_via}; "
                "Agent self-translation and GemLatch outsourcing are mutually exclusive."
            )
        if not self_translate and norm_via == "agent":
            raise ValueError(
                "--no-self-translate cannot be combined with --via agent."
            )

    # Single CLI flag overrides config file cleanly
    if self_translate_from_cli and not via_from_cli:
        if self_translate:
            norm_via = "agent"
        elif norm_via == "agent":
            norm_via = "gemlatch"
    elif via_from_cli and not self_translate_from_cli:
        self_translate = norm_via == "agent"
    else:
        # Both came from config file: enforce consistency
        if self_translate and norm_via != "agent":
            raise ValueError(
                f"Invalid CLI config: 'via': '{norm_via}' and 'self_translate': true are mutually exclusive. "
                "Set either via='agent' + self_translate=true, or via='gemlatch' + self_translate=false."
            )
        if norm_via == "agent":
            self_translate = True

    if norm_via == "agent" and explicit_gl:
        flags = ", ".join(f"--{k.replace('_', '-')}" for k in sorted(explicit_gl))
        raise ValueError(
            f"Agent self-translation mode (--via agent / --self-translate) is mutually exclusive "
            f"with GemLatch-only option(s): {flags}."
        )

    return norm_via, bool(self_translate)
