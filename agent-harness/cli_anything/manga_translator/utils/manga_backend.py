"""Backend discovery and isolated subprocess runner for MangaTranslator."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

_VALID_STAGES = frozenset({"extract", "inpaint", "render", "translate_builtin"})

_WORKER_JSON_PREFIX = "__MT_WORKER_JSON__:"

_PERSISTENT_WORKER_SCRIPT = r'''# -*- coding: utf-8 -*-
"""Persistent single-process GPU worker for MangaTranslator extract/inpaint/render."""

import asyncio
import json
import logging
import os
import sys
import traceback
from pathlib import Path

_REAL_STDOUT = sys.stdout
_JSON_PREFIX = "__MT_WORKER_JSON__:"


def _deep_merge(base: dict, override: dict) -> dict:
    result = dict(base or {})
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _configure_stderr_logging() -> None:
    sys.stdout = sys.stderr
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)
    logging.getLogger("manga_translator").setLevel(logging.INFO)


def _clear_workflow_flags(cli_cfg: dict) -> None:
    for flag in (
        "load_text",
        "translate_json_only",
        "template",
        "generate_and_export",
        "colorize_only",
        "upscale_only",
        "inpaint_only",
        "replace_translation",
        "export_from_local_json",
    ):
        cli_cfg[flag] = False


def _load_config_dict(repo_root: Path, overrides: dict) -> dict:
    config_path = repo_root / "config" / "config.json"
    if not config_path.is_file():
        config_path = repo_root / "config" / "config-example.json"
    base_cfg = {}
    if config_path.is_file():
        with open(config_path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            base_cfg = loaded
    return _deep_merge(base_cfg, overrides)


def _build_translator_config(cfg_dict: dict):
    from manga_translator.config import Config

    allowed_keys = {
        "render",
        "upscale",
        "translator",
        "detector",
        "colorizer",
        "inpainter",
        "ocr",
        "cli",
        "force_simple_sort",
        "kernel_size",
        "mask_dilation_offset",
        "use_custom_api_params",
    }
    filtered = {k: v for k, v in cfg_dict.items() if k in allowed_keys}
    return Config.model_validate(filtered)


def _decode_mask_from_json(json_path: Path):
    import base64
    import cv2
    import numpy as np

    with open(json_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not data:
        return None
    entry = next(iter(data.values()))
    if not isinstance(entry, dict):
        return None
    mask_raw_data = entry.get("mask_raw")
    if isinstance(mask_raw_data, str) and mask_raw_data:
        img_bytes = base64.b64decode(mask_raw_data)
        arr = np.frombuffer(img_bytes, dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
    if isinstance(mask_raw_data, list) and mask_raw_data:
        return np.array(mask_raw_data, dtype=np.uint8)
    return None


def _emit_json(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False)
    _REAL_STDOUT.write(f"{_JSON_PREFIX}{line}\n")
    _REAL_STDOUT.flush()


def main() -> None:
    _configure_stderr_logging()
    repo_root = Path(sys.argv[1]).resolve()
    for candidate in (str(repo_root), str(repo_root / "desktop_qt_ui")):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)

    enhancements_mod = None
    prev_chinese_enabled = None
    try:
        from local_plugins import custom_enhancements as enhancements_mod  # type: ignore

        if hasattr(enhancements_mod, "install_import_hook"):
            enhancements_mod.install_import_hook()
        if hasattr(enhancements_mod, "is_save_to_chinese_dir_enabled"):
            prev_chinese_enabled = bool(enhancements_mod.is_save_to_chinese_dir_enabled())
    except Exception:
        enhancements_mod = None

    from manga_translator.manga_translator import MangaTranslator
    from manga_translator.utils import Context, load_image, open_pil_image
    from manga_translator.utils.path_manager import (
        find_inpainted_path,
        find_json_path,
        get_inpainted_path,
    )

    translator = None
    current_sig = None
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception as exc:
                _emit_json({"ok": False, "error": f"Invalid JSON request: {exc}", "items": []})
                continue

            if req.get("cmd") == "shutdown":
                _emit_json({"ok": True, "cmd": "shutdown"})
                break

            stage = req.get("stage", "extract")
            image_paths = list(req.get("image_paths") or [])
            config_overrides = req.get("config_overrides") or {}
            output_dir = req.get("output_dir")
            save_to_chinese_dir = req.get("save_to_chinese_dir")
            overwrite = bool(req.get("overwrite", True))
            output_format = req.get("output_format")

            effective_chinese = save_to_chinese_dir
            if output_dir and save_to_chinese_dir is None:
                effective_chinese = False
            if effective_chinese is None and prev_chinese_enabled is not None:
                effective_chinese = prev_chinese_enabled
            effective_chinese = bool(effective_chinese)

            chinese_changed = False
            if enhancements_mod is not None and hasattr(enhancements_mod, "set_save_to_chinese_dir_enabled"):
                if prev_chinese_enabled is None or effective_chinese != prev_chinese_enabled:
                    try:
                        enhancements_mod.set_save_to_chinese_dir_enabled(effective_chinese)
                        chinese_changed = True
                    except Exception:
                        pass

            cfg_dict = _load_config_dict(repo_root, config_overrides)
            cli_cfg = cfg_dict.setdefault("cli", {})
            _clear_workflow_flags(cli_cfg)
            cli_cfg["overwrite"] = overwrite
            if output_format:
                cli_cfg["format"] = str(output_format).lstrip(".")

            if stage == "extract":
                cli_cfg["template"] = True
                cli_cfg["save_text"] = True
                cli_cfg["no_save_mask"] = False
                cli_cfg["batch_concurrent"] = False
            elif stage == "inpaint":
                cli_cfg["inpaint_only"] = True
                cli_cfg["save_text"] = True
                cli_cfg["batch_concurrent"] = False
            elif stage == "render":
                cli_cfg["load_text"] = True
                cli_cfg["save_text"] = True
                cli_cfg["batch_concurrent"] = False
            elif stage == "translate_builtin":
                cli_cfg["save_text"] = True

            config = _build_translator_config(cfg_dict)
            translator_params = dict(cli_cfg)
            translator_params.update(cfg_dict)
            font_family = (cfg_dict.get("render") or {}).get("font_family")
            if font_family:
                translator_params["font_family"] = font_family

            sig = json.dumps(
                {
                    "detector": (cfg_dict.get("detector") or {}),
                    "ocr": (cfg_dict.get("ocr") or {}),
                    "inpainter": (cfg_dict.get("inpainter") or {}),
                    "upscale": (cfg_dict.get("upscale") or {}),
                    "font_family": font_family,
                },
                sort_keys=True,
                default=str,
            )
            if translator is None or sig != current_sig:
                translator = MangaTranslator(params=translator_params)
                current_sig = sig
            else:
                translator.params = translator_params
            for _flag in (
                "load_text",
                "translate_json_only",
                "template",
                "generate_and_export",
                "colorize_only",
                "upscale_only",
                "inpaint_only",
                "replace_translation",
                "export_from_local_json",
                "save_text",
                "no_save_mask",
                "batch_concurrent",
                "overwrite",
            ):
                if _flag in cli_cfg:
                    setattr(translator, _flag, bool(cli_cfg[_flag]))
            if "format" in cli_cfg:
                translator.format = cli_cfg.get("format")

            default_output_folder = str(Path(output_dir).resolve()) if output_dir else str(repo_root / "result")
            Path(default_output_folder).mkdir(parents=True, exist_ok=True)
            input_folders = {str(Path(p).resolve().parent) for p in image_paths}
            save_info = {
                "output_folder": default_output_folder,
                "input_folders": input_folders,
                "format": cli_cfg.get("format"),
                "overwrite": overwrite,
                "save_to_source_dir": bool(cli_cfg.get("save_to_source_dir", False)),
                "save_to_chinese_dir": effective_chinese,
            }

            items_by_path = {}
            succeeded = 0
            skipped = 0
            failed = 0
            fast_paths = []
            batch_paths = []

            if stage == "inpaint":
                for img_path in image_paths:
                    j_path = find_json_path(img_path)
                    if j_path and Path(j_path).is_file():
                        try:
                            decoded = _decode_mask_from_json(Path(j_path))
                        except Exception:
                            decoded = None
                        if decoded is not None:
                            fast_paths.append(img_path)
                            continue
                    batch_paths.append(img_path)
            else:
                batch_paths = list(image_paths)

            for img_path in fast_paths:
                j_path = find_json_path(img_path)
                target_inpainted = get_inpainted_path(img_path, create_dir=True)
                if not overwrite and os.path.exists(target_inpainted):
                    skipped += 1
                    items_by_path[img_path] = {
                        "image_path": img_path,
                        "json_path": j_path,
                        "inpainted_path": target_inpainted,
                        "output_path": None,
                        "ok": True,
                        "skipped": True,
                        "error": None,
                    }
                    continue
                try:
                    loaded_regions, loaded_mask, _mr, _sfs, _str, _fails = (
                        translator._load_text_and_regions_from_file(img_path, config)
                    )
                    if loaded_mask is None:
                        batch_paths.append(img_path)
                        continue
                    pil_img = open_pil_image(img_path, eager=True)
                    try:
                        img_rgb, _ = load_image(pil_img)
                    finally:
                        pil_img.close()
                    ctx = Context()
                    ctx.image_name = img_path
                    ctx.img_rgb = img_rgb
                    ctx.mask = loaded_mask
                    ctx.mask_raw = loaded_mask
                    ctx.text_regions = loaded_regions or []
                    ctx.bubble_mask = None
                    inpainted_img = loop.run_until_complete(translator._run_inpainting(config, ctx))
                    saved_path = translator._save_inpainted_image(img_path, inpainted_img)
                    if saved_path:
                        succeeded += 1
                        items_by_path[img_path] = {
                            "image_path": img_path,
                            "json_path": j_path,
                            "inpainted_path": saved_path,
                            "output_path": None,
                            "ok": True,
                            "error": None,
                        }
                    else:
                        failed += 1
                        items_by_path[img_path] = {
                            "image_path": img_path,
                            "json_path": j_path,
                            "inpainted_path": None,
                            "output_path": None,
                            "ok": False,
                            "error": "Failed to save inpainted image",
                        }
                except Exception as exc:
                    failed += 1
                    items_by_path[img_path] = {
                        "image_path": img_path,
                        "json_path": j_path,
                        "inpainted_path": None,
                        "output_path": None,
                        "ok": False,
                        "error": str(exc),
                    }

            if batch_paths:
                try:
                    images_with_configs = [(p, config) for p in batch_paths]
                    contexts = loop.run_until_complete(
                        translator.translate_batch(images_with_configs, save_info=save_info)
                    )
                    for idx, img_path in enumerate(batch_paths):
                        ctx = contexts[idx] if idx < len(contexts) else None
                        j_path = find_json_path(img_path)
                        inp_path = find_inpainted_path(img_path)
                        out_path = None
                        ctx_ok = False
                        ctx_skipped = False
                        err_msg = None
                        if ctx is not None:
                            out_path = getattr(ctx, "output_path", None)
                            ctx_skipped = bool(getattr(ctx, "skipped", False))
                            err_val = getattr(ctx, "translation_error", None) or getattr(ctx, "error", None)
                            err_msg = str(err_val) if err_val else None
                            ctx_ok = bool(getattr(ctx, "success", False)) or ctx_skipped or (
                                stage == "extract" and bool(j_path)
                            ) or (
                                stage == "inpaint" and bool(inp_path)
                            ) or (
                                stage in {"render", "translate_builtin"} and bool(out_path)
                            )
                            if err_msg and not ctx_skipped:
                                ctx_ok = False
                        else:
                            err_msg = "translate_batch returned no context"
                        if ctx_skipped:
                            skipped += 1
                        elif ctx_ok:
                            succeeded += 1
                        else:
                            failed += 1
                        items_by_path[img_path] = {
                            "image_path": img_path,
                            "json_path": j_path,
                            "inpainted_path": inp_path,
                            "output_path": out_path,
                            "ok": bool(ctx_ok),
                            "skipped": ctx_skipped,
                            "error": err_msg,
                        }
                except Exception as exc:
                    traceback.print_exc(file=sys.stderr)
                    for img_path in batch_paths:
                        failed += 1
                        items_by_path[img_path] = {
                            "image_path": img_path,
                            "json_path": find_json_path(img_path),
                            "inpainted_path": find_inpainted_path(img_path),
                            "output_path": None,
                            "ok": False,
                            "error": str(exc),
                        }

            if chinese_changed and enhancements_mod is not None and prev_chinese_enabled is not None:
                try:
                    enhancements_mod.set_save_to_chinese_dir_enabled(prev_chinese_enabled)
                except Exception:
                    pass

            ordered_items = [items_by_path[p] for p in image_paths if p in items_by_path]
            _emit_json(
                {
                    "ok": failed == 0,
                    "stage": stage,
                    "processed": len(ordered_items),
                    "succeeded": succeeded,
                    "skipped": skipped,
                    "failed": failed,
                    "items": ordered_items,
                }
            )
    finally:
        try:
            loop.close()
        except Exception:
            pass
        if enhancements_mod is not None and prev_chinese_enabled is not None:
            try:
                enhancements_mod.set_save_to_chinese_dir_enabled(prev_chinese_enabled)
            except Exception:
                pass


if __name__ == "__main__":
    main()
'''


class PersistentBackendWorker:
    """Long-lived single-process GPU worker reusing one MangaTranslator instance."""

    def __init__(
        self,
        *,
        repo_root: Optional[Path] = None,
        backend_python: Optional[str] = None,
    ) -> None:
        self.repo_root = repo_root or find_repo_root()
        self.backend_python = backend_python or find_backend_python(self.repo_root)
        self._lock = threading.Lock()
        self._tmp_dir = Path(tempfile.mkdtemp(prefix="mt_gpu_worker_"))
        self._script_path = self._tmp_dir / "worker.py"
        self._script_path.write_text(_PERSISTENT_WORKER_SCRIPT, encoding="utf-8")
        self._log_file = self.repo_root / "result" / f"cli_worker_{time.strftime('%Y%m%d_%H%M%S')}.log"
        self._log_file.parent.mkdir(parents=True, exist_ok=True)
        self._stderr_handle = open(self._log_file, "a", encoding="utf-8", buffering=1)
        self._proc: Optional[subprocess.Popen[str]] = None
        try:
            self._spawn_proc()
        except Exception:
            try:
                self._stderr_handle.close()
            except Exception:
                pass
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            raise

    def _spawn_proc(self) -> None:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        python_path_entries = [str(self.repo_root), str(self.repo_root / "desktop_qt_ui")]
        if env.get("PYTHONPATH"):
            python_path_entries.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(python_path_entries)

        self._proc = subprocess.Popen(
            [self.backend_python, str(self._script_path), str(self.repo_root)],
            cwd=str(self.repo_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_handle,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )

    def __enter__(self) -> "PersistentBackendWorker":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def run_stage(
        self,
        stage: str,
        image_paths: list[str],
        *,
        config_overrides: Optional[dict[str, Any]] = None,
        output_dir: Optional[str] = None,
        save_to_chinese_dir: Optional[bool] = None,
        overwrite: bool = True,
        output_format: Optional[str] = None,
        timeout_sec: int = 3600,
    ) -> dict[str, Any]:
        if stage not in _VALID_STAGES:
            raise ValueError(f"Unsupported backend stage '{stage}'.")
        resolved_images = [str(Path(p).expanduser().resolve()) for p in image_paths]
        if not resolved_images:
            return {
                "ok": True,
                "stage": stage,
                "processed": 0,
                "succeeded": 0,
                "skipped": 0,
                "failed": 0,
                "log_file": str(self._log_file),
                "items": [],
            }
        req = {
            "stage": stage,
            "image_paths": resolved_images,
            "config_overrides": config_overrides or {},
            "output_dir": str(Path(output_dir).expanduser().resolve()) if output_dir else None,
            "save_to_chinese_dir": save_to_chinese_dir,
            "overwrite": bool(overwrite),
            "output_format": output_format,
        }
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._spawn_proc()
            if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
                raise RuntimeError("PersistentBackendWorker pipes are closed.")
            self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()

            result_queue: queue.Queue[Optional[str]] = queue.Queue(maxsize=1)
            active_proc = self._proc

            def _reader() -> None:
                try:
                    while True:
                        raw = active_proc.stdout.readline()
                        if not raw:
                            result_queue.put(None)
                            return
                        stripped = raw.strip()
                        if stripped.startswith(_WORKER_JSON_PREFIX):
                            result_queue.put(stripped[len(_WORKER_JSON_PREFIX) :])
                            return
                except Exception:
                    result_queue.put(None)

            reader_thread = threading.Thread(target=_reader, daemon=True)
            reader_thread.start()
            try:
                raw_json = result_queue.get(timeout=timeout_sec)
            except queue.Empty:
                # Terminate poisoned worker and close pipes so subsequent calls respawn cleanly.
                proc = self._proc
                self._proc = None
                if proc is not None:
                    try:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    except Exception:
                        pass
                    for pipe in (getattr(proc, "stdin", None), getattr(proc, "stdout", None)):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except Exception:
                                pass
                return {
                    "ok": False,
                    "stage": stage,
                    "processed": 0,
                    "succeeded": 0,
                    "skipped": 0,
                    "failed": len(resolved_images),
                    "log_file": str(self._log_file),
                    "error": f"Worker stage '{stage}' timed out after {timeout_sec}s",
                    "items": [],
                }
            if raw_json is None:
                return {
                    "ok": False,
                    "stage": stage,
                    "processed": 0,
                    "succeeded": 0,
                    "skipped": 0,
                    "failed": len(resolved_images),
                    "log_file": str(self._log_file),
                    "error": f"Worker exited unexpectedly during stage '{stage}'. See {self._log_file}",
                    "items": [],
                }
            data = json.loads(raw_json)
            if isinstance(data, dict):
                data.setdefault("log_file", str(self._log_file))
                return data
            return {
                "ok": False,
                "stage": stage,
                "processed": 0,
                "succeeded": 0,
                "skipped": 0,
                "failed": len(resolved_images),
                "log_file": str(self._log_file),
                "error": "Invalid worker response payload",
                "items": [],
            }

    def close(self) -> None:
        with self._lock:
            if getattr(self, "_proc", None) is not None and self._proc.poll() is None:
                try:
                    if self._proc.stdin is not None:
                        self._proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                        self._proc.stdin.flush()
                        self._proc.stdin.close()
                except Exception:
                    pass
                try:
                    self._proc.wait(timeout=10)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            if getattr(self, "_stderr_handle", None) is not None:
                try:
                    self._stderr_handle.close()
                except Exception:
                    pass
            if getattr(self, "_tmp_dir", None) is not None:
                shutil.rmtree(self._tmp_dir, ignore_errors=True)

_RUNNER_SCRIPT = r'''# -*- coding: utf-8 -*-
"""Isolated backend stage runner invoked by manga-translator-ui-cli."""

import asyncio
import base64
import copy
import json
import logging
import os
import sys
import traceback
from pathlib import Path


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _configure_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_handle = open(log_file, "a", encoding="utf-8", buffering=1)
    sys.stdout = log_handle
    sys.stderr = log_handle
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    handler = logging.StreamHandler(log_handle)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)
    logging.getLogger("manga_translator").setLevel(logging.INFO)


def _clear_workflow_flags(cli_cfg: dict) -> None:
    for flag in (
        "load_text",
        "translate_json_only",
        "template",
        "generate_and_export",
        "colorize_only",
        "upscale_only",
        "inpaint_only",
        "replace_translation",
        "export_from_local_json",
    ):
        cli_cfg[flag] = False


def _load_config_dict(repo_root: Path, overrides: dict) -> dict:
    config_path = repo_root / "config" / "config.json"
    if not config_path.is_file():
        config_path = repo_root / "config" / "config-example.json"
    base_cfg = {}
    if config_path.is_file():
        with open(config_path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            base_cfg = loaded
    return _deep_merge(base_cfg, overrides)


def _build_translator_config(cfg_dict: dict):
    from manga_translator.config import Config

    allowed_keys = {
        "render",
        "upscale",
        "translator",
        "detector",
        "colorizer",
        "inpainter",
        "ocr",
        "cli",
        "force_simple_sort",
        "kernel_size",
        "mask_dilation_offset",
        "use_custom_api_params",
    }
    filtered = {k: v for k, v in cfg_dict.items() if k in allowed_keys}
    return Config.model_validate(filtered)


def _decode_mask_from_json(json_path: Path):
    import cv2
    import numpy as np

    with open(json_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not data:
        return None
    entry = next(iter(data.values()))
    if not isinstance(entry, dict):
        return None
    mask_raw_data = entry.get("mask_raw")
    if isinstance(mask_raw_data, str) and mask_raw_data:
        img_bytes = base64.b64decode(mask_raw_data)
        arr = np.frombuffer(img_bytes, dtype=np.uint8)
        mask = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
        return mask
    if isinstance(mask_raw_data, list) and mask_raw_data:
        return np.array(mask_raw_data, dtype=np.uint8)
    return None


def _has_original_txt(image_path: str) -> list[str]:
    import glob as _glob
    p = Path(image_path)
    originals_dir = p.parent / "manga_translator_work" / "originals"
    if not originals_dir.is_dir():
        return []
    return [str(hit) for hit in sorted(originals_dir.glob(f"{_glob.escape(p.stem)}_original.*")) if hit.is_file()]


async def _run_stage(payload: dict) -> dict:
    repo_root = Path(payload["repo_root"])
    stage = payload["stage"]
    image_paths = payload["image_paths"]
    config_overrides = payload.get("config_overrides") or {}
    output_dir = payload.get("output_dir")
    save_to_chinese_dir = payload.get("save_to_chinese_dir")
    overwrite = bool(payload.get("overwrite", True))
    output_format = payload.get("output_format")
    log_file = Path(payload["log_file"])

    _configure_logging(log_file)
    logger = logging.getLogger("cli_anything.backend")
    logger.info("Starting backend stage=%s images=%d", stage, len(image_paths))

    for candidate in (str(repo_root), str(repo_root / "desktop_qt_ui")):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)

    enhancements_mod = None
    prev_chinese_enabled = None
    chinese_state_changed = False
    try:
        from local_plugins import custom_enhancements as enhancements_mod  # type: ignore

        if hasattr(enhancements_mod, "install_import_hook"):
            enhancements_mod.install_import_hook()
        if hasattr(enhancements_mod, "is_save_to_chinese_dir_enabled"):
            prev_chinese_enabled = bool(enhancements_mod.is_save_to_chinese_dir_enabled())
    except Exception as exc:
        logger.debug("custom_enhancements unavailable: %s", exc)
        enhancements_mod = None

    effective_chinese = save_to_chinese_dir
    if output_dir and save_to_chinese_dir is None:
        effective_chinese = False
    if effective_chinese is None and prev_chinese_enabled is not None:
        effective_chinese = prev_chinese_enabled
    effective_chinese = bool(effective_chinese)

    try:
        if enhancements_mod is not None and hasattr(enhancements_mod, "set_save_to_chinese_dir_enabled"):
            if prev_chinese_enabled is not None and effective_chinese != prev_chinese_enabled:
                enhancements_mod.set_save_to_chinese_dir_enabled(effective_chinese)
                chinese_state_changed = True

        cfg_dict = _load_config_dict(repo_root, config_overrides)
        cli_cfg = cfg_dict.setdefault("cli", {})
        _clear_workflow_flags(cli_cfg)
        cli_cfg["overwrite"] = overwrite
        if output_format:
            cli_cfg["format"] = str(output_format).lstrip(".")

        if stage == "extract":
            cli_cfg["template"] = True
            cli_cfg["save_text"] = True
            cli_cfg["no_save_mask"] = False
            cli_cfg["batch_concurrent"] = False
        elif stage == "inpaint":
            cli_cfg["inpaint_only"] = True
            cli_cfg["save_text"] = True
            cli_cfg["batch_concurrent"] = False
        elif stage == "render":
            cli_cfg["load_text"] = True
            cli_cfg["save_text"] = True
            cli_cfg["batch_concurrent"] = False
        elif stage == "translate_builtin":
            cli_cfg["save_text"] = True

        config = _build_translator_config(cfg_dict)
        translator_params = dict(cli_cfg)
        translator_params.update(cfg_dict)
        if stage == "extract":
            translator_params["template"] = True
            translator_params["save_text"] = True
            translator_params["no_save_mask"] = False
        elif stage == "inpaint":
            translator_params["inpaint_only"] = True
            translator_params["save_text"] = True
        elif stage == "render":
            translator_params["load_text"] = True
            translator_params["save_text"] = True
        elif stage == "translate_builtin":
            translator_params["save_text"] = True

        font_family = (cfg_dict.get("render") or {}).get("font_family")
        if font_family:
            translator_params["font_family"] = font_family

        from manga_translator.manga_translator import MangaTranslator
        from manga_translator.utils import Context, load_image, open_pil_image
        from manga_translator.utils.path_manager import (
            find_inpainted_path,
            find_json_path,
            get_inpainted_path,
        )

        translator = MangaTranslator(params=translator_params)
        default_output_folder = str(Path(output_dir).resolve()) if output_dir else str(repo_root / "result")
        Path(default_output_folder).mkdir(parents=True, exist_ok=True)
        input_folders = {str(Path(p).resolve().parent) for p in image_paths}
        save_info = {
            "output_folder": default_output_folder,
            "input_folders": input_folders,
            "format": cli_cfg.get("format"),
            "overwrite": overwrite,
            "save_to_source_dir": bool(cli_cfg.get("save_to_source_dir", False)),
            "save_to_chinese_dir": effective_chinese,
        }

        if stage == "render":
            for img_path in image_paths:
                stale = _has_original_txt(img_path)
                if stale:
                    logger.warning(
                        "original.txt still exists before render for %s: %s",
                        img_path,
                        stale,
                    )

        items_by_path: dict[str, dict] = {}
        succeeded = 0
        skipped = 0
        failed = 0

        fast_paths: list[str] = []
        batch_paths: list[str] = []
        if stage == "inpaint":
            for img_path in image_paths:
                j_path = find_json_path(img_path)
                if j_path and Path(j_path).is_file():
                    try:
                        decoded = _decode_mask_from_json(Path(j_path))
                    except Exception:
                        decoded = None
                    if decoded is not None:
                        fast_paths.append(img_path)
                        continue
                batch_paths.append(img_path)
        else:
            batch_paths = list(image_paths)

        for img_path in fast_paths:
            j_path = find_json_path(img_path)
            target_inpainted = get_inpainted_path(img_path, create_dir=True)
            if not overwrite and os.path.exists(target_inpainted):
                skipped += 1
                items_by_path[img_path] = {
                    "image_path": img_path,
                    "json_path": j_path,
                    "inpainted_path": target_inpainted,
                    "output_path": None,
                    "ok": True,
                    "skipped": True,
                    "error": None,
                }
                continue
            try:
                loaded_regions, loaded_mask, _mask_refined, _skip_fs, _skip_tr, _fails = (
                    translator._load_text_and_regions_from_file(img_path, config)
                )
                if loaded_mask is None:
                    batch_paths.append(img_path)
                    continue
                pil_img = open_pil_image(img_path, eager=True)
                try:
                    img_rgb, _ = load_image(pil_img)
                finally:
                    pil_img.close()
                ctx = Context()
                ctx.image_name = img_path
                ctx.img_rgb = img_rgb
                ctx.mask = loaded_mask
                ctx.mask_raw = loaded_mask
                ctx.text_regions = loaded_regions or []
                ctx.bubble_mask = None
                inpainted_img = await translator._run_inpainting(config, ctx)
                saved_path = translator._save_inpainted_image(img_path, inpainted_img)
                if saved_path:
                    succeeded += 1
                    items_by_path[img_path] = {
                        "image_path": img_path,
                        "json_path": j_path,
                        "inpainted_path": saved_path,
                        "output_path": None,
                        "ok": True,
                        "error": None,
                    }
                else:
                    failed += 1
                    items_by_path[img_path] = {
                        "image_path": img_path,
                        "json_path": j_path,
                        "inpainted_path": None,
                        "output_path": None,
                        "ok": False,
                        "error": "Failed to save inpainted image",
                    }
            except Exception as exc:
                logger.exception("Fast inpaint failed for %s", img_path)
                failed += 1
                items_by_path[img_path] = {
                    "image_path": img_path,
                    "json_path": j_path,
                    "inpainted_path": None,
                    "output_path": None,
                    "ok": False,
                    "error": str(exc),
                }

        if batch_paths:
            images_with_configs = [(p, config) for p in batch_paths]
            contexts = await translator.translate_batch(
                images_with_configs,
                save_info=save_info,
            )
            for idx, img_path in enumerate(batch_paths):
                ctx = contexts[idx] if idx < len(contexts) else None
                j_path = find_json_path(img_path)
                inp_path = find_inpainted_path(img_path)
                out_path = None
                ctx_ok = False
                ctx_skipped = False
                err_msg = None
                if ctx is not None:
                    out_path = getattr(ctx, "output_path", None)
                    ctx_skipped = bool(getattr(ctx, "skipped", False))
                    err_val = getattr(ctx, "translation_error", None) or getattr(ctx, "error", None)
                    err_msg = str(err_val) if err_val else None
                    ctx_ok = bool(getattr(ctx, "success", False)) or ctx_skipped or (
                        stage == "extract" and bool(j_path)
                    ) or (
                        stage == "inpaint" and bool(inp_path)
                    ) or (
                        stage in {"render", "translate_builtin"} and bool(out_path)
                    )
                    if err_msg and not ctx_skipped:
                        ctx_ok = False
                else:
                    err_msg = "translate_batch returned no context"

                if ctx_skipped:
                    skipped += 1
                elif ctx_ok:
                    succeeded += 1
                else:
                    failed += 1

                items_by_path[img_path] = {
                    "image_path": img_path,
                    "json_path": j_path,
                    "inpainted_path": inp_path,
                    "output_path": out_path,
                    "ok": bool(ctx_ok),
                    "skipped": ctx_skipped,
                    "error": err_msg,
                }

        ordered_items = [items_by_path[p] for p in image_paths if p in items_by_path]
        return {
            "ok": failed == 0,
            "stage": stage,
            "processed": len(ordered_items),
            "succeeded": succeeded,
            "skipped": skipped,
            "failed": failed,
            "log_file": str(log_file),
            "items": ordered_items,
        }
    finally:
        if chinese_state_changed and enhancements_mod is not None and prev_chinese_enabled is not None:
            try:
                enhancements_mod.set_save_to_chinese_dir_enabled(prev_chinese_enabled)
            except Exception as restore_exc:
                logger.warning("Failed to restore save_to_chinese_dir state: %s", restore_exc)


def main() -> None:
    payload_path = Path(sys.argv[1])
    result_path = Path(sys.argv[2])
    with open(payload_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    try:
        result = asyncio.run(_run_stage(payload))
    except Exception as exc:
        log_file = Path(payload.get("log_file", result_path.with_suffix(".log")))
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as handle:
            handle.write("\n" + traceback.format_exc() + "\n")
        result = {
            "ok": False,
            "stage": payload.get("stage", ""),
            "processed": 0,
            "succeeded": 0,
            "skipped": 0,
            "failed": len(payload.get("image_paths") or []),
            "log_file": str(log_file),
            "error": str(exc),
            "items": [],
        }
    with open(result_path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False)


if __name__ == "__main__":
    main()
'''


def deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge two dictionaries without mutating either input."""
    merged = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_dict(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _is_repo_root(candidate: Path) -> bool:
    """Return True when ``candidate`` looks like the manga-translator-ui root."""
    return (candidate / "manga_translator" / "manga_translator.py").is_file()


def _walk_up_for_repo_root(origin: Path) -> Optional[Path]:
    """Walk upward from ``origin`` searching for the repository root."""
    resolved = origin.resolve()
    if resolved.is_file():
        resolved = resolved.parent
    for parent in (resolved, *resolved.parents):
        if _is_repo_root(parent):
            return parent
    return None


def find_repo_root(start_dir: Optional[str] = None) -> Path:
    """Locate the manga-translator-ui repository root dynamically.

    Resolution order:
    1. ``MANGA_TRANSLATOR_HOME`` environment variable.
    2. Walk upward from ``start_dir`` (if provided) and from this module path.
    3. Walk upward from the current working directory.
    """
    env_home = os.environ.get("MANGA_TRANSLATOR_HOME", "").strip()
    if env_home:
        candidate = Path(env_home).expanduser().resolve()
        if _is_repo_root(candidate):
            return candidate
        raise RuntimeError(
            f"MANGA_TRANSLATOR_HOME={candidate} does not contain manga_translator/manga_translator.py"
        )

    search_origins: list[Path] = []
    if start_dir:
        search_origins.append(Path(start_dir).expanduser())
    search_origins.append(Path(__file__).resolve().parent)
    search_origins.append(Path.cwd())

    for origin in search_origins:
        found = _walk_up_for_repo_root(origin)
        if found is not None:
            return found

    raise RuntimeError(
        "Unable to locate manga-translator-ui repository root. "
        "Set MANGA_TRANSLATOR_HOME or run from inside the repository."
    )


def _conda_env_python(env_dir: Path) -> Optional[Path]:
    """Return the Python executable inside a Conda environment directory if present."""
    for rel in (Path("python.exe"), Path("bin") / "python"):
        exe = env_dir / rel
        if exe.is_file():
            return exe
    return None


def _current_env_has_backend(repo_root: Optional[Path]) -> bool:
    """Return True if the active Python interpreter appears able to run MangaTranslator."""
    if importlib.util.find_spec("manga_translator") is not None:
        return True
    if repo_root is not None and _is_repo_root(repo_root):
        has_deps = all(
            importlib.util.find_spec(pkg) is not None for pkg in ("torch", "cv2", "pydantic")
        )
        return has_deps
    return False


def _probe_conda_manga_env() -> Optional[str]:
    """Probe Conda metadata and common home directories for an environment named ``manga-env``."""
    env_name = "manga-env"
    conda_prefix = os.environ.get("CONDA_PREFIX", "").strip()
    if conda_prefix:
        prefix_path = Path(conda_prefix)
        if prefix_path.name == env_name:
            py = _conda_env_python(prefix_path)
            if py is not None:
                return str(py)
        sibling = prefix_path.parent / env_name
        if sibling.is_dir():
            py = _conda_env_python(sibling)
            if py is not None:
                return str(py)
        nested = prefix_path / "envs" / env_name
        if nested.is_dir():
            py = _conda_env_python(nested)
            if py is not None:
                return str(py)

    conda_candidates: list[str] = []
    conda_exe = os.environ.get("CONDA_EXE", "").strip()
    if conda_exe:
        conda_candidates.append(conda_exe)
    which_conda = shutil.which("conda")
    if which_conda and which_conda not in conda_candidates:
        conda_candidates.append(which_conda)

    for exe_str in conda_candidates:
        exe_path = Path(exe_str).resolve()
        for ancestor in exe_path.parents[:3]:
            env_dir = ancestor / "envs" / env_name
            py = _conda_env_python(env_dir)
            if py is not None:
                return str(py)
        try:
            proc = subprocess.run(
                [exe_str, "info", "--base"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                base_dir = Path(proc.stdout.strip())
                py = _conda_env_python(base_dir / "envs" / env_name)
                if py is not None:
                    return str(py)
        except (OSError, subprocess.SubprocessError):
            continue

    home = Path.home()
    for folder in ("miniconda3", "anaconda3", "mambaforge", "miniforge3"):
        py = _conda_env_python(home / folder / "envs" / env_name)
        if py is not None:
            return str(py)

    return None


def find_backend_python(repo_root: Optional[Path] = None) -> str:
    """Locate the Python executable capable of running the MangaTranslator engine.

    Resolution order:
    1. ``MANGA_TRANSLATOR_PYTHON`` environment variable.
    2. ``repo_root/packaging/python/python.exe`` (or POSIX ``bin/python``).
    3. ``repo_root/.venv/Scripts/python.exe`` (or POSIX ``.venv/bin/python``).
    4. Current ``sys.executable`` if backend dependencies/package are importable.
    5. Conda environment ``manga-env`` discovered via ``CONDA_PREFIX`` / ``CONDA_EXE`` / ``conda``.
    """
    env_python = os.environ.get("MANGA_TRANSLATOR_PYTHON", "").strip()
    if env_python:
        candidate = Path(env_python).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        resolved = shutil.which(env_python)
        if resolved:
            return resolved
        raise RuntimeError(f"MANGA_TRANSLATOR_PYTHON={env_python} does not exist.")

    root = repo_root
    if root is None:
        try:
            root = find_repo_root()
        except RuntimeError:
            root = None

    if root is not None:
        rel_candidates = (
            Path("packaging") / "python" / "python.exe",
            Path("packaging") / "python" / "bin" / "python",
            Path(".venv") / "Scripts" / "python.exe",
            Path(".venv") / "bin" / "python",
        )
        for rel in rel_candidates:
            candidate = root / rel
            if candidate.is_file():
                return str(candidate)

    if _current_env_has_backend(root):
        return sys.executable

    conda_py = _probe_conda_manga_env()
    if conda_py:
        return conda_py

    raise RuntimeError(
        "Unable to locate a backend Python environment with MangaTranslator dependencies. "
        "Set MANGA_TRANSLATOR_PYTHON to the path of your manga-env Python executable."
    )


def find_gemlatch_binary(explicit: Optional[str] = None) -> str:
    """Locate the ``gemlatch`` CLI executable without hardcoded machine paths.

    Resolution order:
    1. ``explicit`` argument if supplied.
    2. ``GEMLATCH_BIN`` environment variable.
    3. ``PATH`` lookup via ``shutil.which("gemlatch")``.
    4. Common user-local binary directories (``~/.cargo/bin``, ``~/.local/bin``, ``~/bin``).
    """
    names = ("gemlatch.exe", "gemlatch") if os.name == "nt" else ("gemlatch",)

    if explicit:
        explicit_path = Path(explicit).expanduser()
        if explicit_path.is_file():
            return str(explicit_path.resolve())
        found = shutil.which(explicit)
        if found:
            return found
        raise RuntimeError(f"GemLatch binary not found at explicit path: {explicit}")

    env_bin = os.environ.get("GEMLATCH_BIN", "").strip()
    if env_bin:
        env_path = Path(env_bin).expanduser()
        if env_path.is_file():
            return str(env_path.resolve())
        found = shutil.which(env_bin)
        if found:
            return found
        raise RuntimeError(f"GEMLATCH_BIN={env_bin} does not point to an executable file.")

    for name in ("gemlatch", *names):
        found = shutil.which(name)
        if found:
            return found

    search_dirs = (
        Path.home() / ".cargo" / "bin",
        Path.home() / ".local" / "bin",
        Path.home() / "bin",
        Path.cwd(),
    )
    for directory in search_dirs:
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return str(candidate.resolve())

    raise RuntimeError(
        "Unable to locate the 'gemlatch' executable. "
        "Add it to PATH, pass --gemlatch-bin, or set GEMLATCH_BIN."
    )


def run_backend_stage(
    stage: str,
    image_paths: list[str],
    *,
    config_overrides: Optional[dict[str, Any]] = None,
    output_dir: Optional[str] = None,
    save_to_chinese_dir: Optional[bool] = None,
    overwrite: bool = True,
    output_format: Optional[str] = None,
    timeout_sec: int = 3600,
) -> dict[str, Any]:
    """Run one MangaTranslator stage in an isolated subprocess to guarantee VRAM release.

    Args:
        stage: One of ``"extract"``, ``"inpaint"``, ``"render"``, ``"translate_builtin"``.
        image_paths: Ordered list of input image paths.
        config_overrides: Nested dictionary recursively merged into ``config/config.json``.
        output_dir: Explicit destination directory for rendered images.
        save_to_chinese_dir: Override for the ``local_plugins`` Chinese subfolder switch.
        overwrite: Overwrite existing output artifacts when True.
        output_format: Optional output format extension override (e.g. ``"png"``, ``"webp"``).
        timeout_sec: Maximum wall-clock runtime in seconds.

    Returns:
        Structured execution report containing per-image artifact paths and log location.
    """
    if stage not in _VALID_STAGES:
        raise ValueError(f"Unsupported backend stage '{stage}'. Expected one of {sorted(_VALID_STAGES)}.")

    resolved_images = [str(Path(p).expanduser().resolve()) for p in image_paths]
    if not resolved_images:
        return {
            "ok": True,
            "stage": stage,
            "processed": 0,
            "succeeded": 0,
            "skipped": 0,
            "failed": 0,
            "log_file": "",
            "items": [],
        }

    repo_root = find_repo_root()
    backend_python = find_backend_python(repo_root)
    ts = time.strftime("%Y%m%d_%H%M%S")
    log_dir = repo_root / "result"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"cli_backend_{stage}_{ts}.log"

    with tempfile.TemporaryDirectory(prefix="mt_cli_stage_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        runner_path = tmp_dir / "runner.py"
        payload_path = tmp_dir / "payload.json"
        result_path = tmp_dir / "result.json"

        runner_path.write_text(_RUNNER_SCRIPT, encoding="utf-8")
        payload = {
            "repo_root": str(repo_root),
            "stage": stage,
            "image_paths": resolved_images,
            "config_overrides": config_overrides or {},
            "output_dir": str(Path(output_dir).expanduser().resolve()) if output_dir else None,
            "save_to_chinese_dir": save_to_chinese_dir,
            "overwrite": bool(overwrite),
            "output_format": output_format,
            "log_file": str(log_file),
        }
        payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        python_path_entries = [str(repo_root), str(repo_root / "desktop_qt_ui")]
        if env.get("PYTHONPATH"):
            python_path_entries.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(python_path_entries)

        try:
            proc = subprocess.run(
                [backend_python, str(runner_path), str(payload_path), str(result_path)],
                cwd=str(repo_root),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "stage": stage,
                "processed": 0,
                "succeeded": 0,
                "skipped": 0,
                "failed": len(resolved_images),
                "log_file": str(log_file),
                "error": f"Backend stage '{stage}' timed out after {timeout_sec}s: {exc}",
                "items": [],
            }

        if result_path.is_file():
            with open(result_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                data.setdefault("log_file", str(log_file))
                data.setdefault("exit_code", proc.returncode)
                return data

        return {
            "ok": False,
            "stage": stage,
            "processed": 0,
            "succeeded": 0,
            "skipped": 0,
            "failed": len(resolved_images),
            "log_file": str(log_file),
            "exit_code": proc.returncode,
            "error": (
                f"Backend subprocess exited with code {proc.returncode} without producing a result file. "
                f"Inspect log: {log_file}"
            ),
            "items": [],
        }
