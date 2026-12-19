"""Export presets and high-level extract, inpaint, render, and pipeline orchestration."""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.core.gemlatch_translator import (
    GemlatchError,
    _HARD_FATAL_EXIT_CODES,
    _build_subset_batch,
    _build_task_prompt,
    _delete_cdp_gemini_chat,
    _invoke_gemlatch,
    _is_moderation_refusal,
    _load_semantic_linebreak_config,
    _merge_patch,
    _prepare_batch_attachments,
    append_gemlatch_log,
    check_gemlatch_health,
    create_gemlatch_log_path,
    extract_translation_block,
    find_missing_entries,
    load_prompt_instructions,
    resolve_default_prompt_file,
    translate_via_gemlatch,
)
from cli_anything.manga_translator.core.glossary import (
    SessionGlossary,
    load_extract_glossary_default,
    parse_new_terms_block,
)
from cli_anything.manga_translator.core.manifest import (
    apply_translations,
    audit_project_translations,
    build_prev_context_turns,
    export_manifest,
    format_compact_tsv,
    format_prev_context_block,
    get_work_json_path,
    load_context_size_default,
    order_regions_for_reading,
    parse_patch_text,
)

MIN_CACHE_TEXT_LEN = 12
from cli_anything.manga_translator.core.project import parse_pages_spec, refresh_project_pages
from cli_anything.manga_translator.utils.manga_backend import (
    PersistentBackendWorker,
    deep_merge_dict,
    find_gemlatch_binary,
    find_repo_root,
    run_backend_stage,
)

EXPORT_PRESETS: dict[str, dict[str, Any]] = {
    "chinese_png": {
        "name": "chinese_png",
        "description": "Save rendered PNG files to <source_dir>/Chinese/.",
        "save_to_chinese_dir": True,
        "output_format": "png",
        "inpaint_only": False,
    },
    "chinese_original": {
        "name": "chinese_original",
        "description": "Save rendered images in original extension to <source_dir>/Chinese/.",
        "save_to_chinese_dir": True,
        "output_format": None,
        "inpaint_only": False,
    },
    "custom_png": {
        "name": "custom_png",
        "description": "Save rendered PNG files to an explicit --output-dir.",
        "save_to_chinese_dir": False,
        "output_format": "png",
        "inpaint_only": False,
    },
    "custom_webp": {
        "name": "custom_webp",
        "description": "Save rendered WebP files to an explicit --output-dir.",
        "save_to_chinese_dir": False,
        "output_format": "webp",
        "inpaint_only": False,
    },
    "inpaint_only": {
        "name": "inpaint_only",
        "description": "Erase text into manga_translator_work/inpainted/ without rendering text.",
        "save_to_chinese_dir": False,
        "output_format": None,
        "inpaint_only": True,
    },
}


def _select_image_paths(project: dict[str, Any], pages_spec: Optional[str]) -> tuple[list[int], list[str]]:
    pages = project.get("pages") or []
    indices = parse_pages_spec(pages_spec, len(pages))
    return indices, [str(pages[idx]["image_path"]) for idx in indices]


def _sync_stage_items_into_project(project: dict[str, Any], indices: list[int], report: dict[str, Any]) -> None:
    pages = project.get("pages") or []
    items = report.get("items") or []
    for pos, idx in enumerate(indices):
        if pos >= len(items) or not (0 <= idx < len(pages)):
            continue
        item = items[pos]
        if item.get("json_path"):
            pages[idx]["json_path"] = item["json_path"]
        if item.get("inpainted_path"):
            pages[idx]["inpainted_path"] = item["inpainted_path"]
        if item.get("output_path"):
            pages[idx]["output_path"] = item["output_path"]
    refresh_project_pages(project)


def run_extract(
    project: dict[str, Any],
    *,
    pages_spec: Optional[str] = None,
    config_overrides: Optional[dict[str, Any]] = None,
    overwrite: bool = True,
    timeout_sec: int = 3600,
) -> dict[str, Any]:
    """Run ``MangaTranslator`` template+save_text extraction for selected project pages."""
    indices, image_paths = _select_image_paths(project, pages_spec)
    merged_cfg = deep_merge_dict(project.get("config_overrides") or {}, config_overrides or {})
    report = run_backend_stage(
        "extract",
        image_paths,
        config_overrides=merged_cfg,
        overwrite=overwrite,
        timeout_sec=timeout_sec,
    )
    _sync_stage_items_into_project(project, indices, report)
    return report


def run_inpaint(
    project: dict[str, Any],
    *,
    pages_spec: Optional[str] = None,
    config_overrides: Optional[dict[str, Any]] = None,
    overwrite: bool = True,
    timeout_sec: int = 3600,
) -> dict[str, Any]:
    """Run fast mask-reuse inpainting (or full ``inpaint_only``) for selected pages."""
    indices, image_paths = _select_image_paths(project, pages_spec)
    merged_cfg = deep_merge_dict(project.get("config_overrides") or {}, config_overrides or {})
    report = run_backend_stage(
        "inpaint",
        image_paths,
        config_overrides=merged_cfg,
        overwrite=overwrite,
        timeout_sec=timeout_sec,
    )
    _sync_stage_items_into_project(project, indices, report)
    return report


def render(
    project: dict[str, Any],
    *,
    preset: str = "chinese_png",
    output_dir: Optional[str] = None,
    output_format: Optional[str] = None,
    save_to_chinese_dir: Optional[bool] = None,
    pages_spec: Optional[str] = None,
    config_overrides: Optional[dict[str, Any]] = None,
    overwrite: bool = True,
    timeout_sec: int = 3600,
) -> dict[str, Any]:
    """Render translated pages via ``load_text`` mode (or inpaint-only preset)."""
    if preset not in EXPORT_PRESETS:
        raise ValueError(
            f"Unknown export preset '{preset}'. Available: {', '.join(sorted(EXPORT_PRESETS))}"
        )
    preset_cfg = EXPORT_PRESETS[preset]
    if preset_cfg.get("inpaint_only"):
        return run_inpaint(
            project,
            pages_spec=pages_spec,
            config_overrides=config_overrides,
            overwrite=overwrite,
            timeout_sec=timeout_sec,
        )

    indices, image_paths = _select_image_paths(project, pages_spec)
    merged_cfg = deep_merge_dict(project.get("config_overrides") or {}, config_overrides or {})
    effective_chinese = save_to_chinese_dir if save_to_chinese_dir is not None else preset_cfg["save_to_chinese_dir"]
    if output_dir and save_to_chinese_dir is None:
        effective_chinese = False
    effective_format = output_format if output_format is not None else preset_cfg["output_format"]

    report = run_backend_stage(
        "render",
        image_paths,
        config_overrides=merged_cfg,
        output_dir=output_dir,
        save_to_chinese_dir=effective_chinese,
        overwrite=overwrite,
        output_format=effective_format,
        timeout_sec=timeout_sec,
    )
    _sync_stage_items_into_project(project, indices, report)
    return report


def _page_has_json_and_regions(page: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
    image_path = str(page.get("image_path") or "")
    jp = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(image_path)
    if not jp.is_file():
        return False, []
    try:
        root = json.loads(jp.read_text(encoding="utf-8"))
    except Exception:
        return False, []
    if not isinstance(root, dict) or not root:
        return False, []
    entry = root[next(iter(root.keys()))]
    if isinstance(entry, list):
        regions = entry
    elif isinstance(entry, dict):
        regions = entry.get("regions") or []
    else:
        regions = []
    if not isinstance(regions, list):
        regions = []
    return True, [r for r in regions if isinstance(r, dict)]


def _page_needs_translation(regions: list[dict[str, Any]]) -> bool:
    from cli_anything.manga_translator.core.manifest import is_punctuation_only

    for reg in regions:
        src = str(reg.get("text") or "").strip()
        if not src or is_punctuation_only(src):
            continue
        if not str(reg.get("translation") or "").strip():
            return True
    return False


def _expected_render_output_path(
    image_path: str,
    preset_cfg: dict[str, Any],
    output_dir: Optional[str],
    save_to_chinese_dir: Optional[bool],
    output_format: Optional[str],
) -> Path:
    img = Path(image_path).expanduser().resolve()
    ext = (output_format or preset_cfg.get("output_format") or img.suffix.lstrip(".") or "png").lstrip(".")
    eff_chinese = save_to_chinese_dir if save_to_chinese_dir is not None else bool(preset_cfg.get("save_to_chinese_dir"))
    if output_dir and save_to_chinese_dir is None:
        eff_chinese = False
    if output_dir:
        out_dir = Path(output_dir).expanduser().resolve()
    elif eff_chinese:
        out_dir = img.parent / "Chinese"
    else:
        out_dir = img.parent / "manga_translator_work" / "rendered"
    return out_dir / f"{img.stem}.{ext}"


def run_concurrent_pipeline(
    project: dict[str, Any],
    *,
    target_lang: str = "CHS",
    prompt_file: Optional[str] = None,
    batch_regions: int = 150,
    preset: str = "chinese_png",
    output_dir: Optional[str] = None,
    inpaint: bool = True,
    no_render: bool = False,
    pages_spec: Optional[str] = None,
    cdp_port: int = 9333,
    port: int = 3006,
    mention: str = "Gemlatch",
    web_model: Optional[str] = None,
    ui_mode: Optional[str] = None,
    gemlatch_bin: Optional[str] = None,
    max_retries: int = 3,
    timeout_sec: int = 3600,
    gemlatch_timeout_sec: int = 600,
    overwrite: bool = True,
    prompt_refresh_every: int = 30,
    skip_on_refusal: bool = True,
    semantic_linebreak: Optional[bool] = None,
    multimodal: bool = False,
    multimodal_max_size: int = 1280,
    delete_old_chat: bool = True,
    batch_pages: int = 5,
    glossary_file: Optional[str] = None,
    extract_glossary: Optional[bool] = None,
    save_glossary: bool = False,
    save_glossary_name: Optional[str] = None,
    via: str = "gemlatch",
    api_provider: Optional[str] = None,
    api_model: Optional[str] = None,
    api_base: Optional[str] = None,
    api_call_fn: Any = None,
    worker_factory: Any = None,
    invoke_gemlatch_fn: Any = None,
    context_size: Optional[int] = None,
) -> dict[str, Any]:
    """Run page-level concurrent Extract <-> Translate <-> Render pipeline."""
    norm_via = str(via or "gemlatch").strip().lower()
    if norm_via not in {"gemlatch", "api"}:
        raise ValueError(f"Unsupported concurrent pipeline mode '{via}'. Expected gemlatch or api.")

    api_settings: Any = None
    if norm_via == "api":
        from cli_anything.manga_translator.core.api_translator import (
            ApiTranslateError,
            build_api_prompts,
            call_api_translate,
            resolve_api_runtime_settings,
        )

        api_settings = resolve_api_runtime_settings(
            provider=api_provider,
            model=api_model,
            base_url=api_base,
            config_overrides=project.get("config_overrides") if isinstance(project.get("config_overrides"), dict) else None,
        )
        if api_call_fn is None and not api_settings.candidates:
            raise ApiTranslateError(
                f"No API key configured for provider '{api_settings.provider}'. "
                "Configure your API key in desktop MTU (.env) or pass --api-provider.",
                error="api_config_error",
                exit_code=2,
            )
        binary = ""
        _api_caller = api_call_fn or call_api_translate

        def _invoke_api_adapter(_bin: str, _task_text: str, **kwargs: Any) -> dict[str, Any]:
            sys_p = str(kwargs.pop("_api_system_prompt", "") or "")
            usr_p = str(kwargs.pop("_api_user_prompt", "") or _task_text)
            ctx_turns = kwargs.pop("_api_context_turns", None)
            attach = kwargs.get("attach_files")
            t_sec = int(kwargs.get("timeout_sec") or gemlatch_timeout_sec or 180)
            try:
                return _api_caller(
                    sys_p,
                    usr_p,
                    settings=api_settings,
                    attach_files=attach,
                    timeout_sec=t_sec,
                    context_turns=ctx_turns,
                )
            except ApiTranslateError as exc:
                is_fatal = exc.error in {"api_config_error", "api_auth_error"}
                raise GemlatchError(
                    str(exc),
                    exit_code=10 if is_fatal else (15 if exc.error == "api_rate_limited" else 2),
                    error=exc.error,
                    details={"refusal": exc.refusal, **exc.details},
                ) from exc

        invoke_fn = _invoke_api_adapter
    else:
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
        invoke_fn = invoke_gemlatch_fn or _invoke_gemlatch
    worker_cls = worker_factory or PersistentBackendWorker

    if preset not in EXPORT_PRESETS:
        raise ValueError(
            f"Unknown export preset '{preset}'. Available: {', '.join(sorted(EXPORT_PRESETS))}"
        )
    preset_cfg = EXPORT_PRESETS[preset]
    effective_chinese = preset_cfg["save_to_chinese_dir"]
    if output_dir:
        effective_chinese = False
    effective_format = preset_cfg["output_format"]

    pages = project.get("pages") or []
    selected_indices = parse_pages_spec(pages_spec, len(pages))
    total_pages = len(selected_indices)
    merged_cfg = deep_merge_dict(project.get("config_overrides") or {}, {})

    repo_root: Optional[Path] = None
    try:
        repo_root = find_repo_root()
    except Exception:
        repo_root = None
    prompt_instructions = load_prompt_instructions(prompt_file, repo_root=repo_root)
    resolved_prompt = resolve_default_prompt_file(prompt_file, repo_root=repo_root)
    cfg_lb_enabled, cfg_lb_prompt = _load_semantic_linebreak_config(repo_root)
    use_semantic_lb = cfg_lb_enabled if semantic_linebreak is None else bool(semantic_linebreak)
    lb_instructions = cfg_lb_prompt if use_semantic_lb else ""
    extra_glossary = project.get("glossary") if isinstance(project.get("glossary"), dict) else {}
    use_extract_glossary = (
        load_extract_glossary_default(repo_root) if extract_glossary is None else bool(extract_glossary)
    )
    session_glossary = SessionGlossary()
    session_glossary.load_initial(glossary_file, repo_root=repo_root, extra_flat=extra_glossary)
    extracted_terms_count = 0
    saved_glossary_path = ""
    log_path = create_gemlatch_log_path("cli_pipeline", repo_root=repo_root)
    worker_log_file = ""
    append_gemlatch_log(
        log_path,
        {
            "event": "session_start",
            "concurrent": True,
            "total_pages": total_pages,
            "target_lang": target_lang,
            "prompt_file": resolved_prompt,
            "prompt_chars": len(prompt_instructions),
            "semantic_linebreak": use_semantic_lb,
            "multimodal": bool(multimodal),
            "delete_old_chat": bool(delete_old_chat),
            "max_retries": int(max_retries),
            "prompt_refresh_every": int(prompt_refresh_every),
            "preset": preset,
        },
    )

    project_lock = threading.Lock()
    stop_event = threading.Event()
    fatal_error: list[BaseException] = []

    effective_ctx_size = (
        load_context_size_default(repo_root) if context_size is None else max(0, int(context_size))
    )
    cache_hits = 0
    extracted_pages = 0
    translated_pages = 0
    rendered_pages = 0
    rendered_paths: list[str] = []
    skipped_pages: list[dict[str, Any]] = []
    failed_pages: list[dict[str, Any]] = []

    to_extract: list[int] = []
    translate_queue: queue.Queue[Optional[int]] = queue.Queue()
    render_queue: queue.Queue[Optional[int]] = queue.Queue()
    skip_inpaint_pages: set[int] = set()

    for pidx in selected_indices:
        page = pages[pidx]
        has_json, regions = _page_has_json_and_regions(page)
        if not has_json:
            to_extract.append(pidx)
        elif _page_needs_translation(regions):
            if not regions:
                skip_inpaint_pages.add(pidx)
            translate_queue.put(pidx)
        else:
            if not regions:
                skip_inpaint_pages.add(pidx)
            out_path = _expected_render_output_path(
                str(page.get("image_path") or ""),
                preset_cfg,
                output_dir,
                effective_chinese,
                effective_format,
            )
            if (
                not no_render and (overwrite or not out_path.is_file())
            ) or (inpaint and regions and not page.get("inpainted_path")):
                render_queue.put(pidx)

    def _apply_page_patch(pidx: int, page_patch_map: dict[int, Any]) -> None:
        merged_p: dict[str, Any] = {"dedup": {}, "pages": {pidx: page_patch_map}}
        with project_lock:
            if page_patch_map:
                apply_translations(project, merged_p, keep_original_txt=False, postprocess=True)

    def _translate_single_page_fallback(
        fpidx: int,
        orig_rows: list[tuple[int, str]],
        orig_line_counts: dict[int, int],
        existing_page_patch: dict[int, Any],
        active_chat_url_ref: list[Optional[str]],
        real_send_count_ref: list[int],
    ) -> tuple[bool, dict[int, Any], bool]:
        """Retry one page individually with fresh chat + guidelines up to max_retries times."""
        nonlocal extracted_terms_count
        page_patch_map: dict[int, Any] = dict(existing_page_patch)
        page_batch = {
            "dedup_entries": {},
            "pages": {fpidx: orig_rows},
            "dedup_line_counts": None,
            "page_line_counts": {fpidx: orig_line_counts} if use_semantic_lb else None,
            "expected_dedup_ids": [],
            "expected_page_regions": [[fpidx, rid] for rid, _ in orig_rows],
            "region_count": len(orig_rows),
            "tsv": format_compact_tsv(
                {},
                {fpidx: orig_rows},
                page_line_counts={fpidx: orig_line_counts} if use_semantic_lb else None,
            ),
        }
        attempts = max(1, int(max_retries))
        last_refusal = False
        for attempt in range(1, attempts + 1):
            if stop_event.is_set():
                return False, page_patch_map, last_refusal
            missing_info = find_missing_entries(page_batch, {"dedup": {}, "pages": {fpidx: page_patch_map}})
            if missing_info["missing_count"] == 0:
                return True, page_patch_map, last_refusal
            f_sub = _build_subset_batch(page_batch, missing_info) if attempt > 1 else page_batch
            retry_glossary = session_glossary.match_for_texts([t for _rid, t in orig_rows])
            retry_kwargs: dict[str, Any] = {
                "port": port,
                "cdp_port": cdp_port,
                "timeout_sec": gemlatch_timeout_sec,
                "continue_chat": False,
                "mention": mention,
                "web_model": web_model,
                "ui_mode": ui_mode,
                "attach_files": None,
            }
            if norm_via == "api":
                ctx_turns = (
                    build_prev_context_turns(project, fpidx, context_size=effective_ctx_size)
                    if effective_ctx_size > 0
                    else []
                )
                sys_p, usr_p = build_api_prompts(
                    f_sub,
                    target_lang=target_lang,
                    prompt_instructions=prompt_instructions,
                    glossary=retry_glossary,
                    batch_index=fpidx + 1,
                    total_batches=total_pages,
                    is_retry=True,
                    line_break_instructions=lb_instructions,
                    multimodal=False,
                    extract_glossary=use_extract_glossary,
                )
                retry_task = usr_p
                retry_kwargs["_api_system_prompt"] = sys_p
                retry_kwargs["_api_user_prompt"] = usr_p
                retry_kwargs["_api_context_turns"] = ctx_turns or None
            else:
                retry_task = _build_task_prompt(
                    f_sub,
                    target_lang=target_lang,
                    prompt_instructions=prompt_instructions,
                    glossary=retry_glossary,
                    batch_index=fpidx + 1,
                    total_batches=total_pages,
                    is_retry=True,
                    include_guidelines=True,
                    line_break_instructions=lb_instructions,
                    multimodal=False,
                    extract_glossary=use_extract_glossary,
                )
                if fpidx > 0 and effective_ctx_size > 0:
                    ctx_turns = build_prev_context_turns(project, fpidx, context_size=effective_ctx_size)
                    ctx_block = format_prev_context_block(ctx_turns)
                    if ctx_block:
                        retry_task = f"{ctx_block}\n\n{retry_task}"
            real_send_count_ref[0] += 1
            old_url = active_chat_url_ref[0]
            if invoke_fn is _invoke_gemlatch and delete_old_chat and old_url:
                retry_kwargs["delete_old_chat_url"] = old_url
            append_gemlatch_log(
                log_path,
                {
                    "event": "page_translate_request",
                    "page": fpidx,
                    "attempt": attempt,
                    "region_count": f_sub.get("region_count", 0),
                    "continue_chat": False,
                    "include_guidelines": True,
                    "prompt_chars": len(retry_task),
                    "delete_old_chat_url": retry_kwargs.get("delete_old_chat_url"),
                },
            )
            try:
                retry_report = invoke_fn(binary, retry_task, **retry_kwargs)
                if isinstance(retry_report, dict) and retry_report.get("chat_url"):
                    active_chat_url_ref[0] = str(retry_report["chat_url"])
            except GemlatchError as exc:
                append_gemlatch_log(
                    log_path,
                    {
                        "event": "page_translate_error",
                        "page": fpidx,
                        "attempt": attempt,
                        "exit_code": exc.exit_code,
                        "error": exc.error,
                        "message": str(exc)[:500],
                    },
                )
                if isinstance(exc.details, dict):
                    rep = exc.details.get("report")
                    if isinstance(rep, dict) and rep.get("chat_url"):
                        active_chat_url_ref[0] = str(rep["chat_url"])
                if exc.exit_code in _HARD_FATAL_EXIT_CODES or not skip_on_refusal:
                    fatal_error.append(exc)
                    stop_event.set()
                    return False, page_patch_map, last_refusal
                last_refusal = last_refusal or _is_moderation_refusal(str(exc)) or _is_moderation_refusal(exc.details)
                continue
            if use_extract_glossary:
                extracted_terms_count += session_glossary.merge_terms(parse_new_terms_block(retry_report))
            retry_block = extract_translation_block(retry_report)
            retry_refusal = (not retry_block) and _is_moderation_refusal(retry_report)
            if retry_refusal:
                last_refusal = True
                append_gemlatch_log(
                    log_path,
                    {
                        "event": "page_translate_response",
                        "page": fpidx,
                        "attempt": attempt,
                        "has_block": False,
                        "missing_count": missing_info["missing_count"],
                        "refusal": True,
                        "chat_url": retry_report.get("chat_url") if isinstance(retry_report, dict) else None,
                        "reply_excerpt": str(retry_report.get("summary") or "")[:600] if isinstance(retry_report, dict) else "",
                    },
                )
                continue
            retry_patch = parse_patch_text(retry_block) if retry_block else {"dedup": {}, "pages": {}}
            page_patch_map.update((retry_patch.get("pages") or {}).get(fpidx) or {})
            missing_info = find_missing_entries(page_batch, {"dedup": {}, "pages": {fpidx: page_patch_map}})
            append_gemlatch_log(
                log_path,
                {
                    "event": "page_translate_response",
                    "page": fpidx,
                    "attempt": attempt,
                    "has_block": bool(retry_block),
                    "missing_count": missing_info["missing_count"],
                    "refusal": False,
                    "chat_url": retry_report.get("chat_url") if isinstance(retry_report, dict) else None,
                    "reply_excerpt": str(retry_report.get("summary") or "")[:600] if isinstance(retry_report, dict) else "",
                },
            )
            if missing_info["missing_count"] == 0:
                return True, page_patch_map, last_refusal

        missing_info = find_missing_entries(page_batch, {"dedup": {}, "pages": {fpidx: page_patch_map}})
        return missing_info["missing_count"] == 0, page_patch_map, last_refusal

    def _gemlatch_worker() -> None:
        nonlocal cache_hits, translated_pages, extracted_terms_count, saved_glossary_path
        real_send_count_ref = [0]
        active_chat_url_ref: list[Optional[str]] = [None]
        pages_per_batch = max(1, int(batch_pages))
        try:
            while not stop_event.is_set():
                first_item = translate_queue.get()
                if first_item is None:
                    break
                pulled: list[int] = [first_item]
                queue_exhausted = False
                while len(pulled) < pages_per_batch and not stop_event.is_set():
                    try:
                        nxt = translate_queue.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if nxt is None:
                        queue_exhausted = True
                        break
                    pulled.append(nxt)

                if stop_event.is_set():
                    break

                # Separate non-translatable pages first so they don't consume batch slots.
                candidate_pages: list[int] = []
                for pidx in pulled:
                    with project_lock:
                        page = pages[pidx]
                        has_json, regions = _page_has_json_and_regions(page)
                        if not has_json:
                            failed_pages.append({"page": pidx, "reason": "missing_translations_json"})
                            render_queue.put(pidx)
                            continue
                        if not regions:
                            skip_inpaint_pages.add(pidx)
                            render_queue.put(pidx)
                            continue
                        manifest = export_manifest(
                            project,
                            pages_spec=str(pidx),
                            untranslated_only=True,
                            dedup=False,
                            skip_punct=True,
                        )
                    page_entries = (manifest.get("entries") or {}).get("pages") or {}
                    raw_rows = page_entries.get(str(pidx)) or []
                    if not raw_rows:
                        translated_pages += 1
                        render_queue.put(pidx)
                        continue
                    candidate_pages.append(pidx)

                if not candidate_pages:
                    if queue_exhausted:
                        break
                    continue

                # Incremental cache filtering per page.
                page_rows_map: dict[int, list[tuple[int, str]]] = {}
                page_line_counts_map: dict[int, dict[int, int]] = {}
                cached_patches_map: dict[int, dict[int, Any]] = {}
                uncached_pages_map: dict[int, list[tuple[int, str]]] = {}
                uncached_line_counts_map: dict[int, dict[int, int]] = {}
                active_pages: list[int] = []

                for pidx in candidate_pages:
                    with project_lock:
                        manifest = export_manifest(
                            project,
                            pages_spec=str(pidx),
                            untranslated_only=True,
                            dedup=False,
                            skip_punct=True,
                        )
                    raw_rows = ((manifest.get("entries") or {}).get("pages") or {}).get(str(pidx)) or []
                    rows_tuples = [(int(r["id"]), str(r["text"])) for r in raw_rows]
                    lc_map = {int(r["id"]): max(1, int(r.get("lines") or 1)) for r in raw_rows}
                    page_rows_map[pidx] = rows_tuples
                    page_line_counts_map[pidx] = lc_map

                    p_cached: dict[int, Any] = {}
                    p_uncached: list[tuple[int, str]] = []
                    p_ulc: dict[int, int] = {}
                    for rid, src in rows_tuples:
                        p_uncached.append((rid, src))
                        p_ulc[rid] = lc_map[rid]
                    if p_uncached:
                        with project_lock:
                            _hj, _regs = _page_has_json_and_regions(pages[pidx])
                        if _hj and _regs:
                            order = order_regions_for_reading(
                                _regs,
                                image_path=pages[pidx].get("image_path"),
                            )
                            rank = {rid: pos for pos, rid in enumerate(order)}
                            p_uncached.sort(key=lambda item: rank.get(item[0], len(rank) + item[0]))
                            p_ulc = {rid: p_ulc[rid] for rid, _s in p_uncached}
                    cached_patches_map[pidx] = p_cached
                    if not p_uncached:
                        _apply_page_patch(pidx, p_cached)
                        translated_pages += 1
                        render_queue.put(pidx)
                    else:
                        active_pages.append(pidx)
                        uncached_pages_map[pidx] = p_uncached
                        uncached_line_counts_map[pidx] = p_ulc

                if not active_pages:
                    if queue_exhausted:
                        break
                    continue

                gemlatch_patch: dict[str, Any] = {"dedup": {}, "pages": {}}
                batch_refusal = False
                expected_page_regions = [
                    [pidx, rid]
                    for pidx in active_pages
                    for rid, _ in uncached_pages_map[pidx]
                ]
                batch_obj = {
                    "dedup_entries": {},
                    "pages": uncached_pages_map,
                    "dedup_line_counts": None,
                    "page_line_counts": uncached_line_counts_map if use_semantic_lb else None,
                    "expected_dedup_ids": [],
                    "expected_page_regions": expected_page_regions,
                    "region_count": len(expected_page_regions),
                    "tsv": format_compact_tsv(
                        {},
                        uncached_pages_map,
                        page_line_counts=uncached_line_counts_map if use_semantic_lb else None,
                    ),
                }

                real_send_count_ref[0] += 1
                real_send_count = real_send_count_ref[0]
                refresh_interval = max(0, int(prompt_refresh_every))
                include_guidelines = (
                    real_send_count == 1
                    or (refresh_interval > 0 and (real_send_count - 1) % refresh_interval == 0)
                )
                batch_texts = [
                    str(t or "")
                    for rows in uncached_pages_map.values()
                    for _rid, t in rows
                ]
                batch_glossary = session_glossary.match_for_texts(batch_texts)
                continue_chat = (real_send_count > 1) if norm_via == "gemlatch" else False
                api_extra_kwargs: dict[str, Any] = {}
                if norm_via == "api":
                    include_guidelines = True
                    ctx_turns = (
                        build_prev_context_turns(project, min(active_pages), context_size=effective_ctx_size)
                        if effective_ctx_size > 0
                        else []
                    )
                    sys_p, usr_p = build_api_prompts(
                        batch_obj,
                        target_lang=target_lang,
                        prompt_instructions=prompt_instructions,
                        glossary=batch_glossary,
                        batch_index=active_pages[0] + 1,
                        total_batches=total_pages,
                        is_retry=False,
                        line_break_instructions=lb_instructions,
                        multimodal=bool(multimodal),
                        extract_glossary=use_extract_glossary,
                    )
                    task_text = usr_p
                    api_extra_kwargs["_api_system_prompt"] = sys_p
                    api_extra_kwargs["_api_user_prompt"] = usr_p
                    api_extra_kwargs["_api_context_turns"] = ctx_turns or None
                else:
                    task_text = _build_task_prompt(
                        batch_obj,
                        target_lang=target_lang,
                        prompt_instructions=prompt_instructions,
                        glossary=batch_glossary,
                        batch_index=active_pages[0] + 1,
                        total_batches=total_pages,
                        is_retry=False,
                        include_guidelines=include_guidelines,
                        line_break_instructions=lb_instructions,
                        multimodal=bool(multimodal),
                        extract_glossary=use_extract_glossary,
                    )
                    if (not continue_chat) and min(active_pages) > 0 and effective_ctx_size > 0:
                        ctx_turns = build_prev_context_turns(project, min(active_pages), context_size=effective_ctx_size)
                        ctx_block = format_prev_context_block(ctx_turns)
                        if ctx_block:
                            task_text = f"{ctx_block}\n\n{task_text}"
                with tempfile.TemporaryDirectory(prefix=f"mt_mm_b{active_pages[0]}_") as mm_dir:
                    attachments = (
                        _prepare_batch_attachments(
                            project, batch_obj, Path(mm_dir), max_size=multimodal_max_size
                        )
                        if multimodal
                        else []
                    )
                    call_kwargs: dict[str, Any] = {
                        "port": port,
                        "cdp_port": cdp_port,
                        "timeout_sec": gemlatch_timeout_sec,
                        "continue_chat": continue_chat,
                        "mention": mention,
                        "web_model": web_model,
                        "ui_mode": ui_mode,
                        "attach_files": attachments or None,
                        **api_extra_kwargs,
                    }
                    if invoke_fn is _invoke_gemlatch and delete_old_chat and real_send_count == 1 and active_chat_url_ref[0]:
                        call_kwargs["delete_old_chat_url"] = active_chat_url_ref[0]
                    append_gemlatch_log(
                        log_path,
                        {
                            "event": "page_translate_request",
                            "page": active_pages[0],
                            "pages": active_pages,
                            "attempt": 0,
                            "region_count": len(expected_page_regions),
                            "continue_chat": bool(continue_chat),
                            "include_guidelines": bool(include_guidelines),
                            "prompt_chars": len(task_text),
                            "attachments": len(attachments),
                        },
                    )
                    try:
                        report = invoke_fn(binary, task_text, **call_kwargs)
                        if isinstance(report, dict) and report.get("chat_url"):
                            active_chat_url_ref[0] = str(report["chat_url"])
                    except GemlatchError as exc:
                        append_gemlatch_log(
                            log_path,
                            {
                                "event": "page_translate_error",
                                "page": active_pages[0],
                                "pages": active_pages,
                                "attempt": 0,
                                "exit_code": exc.exit_code,
                                "error": exc.error,
                                "message": str(exc)[:500],
                            },
                        )
                        if isinstance(exc.details, dict):
                            rep = exc.details.get("report")
                            if isinstance(rep, dict) and rep.get("chat_url"):
                                active_chat_url_ref[0] = str(rep["chat_url"])
                        if exc.exit_code in _HARD_FATAL_EXIT_CODES or not skip_on_refusal:
                            fatal_error.append(exc)
                            stop_event.set()
                            break
                        batch_refusal = batch_refusal or _is_moderation_refusal(str(exc)) or _is_moderation_refusal(exc.details)
                        report = {"summary": str(exc)}

                if use_extract_glossary:
                    extracted_terms_count += session_glossary.merge_terms(parse_new_terms_block(report))
                block = extract_translation_block(report)
                page_patch = parse_patch_text(block) if block else {"dedup": {}, "pages": {}}
                _merge_patch(gemlatch_patch, page_patch)
                last_refusal = batch_refusal or ((not block) and _is_moderation_refusal(report))
                missing_info = find_missing_entries(batch_obj, gemlatch_patch)
                append_gemlatch_log(
                    log_path,
                    {
                        "event": "page_translate_response",
                        "page": active_pages[0],
                        "pages": active_pages,
                        "attempt": 0,
                        "has_block": bool(block),
                        "missing_count": missing_info["missing_count"],
                        "refusal": last_refusal,
                        "chat_url": report.get("chat_url") if isinstance(report, dict) else None,
                        "reply_excerpt": str(report.get("summary") or "")[:600] if isinstance(report, dict) else "",
                    },
                )

                # Identify pages already 100% translated vs pages needing fallback/retry.
                missing_by_page: dict[int, list[int]] = {p: [] for p in active_pages}
                for pair in missing_info.get("missing_regions") or []:
                    missing_by_page.setdefault(int(pair[0]), []).append(int(pair[1]))

                done_pages = [p for p in active_pages if not missing_by_page.get(p)]
                fallback_pages = [p for p in active_pages if missing_by_page.get(p)]

                for pidx in done_pages:
                    combined_p = dict(cached_patches_map.get(pidx) or {})
                    combined_p.update((gemlatch_patch.get("pages") or {}).get(pidx) or {})
                    _apply_page_patch(pidx, combined_p)
                    translated_pages += 1
                    render_queue.put(pidx)

                if fallback_pages:
                    if len(active_pages) > 1:
                        append_gemlatch_log(
                            log_path,
                            {
                                "event": "batch_fallback_to_single_page",
                                "batch_pages": active_pages,
                                "fallback_pages": fallback_pages,
                                "refusal": last_refusal,
                            },
                        )
                        print(
                            f"[pipeline] batch {active_pages} degraded to single-page retry for {fallback_pages}",
                            file=sys.stderr,
                        )
                        for fpidx in fallback_pages:
                            if stop_event.is_set():
                                break
                            existing_p: dict[int, Any] = {}
                            existing_p.update(cached_patches_map.get(fpidx) or {})
                            existing_p.update((gemlatch_patch.get("pages") or {}).get(fpidx) or {})
                            ok_page, final_p, page_refusal = _translate_single_page_fallback(
                                fpidx,
                                uncached_pages_map[fpidx],
                                uncached_line_counts_map[fpidx],
                                existing_p,
                                active_chat_url_ref,
                                real_send_count_ref,
                            )
                            if stop_event.is_set():
                                break
                            if any(final_p.values()):
                                _apply_page_patch(fpidx, final_p)
                            if not ok_page and skip_on_refusal and not (gemlatch_patch.get("pages") or {}).get(fpidx) and not any(
                                str((v or {}).get("translation") or "").strip() for v in final_p.values()
                            ):
                                reason = "moderation_refusal" if page_refusal or last_refusal else "no_translation_returned"
                                skipped_pages.append({"page": fpidx, "reason": reason})
                                print(
                                    f"[pipeline] page {fpidx + 1}/{total_pages} skipped (refusal/no_translation)",
                                    file=sys.stderr,
                                )
                                append_gemlatch_log(
                                    log_path,
                                    {"event": "page_skipped", "page": fpidx, "reason": reason},
                                )
                                continue
                            translated_pages += 1
                            render_queue.put(fpidx)
                    else:
                        fpidx = fallback_pages[0]
                        retry_round = 0
                        while missing_info["missing_count"] > 0 and retry_round < max(0, int(max_retries)):
                            retry_round += 1
                            subset_batch = _build_subset_batch(batch_obj, missing_info)
                            subset_texts = [
                                str(t or "")
                                for rows in (subset_batch.get("pages") or {}).values()
                                for _rid, t in rows
                            ]
                            retry_glossary = session_glossary.match_for_texts(subset_texts)
                            retry_extra_kwargs: dict[str, Any] = {}
                            if norm_via == "api":
                                retry_sys_p, retry_usr_p = build_api_prompts(
                                    subset_batch,
                                    target_lang=target_lang,
                                    prompt_instructions=prompt_instructions,
                                    glossary=retry_glossary,
                                    batch_index=fpidx + 1,
                                    total_batches=total_pages,
                                    is_retry=True,
                                    line_break_instructions=lb_instructions,
                                    multimodal=False,
                                    extract_glossary=use_extract_glossary,
                                )
                                retry_task = retry_usr_p
                                retry_extra_kwargs["_api_system_prompt"] = retry_sys_p
                                retry_extra_kwargs["_api_user_prompt"] = retry_usr_p
                                if fpidx > 0 and effective_ctx_size > 0:
                                    retry_extra_kwargs["_api_context_turns"] = build_prev_context_turns(
                                        project, fpidx, context_size=effective_ctx_size
                                    )
                            else:
                                retry_task = _build_task_prompt(
                                    subset_batch,
                                    target_lang=target_lang,
                                    prompt_instructions=prompt_instructions,
                                    glossary=retry_glossary,
                                    batch_index=fpidx + 1,
                                    total_batches=total_pages,
                                    is_retry=True,
                                    include_guidelines=True,
                                    line_break_instructions=lb_instructions,
                                    multimodal=False,
                                    extract_glossary=use_extract_glossary,
                                )
                                if fpidx > 0 and effective_ctx_size > 0:
                                    retry_ctx_turns = build_prev_context_turns(
                                        project, fpidx, context_size=effective_ctx_size
                                    )
                                    retry_ctx_block = format_prev_context_block(retry_ctx_turns)
                                    if retry_ctx_block:
                                        retry_task = f"{retry_ctx_block}\n\n{retry_task}"
                            real_send_count_ref[0] += 1
                            retry_kwargs = {
                                "port": port,
                                "cdp_port": cdp_port,
                                "timeout_sec": gemlatch_timeout_sec,
                                "continue_chat": False,
                                "mention": mention,
                                "web_model": web_model,
                                "ui_mode": ui_mode,
                                "attach_files": None,
                                **retry_extra_kwargs,
                            }
                            if invoke_fn is _invoke_gemlatch and delete_old_chat and active_chat_url_ref[0]:
                                retry_kwargs["delete_old_chat_url"] = active_chat_url_ref[0]
                            append_gemlatch_log(
                                log_path,
                                {
                                    "event": "page_translate_request",
                                    "page": fpidx,
                                    "attempt": retry_round,
                                    "region_count": subset_batch.get("region_count", 0),
                                    "continue_chat": False,
                                    "include_guidelines": True,
                                    "prompt_chars": len(retry_task),
                                    "delete_old_chat_url": retry_kwargs.get("delete_old_chat_url"),
                                },
                            )
                            try:
                                retry_report = invoke_fn(binary, retry_task, **retry_kwargs)
                                if isinstance(retry_report, dict) and retry_report.get("chat_url"):
                                    active_chat_url_ref[0] = str(retry_report["chat_url"])
                            except GemlatchError as exc:
                                append_gemlatch_log(
                                    log_path,
                                    {
                                        "event": "page_translate_error",
                                        "page": fpidx,
                                        "attempt": retry_round,
                                        "exit_code": exc.exit_code,
                                        "error": exc.error,
                                        "message": str(exc)[:500],
                                    },
                                )
                                if isinstance(exc.details, dict):
                                    rep = exc.details.get("report")
                                    if isinstance(rep, dict) and rep.get("chat_url"):
                                        active_chat_url_ref[0] = str(rep["chat_url"])
                                if exc.exit_code in _HARD_FATAL_EXIT_CODES or not skip_on_refusal:
                                    fatal_error.append(exc)
                                    stop_event.set()
                                    break
                                last_refusal = last_refusal or _is_moderation_refusal(str(exc)) or _is_moderation_refusal(exc.details)
                                continue
                            if use_extract_glossary:
                                extracted_terms_count += session_glossary.merge_terms(parse_new_terms_block(retry_report))
                            retry_block = extract_translation_block(retry_report)
                            retry_refusal = (not retry_block) and _is_moderation_refusal(retry_report)
                            if retry_refusal:
                                last_refusal = True
                                append_gemlatch_log(
                                    log_path,
                                    {
                                        "event": "page_translate_response",
                                        "page": fpidx,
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
                            _merge_patch(gemlatch_patch, retry_patch)
                            missing_info = find_missing_entries(batch_obj, gemlatch_patch)
                            append_gemlatch_log(
                                log_path,
                                {
                                    "event": "page_translate_response",
                                    "page": fpidx,
                                    "attempt": retry_round,
                                    "has_block": bool(retry_block),
                                    "missing_count": missing_info["missing_count"],
                                    "refusal": False,
                                    "chat_url": retry_report.get("chat_url") if isinstance(retry_report, dict) else None,
                                    "reply_excerpt": str(retry_report.get("summary") or "")[:600] if isinstance(retry_report, dict) else "",
                                },
                            )

                        if stop_event.is_set():
                            break

                        combined_p = dict(cached_patches_map.get(fpidx) or {})
                        combined_p.update((gemlatch_patch.get("pages") or {}).get(fpidx) or {})
                        _apply_page_patch(fpidx, combined_p)

                        if (
                            skip_on_refusal
                            and missing_info["missing_count"] == len(uncached_pages_map[fpidx])
                            and not (gemlatch_patch.get("pages") or {}).get(fpidx)
                        ):
                            reason = "moderation_refusal" if last_refusal else "no_translation_returned"
                            skipped_pages.append({"page": fpidx, "reason": reason})
                            print(
                                f"[pipeline] page {fpidx + 1}/{total_pages} skipped (refusal/no_translation)",
                                file=sys.stderr,
                            )
                            append_gemlatch_log(
                                log_path,
                                {"event": "page_skipped", "page": fpidx, "reason": reason},
                            )
                            continue
                        translated_pages += 1
                        render_queue.put(fpidx)

                if queue_exhausted:
                    break
        except BaseException as exc:
            fatal_error.append(exc)
            stop_event.set()
        finally:
            if save_glossary and session_glossary.count() > 0:
                default_name = save_glossary_name or str(project.get("name") or "session_glossary")
                try:
                    saved_p = session_glossary.save_to(default_name, repo_root=repo_root)
                    saved_glossary_path = str(saved_p)
                except Exception:
                    saved_glossary_path = ""
            session_glossary.clear()
            if delete_old_chat and active_chat_url_ref[0] and invoke_fn is _invoke_gemlatch:
                deleted_final = _delete_cdp_gemini_chat(cdp_port, active_chat_url_ref[0])
                append_gemlatch_log(
                    log_path,
                    {
                        "event": "final_chat_cleanup",
                        "chat_url": active_chat_url_ref[0],
                        "deleted": deleted_final,
                    },
                )
            render_queue.put(None)

    def _do_render_page(worker: Any, pidx: int) -> None:
        nonlocal rendered_pages
        with project_lock:
            img_path = str(pages[pidx]["image_path"])
            has_json, regions = _page_has_json_and_regions(pages[pidx])
        inpaint_failed = False
        if inpaint and has_json and regions and pidx not in skip_inpaint_pages:
            inp_res = worker.run_stage(
                "inpaint",
                [img_path],
                config_overrides=merged_cfg,
                overwrite=overwrite,
                timeout_sec=timeout_sec,
            )
            items = inp_res.get("items") or []
            if items and items[0].get("inpainted_path"):
                with project_lock:
                    pages[pidx]["inpainted_path"] = items[0]["inpainted_path"]
            if not inp_res.get("ok"):
                inpaint_failed = True
                reason = inp_res.get("error") or "inpaint_failed"
                failed_pages.append({"page": pidx, "stage": "inpaint", "reason": reason})
                append_gemlatch_log(
                    log_path,
                    {"event": "page_inpaint_failed", "page": pidx, "reason": reason},
                )
        if no_render:
            return
        rnd_res = worker.run_stage(
            "render",
            [img_path],
            config_overrides=merged_cfg,
            output_dir=output_dir,
            save_to_chinese_dir=effective_chinese,
            overwrite=overwrite,
            output_format=effective_format,
            timeout_sec=timeout_sec,
        )
        items = rnd_res.get("items") or []
        out_p = items[0].get("output_path") if items else None
        if not out_p:
            expected = _expected_render_output_path(
                img_path, preset_cfg, output_dir, effective_chinese, effective_format
            )
            out_p = str(expected) if expected.is_file() else None
        if not rnd_res.get("ok") and out_p is None:
            reason = rnd_res.get("error") or "render_failed"
            if not inpaint_failed:
                failed_pages.append({"page": pidx, "stage": "render", "reason": reason})
            append_gemlatch_log(
                log_path,
                {"event": "page_render_failed", "page": pidx, "reason": reason},
            )
            return
        if out_p:
            with project_lock:
                pages[pidx]["output_path"] = out_p
            rendered_paths.append(out_p)
        rendered_pages += 1
        print(f"[pipeline] page {pidx + 1}/{total_pages} rendered -> {out_p or 'ok'}", file=sys.stderr)
        append_gemlatch_log(log_path, {"event": "page_render", "page": pidx, "output_path": out_p})

    def _do_extract_page(worker: Any, pidx: int) -> None:
        nonlocal extracted_pages
        with project_lock:
            img_path = str(pages[pidx]["image_path"])
        ext_res = worker.run_stage(
            "extract",
            [img_path],
            config_overrides=merged_cfg,
            overwrite=overwrite,
            timeout_sec=timeout_sec,
        )
        items = ext_res.get("items") or []
        with project_lock:
            if items and items[0].get("json_path"):
                pages[pidx]["json_path"] = items[0]["json_path"]
            has_json, regs = _page_has_json_and_regions(pages[pidx])
            if not ext_res.get("ok") and not has_json:
                reason = ext_res.get("error") or "extract_failed"
                failed_pages.append({"page": pidx, "stage": "extract", "reason": reason})
                append_gemlatch_log(
                    log_path,
                    {"event": "page_extract_failed", "page": pidx, "reason": reason},
                )
                return
            if not regs:
                skip_inpaint_pages.add(pidx)
        extracted_pages += 1
        append_gemlatch_log(log_path, {"event": "page_extract", "page": pidx, "regions": len(regs)})
        translate_queue.put(pidx)

    translator_thread = threading.Thread(target=_gemlatch_worker, daemon=True)
    translator_thread.start()

    extract_iter = iter(to_extract)
    translator_done = False

    try:
        with worker_cls() as worker:
            if hasattr(worker, "_log_file") and worker._log_file:
                worker_log_file = str(worker._log_file)
            # First-frame zero-latency start: extract page 0 immediately so GemLatch starts right away.
            first_pidx = next(extract_iter, None)
            if first_pidx is not None and not stop_event.is_set():
                _do_extract_page(worker, first_pidx)

            while not translator_done:
                if stop_event.is_set():
                    break
                try:
                    r_item = render_queue.get(timeout=0.05)
                    if r_item is None:
                        translator_done = True
                        break
                    _do_render_page(worker, r_item)
                    continue
                except queue.Empty:
                    pass

                next_pidx = next(extract_iter, None)
                if next_pidx is not None:
                    _do_extract_page(worker, next_pidx)
                else:
                    # Signal translator no more pages will be extracted.
                    translate_queue.put(None)
                    while not translator_done:
                        if stop_event.is_set():
                            break
                        r_item = render_queue.get()
                        if r_item is None:
                            translator_done = True
                            break
                        _do_render_page(worker, r_item)
    finally:
        stop_event.set()
        translate_queue.put(None)

    translator_thread.join(timeout=5.0)

    if fatal_error:
        exc = fatal_error[0]
        if isinstance(exc, GemlatchError):
            raise exc
        raise RuntimeError(str(exc)) from exc

    with project_lock:
        refresh_project_pages(project)
        qa_report = audit_project_translations(project, target_lang=target_lang, page_indices=selected_indices)

    append_gemlatch_log(
        log_path,
        {
            "event": "qa_audit",
            "ok": qa_report.get("ok"),
            "total_issues": qa_report.get("total_issues", 0),
            "empty_count": qa_report.get("empty_count", 0),
            "residual_kana_count": qa_report.get("residual_kana_count", 0),
        },
    )

    append_gemlatch_log(
        log_path,
        {
            "event": "session_end",
            "extracted_pages": extracted_pages,
            "translated_pages": translated_pages,
            "rendered_pages": rendered_pages,
            "cache_hits": cache_hits,
            "skipped_pages": len(skipped_pages),
            "failed_pages": len(failed_pages),
            "extracted_terms_count": extracted_terms_count,
            "saved_glossary_path": saved_glossary_path,
            "worker_log_file": worker_log_file,
        },
    )

    translate_stage_key = "translate_api" if norm_via == "api" else "translate_gemlatch"
    return {
        "ok": len(failed_pages) == 0,
        "via": norm_via,
        "concurrent": True,
        "extracted_pages": extracted_pages,
        "translated_pages": translated_pages,
        "rendered_pages": rendered_pages,
        "cache_hits": cache_hits,
        "skipped_pages": skipped_pages,
        "failed_pages": failed_pages,
        "extracted_terms_count": extracted_terms_count,
        "saved_glossary_path": saved_glossary_path,
        "rendered_paths": rendered_paths,
        "log_file": str(log_path) if log_path else "",
        "worker_log_file": worker_log_file,
        "qa_report": qa_report,
        "stages": {
            "extract": {"ok": True, "processed": extracted_pages},
            translate_stage_key: {
                "ok": True,
                "translated_pages": translated_pages,
                "cache_hits": cache_hits,
                "skipped_pages": skipped_pages,
            },
            "render": {"ok": True, "processed": rendered_pages, "outputs": rendered_paths},
        },
    }


def run_pipeline(
    project: dict[str, Any],
    *,
    via: str = "gemlatch",
    target_lang: str = "CHS",
    prompt_file: Optional[str] = None,
    translate_cmd: Optional[str] = None,
    batch_regions: int = 150,
    preset: str = "chinese_png",
    output_dir: Optional[str] = None,
    inpaint: bool = False,
    no_render: bool = False,
    pages_spec: Optional[str] = None,
    cdp_port: int = 9333,
    port: int = 3006,
    mention: str = "Gemlatch",
    web_model: Optional[str] = None,
    ui_mode: Optional[str] = None,
    gemlatch_bin: Optional[str] = None,
    max_retries: int = 3,
    timeout_sec: int = 3600,
    gemlatch_timeout_sec: int = 600,
    overwrite: bool = True,
    prompt_refresh_every: int = 30,
    skip_on_refusal: bool = True,
    semantic_linebreak: Optional[bool] = None,
    multimodal: bool = False,
    multimodal_max_size: int = 1280,
    delete_old_chat: bool = True,
    batch_pages: int = 5,
    glossary_file: Optional[str] = None,
    extract_glossary: Optional[bool] = None,
    save_glossary: bool = False,
    save_glossary_name: Optional[str] = None,
    concurrent: bool = True,
    daemon_idle_timeout: int = 600,
    api_provider: Optional[str] = None,
    api_model: Optional[str] = None,
    api_base: Optional[str] = None,
    context_size: Optional[int] = None,
) -> dict[str, Any]:
    """Execute end-to-end extraction, translation, optional inpainting, and rendering."""
    mode = str(via or "gemlatch").strip().lower()
    if mode not in {"gemlatch", "agent", "api", "cmd", "builtin"}:
        raise ValueError(
            f"Unsupported pipeline translation mode '{via}'. Expected gemlatch, agent, api, cmd, or builtin."
        )

    if mode == "agent":
        from cli_anything.manga_translator.core.agent_translator import start_agent_session

        return start_agent_session(
            project,
            target_lang=target_lang,
            prompt_file=prompt_file,
            batch_pages=batch_pages,
            preset=preset,
            output_dir=output_dir,
            inpaint=inpaint,
            no_render=no_render,
            pages_spec=pages_spec,
            timeout_sec=timeout_sec,
            overwrite=overwrite,
            semantic_linebreak=semantic_linebreak,
            multimodal=multimodal,
            multimodal_max_size=multimodal_max_size,
            glossary_file=glossary_file,
            extract_glossary=extract_glossary,
            save_glossary=save_glossary,
            save_glossary_name=save_glossary_name,
            concurrent=concurrent,
            daemon_idle_timeout=daemon_idle_timeout,
            context_size=context_size,
        )

    if mode in {"gemlatch", "api"} and concurrent:
        return run_concurrent_pipeline(
            project,
            target_lang=target_lang,
            prompt_file=prompt_file,
            batch_regions=batch_regions,
            preset=preset,
            output_dir=output_dir,
            inpaint=inpaint,
            no_render=no_render,
            pages_spec=pages_spec,
            cdp_port=cdp_port,
            port=port,
            mention=mention,
            web_model=web_model,
            ui_mode=ui_mode,
            gemlatch_bin=gemlatch_bin,
            max_retries=max_retries,
            timeout_sec=timeout_sec,
            gemlatch_timeout_sec=gemlatch_timeout_sec,
            overwrite=overwrite,
            prompt_refresh_every=prompt_refresh_every,
            skip_on_refusal=skip_on_refusal,
            semantic_linebreak=semantic_linebreak,
            multimodal=multimodal,
            multimodal_max_size=multimodal_max_size,
            delete_old_chat=delete_old_chat,
            batch_pages=batch_pages,
            glossary_file=glossary_file,
            extract_glossary=extract_glossary,
            save_glossary=save_glossary,
            save_glossary_name=save_glossary_name,
            via=mode,
            api_provider=api_provider,
            api_model=api_model,
            api_base=api_base,
            context_size=context_size,
        )

    summary: dict[str, Any] = {"ok": True, "via": mode, "stages": {}}

    if mode == "builtin":
        indices, image_paths = _select_image_paths(project, pages_spec)
        if no_render:
            ext_res = run_extract(project, pages_spec=pages_spec, overwrite=overwrite, timeout_sec=timeout_sec)
            summary["stages"]["extract"] = ext_res
            if inpaint:
                inp_res = run_inpaint(project, pages_spec=pages_spec, overwrite=overwrite, timeout_sec=timeout_sec)
                summary["stages"]["inpaint"] = inp_res
                summary["ok"] = bool(ext_res.get("ok")) and bool(inp_res.get("ok"))
            else:
                summary["ok"] = bool(ext_res.get("ok"))
            return summary
        if inpaint:
            inp_res = run_inpaint(project, pages_spec=pages_spec, overwrite=overwrite, timeout_sec=timeout_sec)
            summary["stages"]["inpaint"] = inp_res
        preset_cfg = EXPORT_PRESETS.get(preset, EXPORT_PRESETS["chinese_png"])
        effective_chinese = False if output_dir else preset_cfg["save_to_chinese_dir"]
        overrides = deep_merge_dict(
            project.get("config_overrides") or {},
            {"translator": {"target_lang": target_lang}},
        )
        bt_res = run_backend_stage(
            "translate_builtin",
            image_paths,
            config_overrides=overrides,
            output_dir=output_dir,
            save_to_chinese_dir=effective_chinese,
            overwrite=overwrite,
            output_format=preset_cfg["output_format"],
            timeout_sec=timeout_sec,
        )
        _sync_stage_items_into_project(project, indices, bt_res)
        summary["stages"]["translate_builtin"] = bt_res
        summary["ok"] = bool(bt_res.get("ok"))
        return summary

    ext_res = run_extract(project, pages_spec=pages_spec, overwrite=overwrite, timeout_sec=timeout_sec)
    summary["stages"]["extract"] = ext_res
    if not ext_res.get("ok"):
        summary["ok"] = False
        return summary

    manifest = export_manifest(project, pages_spec=pages_spec, untranslated_only=True, dedup=True, skip_punct=True)
    summary["stages"]["export_manifest"] = {
        "total_candidates": manifest["total_candidates"],
        "dedup_count": manifest["dedup_count"],
        "punct_skipped": manifest["punct_skipped"],
    }

    if mode == "cmd":
        if not translate_cmd:
            first_page_dir = Path(project["pages"][0]["image_path"]).parent if project.get("pages") else Path.cwd()
            tsv_path = first_page_dir / "manga_translator_work" / "cli_manifest.tsv"
            tsv_path.parent.mkdir(parents=True, exist_ok=True)
            tsv_path.write_text(manifest["tsv"], encoding="utf-8")
            summary["stages"]["cmd_handoff"] = {
                "tsv_path": str(tsv_path),
                "next_step": f"Translate {tsv_path} and apply with: text apply <translated.tsv>",
            }
            summary["tsv"] = manifest["tsv"]
            return summary

        if manifest["tsv"].strip():
            try:
                proc = subprocess.run(
                    translate_cmd,
                    input=manifest["tsv"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    shell=True,
                    timeout=timeout_sec,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                summary["ok"] = False
                summary["stages"]["translate_cmd"] = {
                    "ok": False,
                    "command": translate_cmd,
                    "error": str(exc),
                }
                return summary
            if proc.returncode != 0:
                summary["ok"] = False
                summary["stages"]["translate_cmd"] = {
                    "ok": False,
                    "command": translate_cmd,
                    "returncode": proc.returncode,
                    "stderr": proc.stderr.strip()[:1000],
                }
                return summary
            cmd_patch = parse_patch_text(proc.stdout)
            summary["stages"]["translate_cmd"] = {
                "ok": True,
                "command": translate_cmd,
                "dedup_entries": len(cmd_patch["dedup"]),
                "pages": len(cmd_patch["pages"]),
            }
        else:
            cmd_patch = {"dedup": {}, "pages": {}}
            summary["stages"]["translate_cmd"] = {
                "ok": True,
                "command": translate_cmd,
                "skipped_empty": True,
            }

        apply_res = apply_translations(project, cmd_patch, keep_original_txt=False)
        summary["stages"]["apply"] = apply_res
    elif mode == "api":
        from cli_anything.manga_translator.core.api_translator import translate_via_api

        trans_res = translate_via_api(
            project,
            manifest,
            target_lang=target_lang,
            prompt_file=prompt_file,
            batch_regions=batch_regions,
            batch_pages=batch_pages,
            max_retries=max_retries,
            timeout_sec=gemlatch_timeout_sec,
            skip_on_refusal=skip_on_refusal,
            semantic_linebreak=semantic_linebreak,
            multimodal=multimodal,
            multimodal_max_size=multimodal_max_size,
            glossary_file=glossary_file,
            extract_glossary=extract_glossary,
            save_glossary=save_glossary,
            save_glossary_name=save_glossary_name,
            api_provider=api_provider,
            api_model=api_model,
            api_base=api_base,
            context_size=context_size,
        )
        summary["stages"]["translate_api"] = {
            "provider": trans_res["provider"],
            "model": trans_res["model"],
            "batches": trans_res["batches"],
            "translated_dedup": trans_res["translated_dedup"],
            "translated_regions": trans_res["translated_regions"],
            "missing": trans_res["missing"],
            "skipped_batches": trans_res.get("skipped_batches", []),
            "extracted_terms_count": trans_res.get("extracted_terms_count", 0),
            "saved_glossary_path": trans_res.get("saved_glossary_path", ""),
            "log_file": trans_res.get("log_file", ""),
        }
        summary["log_file"] = trans_res.get("log_file", "")

        apply_res = apply_translations(project, trans_res["patch"], keep_original_txt=False, postprocess=True)
        summary["stages"]["apply"] = apply_res
    else:
        trans_res = translate_via_gemlatch(
            project,
            manifest,
            target_lang=target_lang,
            prompt_file=prompt_file,
            batch_regions=batch_regions,
            cdp_port=cdp_port,
            port=port,
            mention=mention,
            web_model=web_model,
            ui_mode=ui_mode,
            timeout_sec=gemlatch_timeout_sec,
            max_retries=max_retries,
            gemlatch_bin=gemlatch_bin,
            prompt_refresh_every=prompt_refresh_every,
            semantic_linebreak=semantic_linebreak,
            multimodal=multimodal,
            skip_on_refusal=skip_on_refusal,
            multimodal_max_size=multimodal_max_size,
            delete_old_chat=delete_old_chat,
            batch_pages=batch_pages,
            glossary_file=glossary_file,
            extract_glossary=extract_glossary,
            save_glossary=save_glossary,
            save_glossary_name=save_glossary_name,
            context_size=context_size,
        )
        summary["stages"]["translate_gemlatch"] = {
            "batches": trans_res["batches"],
            "translated_dedup": trans_res["translated_dedup"],
            "translated_regions": trans_res["translated_regions"],
            "missing": trans_res["missing"],
            "skipped_batches": trans_res.get("skipped_batches", []),
            "extracted_terms_count": trans_res.get("extracted_terms_count", 0),
            "saved_glossary_path": trans_res.get("saved_glossary_path", ""),
            "log_file": trans_res.get("log_file", ""),
        }
        summary["log_file"] = trans_res.get("log_file", "")

        apply_res = apply_translations(project, trans_res["patch"], keep_original_txt=False)
        summary["stages"]["apply"] = apply_res

    qa_page_indices = parse_pages_spec(pages_spec, len(project.get("pages") or [])) if pages_spec else None
    qa_report = audit_project_translations(project, target_lang=target_lang, page_indices=qa_page_indices)
    summary["qa_report"] = qa_report
    log_file_str = summary.get("log_file") or ""
    if log_file_str:
        append_gemlatch_log(
            Path(log_file_str),
            {
                "event": "qa_audit",
                "ok": qa_report.get("ok"),
                "total_issues": qa_report.get("total_issues", 0),
                "empty_count": qa_report.get("empty_count", 0),
                "residual_kana_count": qa_report.get("residual_kana_count", 0),
            },
        )

    if inpaint:
        inp_res = run_inpaint(project, pages_spec=pages_spec, overwrite=overwrite, timeout_sec=timeout_sec)
        summary["stages"]["inpaint"] = inp_res
        if not inp_res.get("ok"):
            summary["ok"] = False
            return summary

    if not no_render:
        rnd_res = render(
            project,
            preset=preset,
            output_dir=output_dir,
            pages_spec=pages_spec,
            overwrite=overwrite,
            timeout_sec=timeout_sec,
        )
        summary["stages"]["render"] = rnd_res
        summary["ok"] = bool(rnd_res.get("ok"))

    return summary
