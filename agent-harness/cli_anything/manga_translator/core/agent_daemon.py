"""Local HTTP GPU daemon for true 3-way concurrent Agent self-translation."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.core.export import EXPORT_PRESETS
from cli_anything.manga_translator.core.gemlatch_translator import (
    append_gemlatch_log,
    create_gemlatch_log_path,
)
from cli_anything.manga_translator.utils.manga_backend import (
    PersistentBackendWorker,
    deep_merge_dict,
    find_repo_root,
)

AGENT_DAEMON_FILENAME = "agent_daemon.json"


def get_agent_daemon_path(work_dir: Path) -> Path:
    return Path(work_dir) / AGENT_DAEMON_FILENAME


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _remove_file_quiet(path: Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def in_done(pidx: int, extracted_set: set[int], failed_extract: dict[str, str]) -> bool:
    return pidx in extracted_set or str(pidx) in failed_extract


class _DaemonState:
    def __init__(self, init_data: dict[str, Any], *, worker_cls: Any = PersistentBackendWorker) -> None:
        self.init_data = dict(init_data)
        self.worker_cls = worker_cls
        self.work_dir = Path(init_data["work_dir"]).resolve()
        self.state_path = Path(init_data.get("state_path") or get_agent_daemon_path(self.work_dir)).resolve()
        self.pages: list[dict[str, Any]] = list(init_data.get("pages") or [])
        self.config_overrides: dict[str, Any] = dict(init_data.get("config_overrides") or {})
        self.overwrite: bool = bool(init_data.get("overwrite", True))
        self.timeout_sec: int = int(init_data.get("timeout_sec") or 3600)
        self.idle_timeout: float = float(
            init_data.get("idle_timeout") if init_data.get("idle_timeout") is not None else 600
        )
        self.repo_root: Optional[Path] = Path(init_data["repo_root"]) if init_data.get("repo_root") else None

        log_path = create_gemlatch_log_path("cli_agent_daemon", repo_root=self.repo_root)
        self.log_file: str = str(log_path) if log_path else ""
        self.worker_log_file: str = ""

        self.cond = threading.Condition()
        self.stop_event = threading.Event()
        self.draining = False
        self.shutdown_requested = False

        self.urgent_extract: list[int] = []
        self.prefetch_extract: list[int] = []
        self.render_queue: list[dict[str, Any]] = []

        self.extracted_set: set[int] = set()
        self.failed_extract: dict[str, str] = {}
        self.rendered_paths: list[str] = []
        self.failed_render: dict[str, str] = {}

        self.current_task: Optional[dict[str, Any]] = None
        self.render_in_flight: int = 0
        self.last_activity: float = time.monotonic()

        for idx in init_data.get("prefetch_pages") or []:
            pidx = int(idx)
            if 0 <= pidx < len(self.pages) and pidx not in self.prefetch_extract:
                self.prefetch_extract.append(pidx)

        self.server: Optional[ThreadingHTTPServer] = None
        self.worker: Optional[Any] = None
        self.consumer_thread: Optional[threading.Thread] = None
        self.watchdog_thread: Optional[threading.Thread] = None

    def _log(self, event: dict[str, Any]) -> None:
        if not self.log_file:
            return
        append_gemlatch_log(Path(self.log_file), event)

    def _page_json_path(self, pidx: int) -> Path:
        page = self.pages[pidx]
        if page.get("json_path"):
            return Path(str(page["json_path"]))
        img_path = Path(str(page["image_path"])).expanduser().resolve()
        return img_path.parent / "manga_translator_work" / "json" / f"{img_path.stem}_translations.json"

    def _touch(self) -> None:
        self.last_activity = time.monotonic()

    def status_dict(self) -> dict[str, Any]:
        with self.cond:
            pending_extract = len(
                [
                    p
                    for p in set(self.urgent_extract) | set(self.prefetch_extract)
                    if p not in self.extracted_set and str(p) not in self.failed_extract
                ]
            )
            pending_render = sum(len(job.get("pages") or []) for job in self.render_queue) + self.render_in_flight
            return {
                "ok": True,
                "pid": os.getpid(),
                "extracted_pages": sorted(self.extracted_set),
                "rendered_paths": list(self.rendered_paths),
                "pending_extract": pending_extract,
                "pending_render": pending_render,
                "failed_extract": dict(self.failed_extract),
                "failed_render": dict(self.failed_render),
                "current_task": dict(self.current_task) if self.current_task else None,
                "idle_seconds": round(max(0.0, time.monotonic() - self.last_activity), 3),
                "log_file": self.log_file,
                "worker_log_file": self.worker_log_file,
            }

    def wait_extract(self, pages: list[int], timeout_sec: float = 300.0) -> dict[str, Any]:
        req_pages = [int(p) for p in pages]
        deadline = time.monotonic() + max(0.1, float(timeout_sec))
        with self.cond:
            self._touch()
            for p in req_pages:
                if p in self.prefetch_extract:
                    self.prefetch_extract.remove(p)
                if p not in self.extracted_set and str(p) not in self.failed_extract and p not in self.urgent_extract:
                    self.urgent_extract.append(p)
            self.cond.notify_all()

            while not self.shutdown_requested:
                done = [p for p in req_pages if p in self.extracted_set or str(p) in self.failed_extract]
                if len(done) == len(req_pages):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(timeout=min(0.25, remaining))

            extracted = [p for p in req_pages if p in self.extracted_set]
            failed = {str(p): self.failed_extract[str(p)] for p in req_pages if str(p) in self.failed_extract}
            ok = len(extracted) == len(req_pages) and not failed
            return {"ok": ok, "extracted": extracted, "failed": failed}

    def enqueue_render(self, job: dict[str, Any]) -> dict[str, Any]:
        pages = [int(p) for p in (job.get("pages") or [])]
        entry = {
            "pages": pages,
            "inpaint": bool(job.get("inpaint", True)),
            "no_render": bool(job.get("no_render", False)),
            "preset": str(job.get("preset") or "chinese_png"),
            "output_dir": job.get("output_dir"),
            "overwrite": bool(job.get("overwrite", self.overwrite)),
        }
        with self.cond:
            self._touch()
            if not self.shutdown_requested:
                self.render_queue.append(entry)
                self.cond.notify_all()
        return {"ok": True, "queued": pages}

    def drain_and_shutdown(self, timeout_sec: float = 3600.0) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.5, float(timeout_sec))
        with self.cond:
            self._touch()
            self.prefetch_extract.clear()
            self.draining = True
            self.cond.notify_all()

            while not self.shutdown_requested:
                idle_render = (
                    len(self.render_queue) == 0
                    and self.render_in_flight == 0
                    and (not self.current_task or self.current_task.get("stage") != "render")
                )
                if idle_render:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(timeout=min(0.25, remaining))

            result = {
                "ok": True,
                "rendered_paths": list(self.rendered_paths),
                "failed_render": dict(self.failed_render),
                "extracted_pages": sorted(self.extracted_set),
            }
        threading.Thread(target=self._stop_now, daemon=True).start()
        return result

    def shutdown(self) -> dict[str, Any]:
        with self.cond:
            self.prefetch_extract.clear()
            self.urgent_extract.clear()
            self.render_queue.clear()
            self.shutdown_requested = True
            self.cond.notify_all()
        threading.Thread(target=self._stop_now, daemon=True).start()
        return {"ok": True}

    def _stop_now(self) -> None:
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        _remove_file_quiet(self.state_path)
        srv = self.server
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass

    def _pop_next_task(self) -> Optional[tuple[str, Any]]:
        with self.cond:
            while not self.shutdown_requested:
                while self.urgent_extract:
                    pidx = self.urgent_extract.pop(0)
                    if in_done(pidx, self.extracted_set, self.failed_extract):
                        continue
                    self.current_task = {"stage": "extract", "page": pidx, "urgent": True}
                    self.cond.notify_all()
                    return ("extract", (pidx, True))

                if self.render_queue:
                    job = self.render_queue.pop(0)
                    self.render_in_flight += len(job.get("pages") or [])
                    self.current_task = {"stage": "render", "pages": list(job.get("pages") or [])}
                    self.cond.notify_all()
                    return ("render", job)

                if not self.draining:
                    while self.prefetch_extract:
                        pidx = self.prefetch_extract.pop(0)
                        if in_done(pidx, self.extracted_set, self.failed_extract):
                            continue
                        self.current_task = {"stage": "extract", "page": pidx, "urgent": False}
                        self.cond.notify_all()
                        return ("extract", (pidx, False))

                self.cond.wait(timeout=0.25)
            return None

    def _run_extract_task(self, worker: Any, pidx: int) -> None:
        if not (0 <= pidx < len(self.pages)):
            with self.cond:
                self.failed_extract[str(pidx)] = "page_index_out_of_range"
                self.current_task = None
                self.cond.notify_all()
            return

        json_path = self._page_json_path(pidx)
        if json_path.is_file():
            with self.cond:
                self.extracted_set.add(pidx)
                self.current_task = None
                self._touch()
                self.cond.notify_all()
            return

        img_path = str(self.pages[pidx]["image_path"])
        try:
            res = worker.run_stage(
                "extract",
                [img_path],
                config_overrides=self.config_overrides,
                overwrite=self.overwrite,
                timeout_sec=self.timeout_sec,
            )
            ok = bool(res.get("ok", True))
            items = res.get("items") or []
            if items and items[0].get("json_path"):
                self.pages[pidx]["json_path"] = items[0]["json_path"]
            with self.cond:
                if ok or self._page_json_path(pidx).is_file():
                    self.extracted_set.add(pidx)
                    self.failed_extract.pop(str(pidx), None)
                else:
                    self.failed_extract[str(pidx)] = str(res.get("error") or "extract_failed")
                self.current_task = None
                self._touch()
                self.cond.notify_all()
            self._log({"event": "daemon_extract", "page": pidx, "ok": ok})
        except Exception as exc:
            with self.cond:
                self.failed_extract[str(pidx)] = str(exc)
                self.current_task = None
                self._touch()
                self.cond.notify_all()
            self._log({"event": "daemon_extract_error", "page": pidx, "error": str(exc)})

    def _run_render_task(self, worker: Any, job: dict[str, Any]) -> None:
        pages = [int(p) for p in (job.get("pages") or [])]
        inpaint = bool(job.get("inpaint", True))
        no_render = bool(job.get("no_render", False))
        preset = str(job.get("preset") or "chinese_png")
        output_dir = job.get("output_dir")
        overwrite = bool(job.get("overwrite", self.overwrite))
        preset_cfg = EXPORT_PRESETS.get(preset, EXPORT_PRESETS["chinese_png"])
        effective_chinese = False if output_dir else bool(preset_cfg.get("save_to_chinese_dir", True))
        effective_format = preset_cfg.get("output_format")

        try:
            for pidx in pages:
                if not (0 <= pidx < len(self.pages)):
                    with self.cond:
                        self.failed_render[str(pidx)] = "page_index_out_of_range"
                    continue
                img_path = str(self.pages[pidx]["image_path"])
                try:
                    if inpaint:
                        inp_res = worker.run_stage(
                            "inpaint",
                            [img_path],
                            config_overrides=self.config_overrides,
                            overwrite=overwrite,
                            timeout_sec=self.timeout_sec,
                        )
                        items = inp_res.get("items") or []
                        if items and items[0].get("inpainted_path"):
                            self.pages[pidx]["inpainted_path"] = items[0]["inpainted_path"]
                        if not inp_res.get("ok", True):
                            with self.cond:
                                self.failed_render[str(pidx)] = str(inp_res.get("error") or "inpaint_failed")
                            continue

                    if not no_render:
                        rnd_res = worker.run_stage(
                            "render",
                            [img_path],
                            config_overrides=self.config_overrides,
                            output_dir=output_dir,
                            save_to_chinese_dir=effective_chinese,
                            overwrite=overwrite,
                            output_format=effective_format,
                            timeout_sec=self.timeout_sec,
                        )
                        items = rnd_res.get("items") or []
                        out_p = items[0].get("output_path") if items else None
                        if not rnd_res.get("ok", True) and not out_p:
                            with self.cond:
                                self.failed_render[str(pidx)] = str(rnd_res.get("error") or "render_failed")
                            continue
                        if out_p:
                            with self.cond:
                                self.rendered_paths.append(str(out_p))
                except Exception as exc:
                    with self.cond:
                        self.failed_render[str(pidx)] = str(exc)
        finally:
            with self.cond:
                self.render_in_flight = max(0, self.render_in_flight - len(pages))
                self.current_task = None
                self._touch()
                self.cond.notify_all()
            self._log({"event": "daemon_render", "pages": pages, "inpaint": inpaint, "no_render": no_render})

    def consumer_loop(self) -> None:
        try:
            with self.worker_cls() as worker:
                self.worker = worker
                if hasattr(worker, "_log_file") and worker._log_file:
                    self.worker_log_file = str(worker._log_file)
                while not self.shutdown_requested:
                    task = self._pop_next_task()
                    if task is None:
                        break
                    kind, payload = task
                    if kind == "extract":
                        pidx, _urgent = payload
                        self._run_extract_task(worker, pidx)
                    elif kind == "render":
                        self._run_render_task(worker, payload)
        finally:
            self.worker = None

    def watchdog_loop(self) -> None:
        if self.idle_timeout <= 0:
            return
        while not self.stop_event.wait(timeout=0.15):
            with self.cond:
                busy = (
                    self.current_task is not None
                    or self.render_in_flight > 0
                    or bool(self.urgent_extract)
                    or bool(self.render_queue)
                    or bool(self.prefetch_extract)
                )
                elapsed = time.monotonic() - self.last_activity
                if not busy and elapsed >= self.idle_timeout:
                    self.shutdown_requested = True
                    self.cond.notify_all()
                    break
        self._stop_now()


class AgentGpuDaemonServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        daemon_state: _DaemonState,
        token: str,
    ) -> None:
        self.daemon_state = daemon_state
        self.auth_token = token
        daemon_state.server = self
        super().__init__(server_address, _DaemonHandler)

    def start_background_threads(self) -> None:
        state = self.daemon_state
        state.consumer_thread = threading.Thread(target=state.consumer_loop, name="agent-gpu-consumer", daemon=True)
        state.consumer_thread.start()
        if state.idle_timeout > 0:
            state.watchdog_thread = threading.Thread(target=state.watchdog_loop, name="agent-gpu-watchdog", daemon=True)
            state.watchdog_thread.start()

    def shutdown_cleanly(self) -> None:
        state = self.daemon_state
        state.shutdown_requested = True
        with state.cond:
            state.cond.notify_all()
        state.stop_event.set()
        _remove_file_quiet(state.state_path)
        try:
            self.shutdown()
        except Exception:
            pass
        try:
            self.server_close()
        except Exception:
            pass
        if state.consumer_thread is not None:
            state.consumer_thread.join(timeout=5.0)


class _DaemonHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _authorized(self) -> bool:
        srv: AgentGpuDaemonServer = self.server  # type: ignore[assignment]
        hdr = self.headers.get("X-Agent-Token") or ""
        return secrets.compare_digest(hdr, srv.auth_token)

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        srv: AgentGpuDaemonServer = self.server  # type: ignore[assignment]
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(200, {"ok": True, "pid": os.getpid()})
        elif path == "/status":
            self._send_json(200, srv.daemon_state.status_dict())
        else:
            self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        srv: AgentGpuDaemonServer = self.server  # type: ignore[assignment]
        path = self.path.split("?", 1)[0]
        body = self._read_json_body()

        if path == "/wait_extract":
            pages = body.get("pages") or []
            timeout_sec = float(body.get("timeout_sec", 300.0))
            res = srv.daemon_state.wait_extract(pages, timeout_sec=timeout_sec)
            self._send_json(200, res)
        elif path == "/enqueue_render":
            res = srv.daemon_state.enqueue_render(body)
            self._send_json(200, res)
        elif path == "/drain_and_shutdown":
            timeout_sec = float(body.get("timeout_sec", 3600.0))
            res = srv.daemon_state.drain_and_shutdown(timeout_sec=timeout_sec)
            self._send_json(200, res)
        elif path == "/shutdown":
            res = srv.daemon_state.shutdown()
            self._send_json(200, res)
        else:
            self._send_json(404, {"ok": False, "error": "not_found"})


class AgentDaemonClient:
    def __init__(self, host: str, port: int, token: str, *, timeout: float = 30.0) -> None:
        self.host = host
        self.port = int(port)
        self.token = token
        self.timeout = float(timeout)

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        url = f"http://{self.host}:{self.port}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {
            "X-Agent-Token": self.token,
            "Connection": "close",
        }
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        req_timeout = self.timeout if timeout is None else float(timeout)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=req_timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health", timeout=5.0)

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/status", timeout=10.0)

    def wait_extract(self, pages: list[int], timeout_sec: float = 300.0) -> dict[str, Any]:
        return self._request(
            "POST",
            "/wait_extract",
            {"pages": [int(p) for p in pages], "timeout_sec": float(timeout_sec)},
            timeout=max(30.0, float(timeout_sec) + 10.0),
        )

    def enqueue_render(
        self,
        pages: list[int],
        *,
        inpaint: bool = True,
        no_render: bool = False,
        preset: str = "chinese_png",
        output_dir: Optional[str] = None,
        overwrite: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/enqueue_render",
            {
                "pages": [int(p) for p in pages],
                "inpaint": bool(inpaint),
                "no_render": bool(no_render),
                "preset": str(preset),
                "output_dir": output_dir,
                "overwrite": bool(overwrite),
            },
            timeout=15.0,
        )

    def drain_and_shutdown(self, timeout_sec: float = 3600.0) -> dict[str, Any]:
        return self._request(
            "POST",
            "/drain_and_shutdown",
            {"timeout_sec": float(timeout_sec)},
            timeout=max(60.0, min(float(timeout_sec), 3600.0)),
        )

    def shutdown(self) -> dict[str, Any]:
        return self._request("POST", "/shutdown", {}, timeout=10.0)


def connect_daemon(work_dir: Path) -> Optional[AgentDaemonClient]:
    state_path = get_agent_daemon_path(Path(work_dir))
    if not state_path.is_file():
        return None
    try:
        info = json.loads(state_path.read_text(encoding="utf-8"))
        host = str(info["host"])
        port = int(info["port"])
        token = str(info["token"])
        client = AgentDaemonClient(host, port, token)
        res = client.health()
        if res.get("ok"):
            return client
    except Exception:
        return None
    return None


def stop_daemon(work_dir: Path, *, force: bool = False) -> bool:
    work_path = Path(work_dir)
    state_path = get_agent_daemon_path(work_path)
    info: dict[str, Any] = {}
    if state_path.is_file():
        try:
            info = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            info = {}

    client = connect_daemon(work_path)
    stopped = False
    if client is not None:
        try:
            client.shutdown()
            stopped = True
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if connect_daemon(work_path) is None:
                    break
                time.sleep(0.1)
        except Exception:
            stopped = False

    pid = info.get("pid")
    if force and (not stopped or connect_daemon(work_path) is not None) and isinstance(pid, int) and pid > 0 and pid != os.getpid():
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                os.kill(pid, 9)
            stopped = True
        except Exception:
            pass

    _remove_file_quiet(state_path)
    return stopped


def start_daemon(
    project: dict[str, Any],
    *,
    selected_indices: list[int],
    config_overrides: Optional[dict[str, Any]] = None,
    idle_timeout: int = 600,
    overwrite: bool = True,
    timeout_sec: int = 3600,
    repo_root: Optional[Path] = None,
) -> AgentDaemonClient:
    pages = project.get("pages") or []
    if pages and pages[0].get("image_path"):
        work_dir = Path(pages[0]["image_path"]).expanduser().resolve().parent / "manga_translator_work"
    elif project.get("project_path"):
        work_dir = Path(project["project_path"]).expanduser().resolve().parent
    else:
        work_dir = Path.cwd() / "manga_translator_work"

    work_dir.mkdir(parents=True, exist_ok=True)
    state_path = get_agent_daemon_path(work_dir)
    if state_path.is_file():
        existing = connect_daemon(work_dir)
        if existing is not None:
            stop_daemon(work_dir, force=True)
        else:
            _remove_file_quiet(state_path)
    token = secrets.token_hex(16)

    effective_root = repo_root
    if effective_root is None:
        try:
            effective_root = find_repo_root()
        except Exception:
            effective_root = None

    merged_cfg = deep_merge_dict(project.get("config_overrides") or {}, config_overrides or {})
    init_payload = {
        "work_dir": str(work_dir),
        "state_path": str(state_path),
        "token": token,
        "pages": pages,
        "prefetch_pages": [int(i) for i in selected_indices],
        "config_overrides": merged_cfg,
        "overwrite": bool(overwrite),
        "timeout_sec": int(timeout_sec),
        "idle_timeout": int(idle_timeout),
        "repo_root": str(effective_root) if effective_root else None,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    init_path = work_dir / "agent_daemon_init.json"
    _atomic_write_json(init_path, init_payload)

    cmd = [
        sys.executable,
        "-m",
        "cli_anything.manga_translator.core.agent_daemon",
        "--state",
        str(state_path),
        "--init",
        str(init_path),
    ]
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if effective_root is not None and effective_root.exists():
        popen_kwargs["cwd"] = str(effective_root)
    env = os.environ.copy()
    py_paths: list[str] = []
    if effective_root is not None:
        py_paths.append(str(effective_root))
        harness_dir = effective_root / "agent-harness"
        if harness_dir.is_dir():
            py_paths.append(str(harness_dir))
    if py_paths:
        existing = env.get("PYTHONPATH", "")
        parts = py_paths + ([existing] if existing else [])
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(parts))
    popen_kwargs["env"] = env
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        popen_kwargs["creationflags"] = creationflags
    else:
        popen_kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **popen_kwargs)

    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        client = connect_daemon(work_dir)
        if client is not None:
            return client
        time.sleep(0.1)

    raise TimeoutError(f"Timed out waiting for Agent GPU daemon to start at {state_path}")


def _run_server_cli(state_path: Path, init_path: Path, *, worker_cls: Any = PersistentBackendWorker) -> None:
    init_data = json.loads(init_path.read_text(encoding="utf-8"))
    init_data["state_path"] = str(state_path)
    token = str(init_data.get("token") or secrets.token_hex(16))

    daemon_state = _DaemonState(init_data, worker_cls=worker_cls)
    server = AgentGpuDaemonServer(("127.0.0.1", 0), daemon_state, token)
    host, port = server.server_address[0], server.server_address[1]

    state_payload = {
        "pid": os.getpid(),
        "host": host,
        "port": port,
        "token": token,
        "started_at": init_data.get("started_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "log_file": daemon_state.log_file,
        "worker_log_file": daemon_state.worker_log_file,
        "idle_timeout": daemon_state.idle_timeout,
    }
    _atomic_write_json(state_path, state_payload)
    server.start_background_threads()

    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.shutdown_cleanly()
        _remove_file_quiet(init_path)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Local HTTP GPU daemon for Agent self-translation.")
    parser.add_argument("--state", required=True, help="Path to agent_daemon.json")
    parser.add_argument("--init", required=True, help="Path to daemon init JSON")
    args = parser.parse_args(argv)
    _run_server_cli(Path(args.state).resolve(), Path(args.init).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
