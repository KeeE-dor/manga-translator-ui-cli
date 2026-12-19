"""Environment diagnostics (`manga-translator-ui-cli doctor`).

Performs read-only checks on Python/Conda runtime, repository layout,
required/optional packages, PyTorch/CUDA GPU readiness, CLI & desktop configs,
sanitized API credentials, models directory, and optional GemLatch gateway.
"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.core.api_translator import inspect_api_config
from cli_anything.manga_translator.core.cli_config import get_cli_config_paths, load_cli_config
from cli_anything.manga_translator.core.gemlatch_translator import check_gemlatch_health
from cli_anything.manga_translator.utils.manga_backend import find_gemlatch_binary, find_repo_root


def _make_check(
    name: str,
    status: str,
    summary: str,
    *,
    details: Optional[dict[str, Any]] = None,
    fix_hint: str = "",
) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,  # "ok" | "warn" | "error"
        "summary": summary,
        "details": details or {},
        "fix_hint": fix_hint,
    }


def _check_python() -> dict[str, Any]:
    ver = sys.version_info
    ver_str = f"{ver.major}.{ver.minor}.{ver.micro}"
    conda_env = os.environ.get("CONDA_DEFAULT_ENV") or ""
    details = {
        "version": ver_str,
        "executable": sys.executable,
        "platform": platform.platform(),
        "conda_env": conda_env,
    }
    if (ver.major, ver.minor) < (3, 10):
        return _make_check(
            "python",
            "error",
            f"Python {ver_str} is below required >=3.10",
            details=details,
            fix_hint="Install Python 3.12 (recommended via Conda: conda create -n manga-env python=3.12 -y).",
        )
    env_label = f" (conda: {conda_env})" if conda_env else ""
    return _make_check("python", "ok", f"Python {ver_str}{env_label}", details=details)


def _check_repo_root(repo_root: Optional[Path] = None) -> tuple[dict[str, Any], Optional[Path]]:
    try:
        root = repo_root if repo_root is not None else find_repo_root()
    except Exception as exc:
        return (
            _make_check(
                "repo_root",
                "error",
                f"Failed to locate manga-translator-ui repository root: {exc}",
                fix_hint="Run inside the manga-translator-ui directory or set MANGA_TRANSLATOR_HOME.",
            ),
            None,
        )
    has_pkg = (root / "manga_translator").is_dir()
    has_cfg = (root / "config").is_dir()
    has_harness = (root / "agent-harness").is_dir()
    details = {
        "path": str(root),
        "has_manga_translator": has_pkg,
        "has_config_dir": has_cfg,
        "has_agent_harness": has_harness,
    }
    if not has_pkg or not has_cfg:
        return (
            _make_check(
                "repo_root",
                "error",
                f"Repository root incomplete at {root}",
                details=details,
                fix_hint="Ensure manga_translator/ and config/ exist in the repository root.",
            ),
            root,
        )
    return _make_check("repo_root", "ok", str(root), details=details), root


def _check_packages() -> dict[str, Any]:
    required = ["click", "prompt_toolkit"]
    recommended = ["yaml", "PIL", "numpy", "cv2"]
    installed: dict[str, bool] = {}
    for mod in required + recommended:
        installed[mod] = importlib.util.find_spec(mod) is not None

    missing_req = [m for m in required if not installed[m]]
    missing_rec = [m for m in recommended if not installed[m]]
    details = {
        "installed": installed,
        "missing_required": missing_req,
        "missing_recommended": missing_rec,
    }
    if missing_req:
        return _make_check(
            "packages",
            "error",
            f"Missing required CLI packages: {', '.join(missing_req)}",
            details=details,
            fix_hint="Run: pip install -e ./agent-harness",
        )
    if missing_rec:
        return _make_check(
            "packages",
            "warn",
            f"Core CLI OK; optional vision/YAML packages missing: {', '.join(missing_rec)}",
            details=details,
            fix_hint="Run: pip install pyyaml pillow numpy opencv-python",
        )
    return _make_check("packages", "ok", "All required and recommended packages available", details=details)


def _check_torch_cuda() -> dict[str, Any]:
    if importlib.util.find_spec("torch") is None:
        return _make_check(
            "torch_cuda",
            "warn",
            "PyTorch not installed (CLI-only / remote API mode only; local OCR/inpaint requires PyTorch)",
            details={"installed": False, "cuda_available": False},
            fix_hint="Install PyTorch with CUDA: pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124",
        )
    try:
        import torch  # type: ignore

        version = str(getattr(torch, "__version__", "unknown"))
        cuda_ok = bool(torch.cuda.is_available())
        details: dict[str, Any] = {
            "installed": True,
            "version": version,
            "cuda_available": cuda_ok,
            "cuda_version": getattr(torch.version, "cuda", None),
        }
        if cuda_ok:
            dev_count = int(torch.cuda.device_count())
            if dev_count > 0:
                gpu_name = str(torch.cuda.get_device_name(0))
                props = torch.cuda.get_device_properties(0)
                vram_gb = round(float(props.total_memory) / (1024 ** 3), 2)
                details.update({"device_count": dev_count, "gpu_name": gpu_name, "vram_gb": vram_gb})
                return _make_check(
                    "torch_cuda",
                    "ok",
                    f"PyTorch {version} + CUDA {details['cuda_version']} ({gpu_name}, {vram_gb} GB VRAM)",
                    details=details,
                )
        return _make_check(
            "torch_cuda",
            "warn",
            f"PyTorch {version} installed (CPU-only; CUDA unavailable)",
            details=details,
            fix_hint="Install CUDA-enabled PyTorch if you have an NVIDIA GPU, or run with CPU.",
        )
    except Exception as exc:
        return _make_check(
            "torch_cuda",
            "warn",
            f"PyTorch import failed: {exc}",
            details={"installed": True, "error": str(exc)},
            fix_hint="Reinstall PyTorch matching your Python/CUDA version.",
        )


def _check_configs(root: Optional[Path]) -> tuple[dict[str, Any], dict[str, Any]]:
    if root is None:
        return (
            _make_check("configs", "error", "Skipped (repo root unavailable)"),
            {},
        )
    cli_cfg_path, example_path = get_cli_config_paths(repo_root=root)
    desktop_cfg_path = root / "config" / "config.json"
    details: dict[str, Any] = {
        "cli_config_path": str(cli_cfg_path),
        "cli_config_exists": cli_cfg_path.is_file(),
        "cli_config_example_exists": example_path.is_file(),
        "desktop_config_path": str(desktop_cfg_path),
        "desktop_config_exists": desktop_cfg_path.is_file(),
    }
    try:
        cli_cfg = load_cli_config(repo_root=root)
        details["effective_via"] = cli_cfg.get("via")
        details["self_translate"] = cli_cfg.get("self_translate")
        details["concurrent"] = cli_cfg.get("concurrent")
    except Exception as exc:
        return (
            _make_check(
                "configs",
                "error",
                f"Invalid CLI config: {exc}",
                details=details,
                fix_hint=f"Fix or recreate {cli_cfg_path} from {example_path}.",
            ),
            {},
        )

    if desktop_cfg_path.is_file():
        try:
            json.loads(desktop_cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return (
                _make_check(
                    "configs",
                    "error",
                    f"Desktop config/config.json is invalid JSON: {exc}",
                    details=details,
                    fix_hint="Repair config/config.json or copy from config/config-example.json.",
                ),
                cli_cfg,
            )

    if not cli_cfg_path.is_file():
        return (
            _make_check(
                "configs",
                "warn",
                f"config/cli_config.json not created yet (using defaults: via={cli_cfg.get('via')})",
                details=details,
                fix_hint="Run: manga-translator-ui-cli config cli-init",
            ),
            cli_cfg,
        )
    return (
        _make_check(
            "configs",
            "ok",
            f"CLI config OK (via={cli_cfg.get('via')}, concurrent={cli_cfg.get('concurrent')})",
            details=details,
        ),
        cli_cfg,
    )


def _check_models(root: Optional[Path]) -> dict[str, Any]:
    if root is None:
        return _make_check("models", "warn", "Skipped (repo root unavailable)")
    models_dir = root / "models"
    if not models_dir.is_dir():
        return _make_check(
            "models",
            "warn",
            f"Models directory not found at {models_dir} (models will download on first run)",
            details={"path": str(models_dir), "exists": False, "file_count": 0},
            fix_hint="Models auto-download on first extraction/inpainting run; set HF_ENDPOINT=https://hf-mirror.com in China.",
        )
    file_count = sum(1 for p in models_dir.rglob("*") if p.is_file())
    details = {"path": str(models_dir), "exists": True, "file_count": file_count}
    if file_count == 0:
        return _make_check(
            "models",
            "warn",
            f"Models directory exists at {models_dir} but is empty (will download on first run)",
            details=details,
            fix_hint="Set HF_ENDPOINT=https://hf-mirror.com if HuggingFace downloads are slow.",
        )
    return _make_check("models", "ok", f"Models directory ready ({file_count} files)", details=details)


def _check_api(root: Optional[Path]) -> dict[str, Any]:
    try:
        info = inspect_api_config(repo_root=root)
    except Exception as exc:
        return _make_check(
            "api",
            "warn",
            f"API inspection failed: {exc}",
            details={"error": str(exc)},
            fix_hint="Configure .env and config/config.json if you plan to use --via api.",
        )
    ok = bool(info.get("ok"))
    provider = info.get("provider") or "unknown"
    model = info.get("model") or "unset"
    slots = info.get("slot_count", 0)
    if ok:
        return _make_check(
            "api",
            "ok",
            f"API ready (provider={provider}, model={model}, slots={slots})",
            details=info,
        )
    return _make_check(
        "api",
        "warn",
        f"API not ready (provider={provider}, model={model}, slots={slots})",
        details=info,
        fix_hint="Set API keys in .env or config/config.json if you want to use --via api.",
    )


def _check_gemlatch(cli_cfg: dict[str, Any]) -> dict[str, Any]:
    effective_via = str(cli_cfg.get("via") or "agent").strip().lower()
    try:
        port = int(cli_cfg.get("port") or 3006)
    except (TypeError, ValueError):
        port = 3006
    try:
        cdp_port = int(cli_cfg.get("cdp_port") or 9333)
    except (TypeError, ValueError):
        cdp_port = 9333
    gemlatch_bin = cli_cfg.get("gemlatch_bin")
    try:
        binary = find_gemlatch_binary(gemlatch_bin)
    except Exception:
        binary = None
    if not binary:
        status = "warn"
        msg = (
            "GemLatch binary not found (optional unless using --via gemlatch)"
            if effective_via != "gemlatch"
            else "GemLatch binary not found while default via=gemlatch"
        )
        return _make_check(
            "gemlatch",
            status,
            msg,
            details={"binary": None, "effective_via": effective_via},
            fix_hint="Install gemlatch or switch default mode with: manga-translator-ui-cli config cli-set via agent",
        )
    try:
        health = check_gemlatch_health(port=port, cdp_port=cdp_port, gemlatch_bin=binary)
        if health.get("ok"):
            return _make_check(
                "gemlatch",
                "ok",
                f"GemLatch reachable (port={port}, cdp_port={cdp_port})",
                details={"binary": binary, **health},
            )
        return _make_check(
            "gemlatch",
            "warn",
            f"GemLatch gateway not reachable (port={port}): {health.get('error') or 'offline'}",
            details={"binary": binary, **health},
            fix_hint="Start the GemLatch gateway or switch to --via agent / --via api.",
        )
    except Exception as exc:
        return _make_check(
            "gemlatch",
            "warn",
            f"GemLatch check failed: {exc}",
            details={"binary": binary, "error": str(exc)},
            fix_hint="Start the GemLatch gateway or switch to --via agent / --via api.",
        )


def run_doctor(
    *,
    repo_root: Optional[Path] = None,
    check_api: bool = True,
    check_gemlatch: bool = True,
) -> dict[str, Any]:
    """Run all environment checks and return a structured diagnostic report."""
    checks: list[dict[str, Any]] = []
    checks.append(_check_python())
    repo_check, resolved_root = _check_repo_root(repo_root=repo_root)
    checks.append(repo_check)
    checks.append(_check_packages())
    checks.append(_check_torch_cuda())
    cfg_check, cli_cfg = _check_configs(resolved_root)
    checks.append(cfg_check)
    checks.append(_check_models(resolved_root))
    if check_api:
        checks.append(_check_api(resolved_root))
    if check_gemlatch:
        checks.append(_check_gemlatch(cli_cfg))

    ok_count = sum(1 for c in checks if c["status"] == "ok")
    warn_count = sum(1 for c in checks if c["status"] == "warn")
    error_count = sum(1 for c in checks if c["status"] == "error")

    return {
        "ok": error_count == 0,
        "summary": {
            "ok": ok_count,
            "warn": warn_count,
            "error": error_count,
            "total": len(checks),
        },
        "checks": checks,
    }


def format_doctor_report(report: dict[str, Any]) -> str:
    """Render a human-readable summary table for terminal output."""
    icons = {"ok": "[OK]  ", "warn": "[WARN]", "error": "[ERR] "}
    lines: list[str] = ["manga-translator-ui-cli doctor", "-" * 48]
    for item in report.get("checks") or []:
        tag = icons.get(item.get("status", ""), "[INFO]")
        lines.append(f"{tag} {item.get('name', ''):12s} {item.get('summary', '')}")
        hint = str(item.get("fix_hint") or "").strip()
        if hint and item.get("status") != "ok":
            lines.append(f"       -> Hint: {hint}")
    s = report.get("summary") or {}
    lines.append("-" * 48)
    lines.append(
        f"Result: {'HEALTHY' if report.get('ok') else 'NEEDS ATTENTION'} "
        f"(ok={s.get('ok', 0)}, warn={s.get('warn', 0)}, error={s.get('error', 0)})"
    )
    return "\n".join(lines)
