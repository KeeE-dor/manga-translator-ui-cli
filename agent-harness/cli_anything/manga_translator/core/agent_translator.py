"""Stateful batch-by-batch Agent self-translation engine (no GemLatch required)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Optional

from cli_anything.manga_translator.core.agent_daemon import (
    connect_daemon,
    get_agent_daemon_path,
    start_daemon,
    stop_daemon,
)
from cli_anything.manga_translator.core.gemlatch_translator import (
    _load_semantic_linebreak_config,
    _prepare_batch_attachments,
    append_gemlatch_log,
    create_gemlatch_log_path,
    extract_translation_block,
    find_missing_entries,
    load_prompt_instructions,
    resolve_default_prompt_file,
)
from cli_anything.manga_translator.core.glossary import (
    NEW_TERMS_END_MARKER,
    NEW_TERMS_START_MARKER,
    SessionGlossary,
    load_extract_glossary_default,
    parse_new_terms_block,
)
from cli_anything.manga_translator.core.manifest import (
    apply_translations,
    build_prev_context_turns,
    export_manifest,
    format_compact_tsv,
    format_prev_context_block,
    get_work_json_path,
    load_context_size_default,
    parse_patch_text,
)
from cli_anything.manga_translator.core.project import parse_pages_spec, refresh_project_pages
from cli_anything.manga_translator.utils.manga_backend import find_repo_root

AGENT_SESSION_FILENAME = "agent_session.json"
AGENT_BATCHES_DIRNAME = "agent_batches"
MIN_CACHE_TEXT_LEN = 12


def _project_work_dir(project: dict[str, Any]) -> Path:
    pages = project.get("pages") or []
    if pages and pages[0].get("image_path"):
        return Path(pages[0]["image_path"]).expanduser().resolve().parent / "manga_translator_work"
    proj_path = project.get("project_path")
    if proj_path:
        return Path(proj_path).expanduser().resolve().parent
    return Path.cwd() / "manga_translator_work"


def get_agent_session_path(project: dict[str, Any]) -> Path:
    return _project_work_dir(project) / AGENT_SESSION_FILENAME


def _get_batches_dir(project: dict[str, Any]) -> Path:
    return _project_work_dir(project) / AGENT_BATCHES_DIRNAME


def _save_session(session_path: Path, state: dict[str, Any]) -> None:
    session_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = session_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(session_path)


def _load_session(project: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    session_path = get_agent_session_path(project)
    if not session_path.is_file():
        raise FileNotFoundError(
            f"No active Agent self-translation session found at {session_path}. "
            "Start one with: pipeline run <dir> --self-translate"
        )
    data = json.loads(session_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Corrupted Agent session file: {session_path}")
    return session_path, data


def _cleanup_session_files(project: dict[str, Any]) -> None:
    session_path = get_agent_session_path(project)
    if session_path.is_file():
        try:
            session_path.unlink()
        except OSError:
            pass
    batches_dir = _get_batches_dir(project)
    if batches_dir.is_dir():
        shutil.rmtree(batches_dir, ignore_errors=True)


def _default_glossary_name(project: dict[str, Any], save_glossary_name: Optional[str]) -> str:
    if save_glossary_name and str(save_glossary_name).strip():
        return str(save_glossary_name).strip()
    pages = project.get("pages") or []
    if pages and pages[0].get("image_path"):
        parent_name = Path(pages[0]["image_path"]).expanduser().resolve().parent.name
        if parent_name:
            return parent_name
    return str(project.get("name") or "auto_glossary").strip() or "auto_glossary"


def _page_has_json(page: dict[str, Any]) -> bool:
    img_path = str(page.get("image_path") or "")
    json_path = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(img_path)
    return json_path.is_file()


def _resolve_daemon_client(project: dict[str, Any], daemon_client: Optional[Any] = None) -> Optional[Any]:
    if daemon_client is not None:
        return daemon_client
    return connect_daemon(_project_work_dir(project))


def _safe_daemon_status(client: Optional[Any]) -> Optional[dict[str, Any]]:
    if client is None:
        return None
    try:
        return client.status()
    except Exception:
        return None


def _page_has_untranslated_rows(project: dict[str, Any], pidx: int) -> bool:
    manifest = export_manifest(
        project,
        pages_spec=str(pidx),
        untranslated_only=True,
        dedup=False,
        skip_punct=True,
    )
    raw_rows = ((manifest.get("entries") or {}).get("pages") or {}).get(str(pidx)) or []
    return bool(raw_rows)


def _find_next_untranslated_batch(
    project: dict[str, Any],
    state: dict[str, Any],
    start_idx: int,
    *,
    daemon_client: Optional[Any] = None,
    timeout_sec: int = 3600,
) -> tuple[Optional[int], list[int]]:
    batches: list[list[int]] = state.get("batches") or []
    completed: list[int] = state.setdefault("completed_pages", [])
    pages = project.get("pages") or []
    concurrent = bool(state.get("concurrent", False))
    client = _resolve_daemon_client(project, daemon_client) if concurrent else None

    for bidx in range(start_idx, len(batches)):
        batch_pages = list(batches[bidx])
        if concurrent and client is not None:
            try:
                client.wait_extract(batch_pages, timeout_sec=float(timeout_sec))
            except Exception:
                missing_extract = [p for p in batch_pages if p < len(pages) and not _page_has_json(pages[p])]
                if missing_extract:
                    from cli_anything.manga_translator.core.export import run_extract

                    run_extract(
                        project,
                        pages_spec=",".join(str(i) for i in missing_extract),
                        overwrite=bool(state.get("overwrite", True)),
                        timeout_sec=int(timeout_sec),
                    )
        else:
            missing_extract = [p for p in batch_pages if p < len(pages) and not _page_has_json(pages[p])]
            if missing_extract:
                from cli_anything.manga_translator.core.export import run_extract

                run_extract(
                    project,
                    pages_spec=",".join(str(i) for i in missing_extract),
                    overwrite=bool(state.get("overwrite", True)),
                    timeout_sec=int(timeout_sec),
                )

        needs_translation: list[int] = []
        skipped_translated: list[int] = []
        for pidx in batch_pages:
            if _page_has_untranslated_rows(project, pidx):
                needs_translation.append(pidx)
            else:
                if pidx not in completed:
                    completed.append(pidx)
                skipped_translated.append(pidx)

        if skipped_translated and concurrent and client is not None and (state.get("inpaint") or not state.get("no_render")):
            already_enqueued = state.setdefault("enqueued_render_pages", [])
            to_render = [p for p in skipped_translated if p not in already_enqueued]
            if to_render:
                try:
                    client.enqueue_render(
                        to_render,
                        inpaint=bool(state.get("inpaint", True)),
                        no_render=bool(state.get("no_render", False)),
                        preset=str(state.get("preset") or "chinese_png"),
                        output_dir=state.get("output_dir"),
                        overwrite=bool(state.get("overwrite", True)),
                    )
                    already_enqueued.extend(to_render)
                except Exception:
                    pass

        if needs_translation:
            return bidx, needs_translation

    return None, []


def _seed_cache_from_project(project: dict[str, Any]) -> dict[str, str]:
    cache: dict[str, str] = {}
    for page in project.get("pages") or []:
        img_path = str(page.get("image_path") or "")
        json_path = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(img_path)
        if not json_path.is_file():
            continue
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not data:
                continue
            entry = next(iter(data.values()))
            regs = entry.get("regions", []) if isinstance(entry, dict) else (entry if isinstance(entry, list) else [])
            for reg in regs:
                if isinstance(reg, dict):
                    src = str(reg.get("text") or "").strip()
                    tr = str(reg.get("translation") or "").strip()
                    if src and tr:
                        cache.setdefault(src, tr)
        except Exception:
            continue
    return cache


def _build_batch_descriptor(
    project: dict[str, Any],
    state: dict[str, Any],
    batch_idx: int,
    *,
    retry_missing_info: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Generate source TSV (and optional resized images) for ``batch_idx`` (0-based)."""
    batches: list[list[int]] = state["batches"]
    page_indices = batches[batch_idx]
    use_semantic_lb = bool(state.get("semantic_linebreak", False))
    cache: dict[str, str] = state.setdefault("translation_cache", {})

    page_rows: dict[int, list[tuple[int, str]]] = {}
    page_line_counts: dict[int, dict[int, int]] = {}
    cached_patch: dict[int, dict[int, dict[str, str]]] = {}
    cache_hits = 0

    missing_pair_set: Optional[set[tuple[int, int]]] = None
    if retry_missing_info is not None:
        missing_pair_set = {
            (int(p[0]), int(p[1])) for p in (retry_missing_info.get("missing_regions") or [])
        }

    for pidx in page_indices:
        manifest = export_manifest(
            project,
            pages_spec=str(pidx),
            untranslated_only=True,
            dedup=False,
            skip_punct=True,
        )
        raw_rows = ((manifest.get("entries") or {}).get("pages") or {}).get(str(pidx)) or []
        uncached: list[tuple[int, str]] = []
        lc_map: dict[int, int] = {}
        for row in raw_rows:
            rid = int(row["id"])
            src = str(row["text"])
            if missing_pair_set is not None and (pidx, rid) not in missing_pair_set:
                continue
            uncached.append((rid, src))
            lc_map[rid] = max(1, int(row.get("lines") or 1))
        if uncached:
            page_rows[pidx] = uncached
            page_line_counts[pidx] = lc_map

    state["current_cached_patch"] = {str(k): v for k, v in cached_patch.items()}
    state["cache_hits"] = int(state.get("cache_hits") or 0) + cache_hits

    tsv_text = format_compact_tsv(
        {},
        page_rows,
        page_line_counts=page_line_counts if use_semantic_lb else None,
    )
    expected_regions = [
        [pidx, rid]
        for pidx in sorted(page_rows.keys())
        for rid, _t in page_rows[pidx]
    ]
    state["current_expected_regions"] = expected_regions

    batches_dir = _get_batches_dir(project)
    batches_dir.mkdir(parents=True, exist_ok=True)
    suffix = "retry" if retry_missing_info is not None else "source"
    tsv_file = batches_dir / f"batch_{batch_idx + 1:03d}_{suffix}.tsv"
    tsv_file.write_text(tsv_text, encoding="utf-8")

    # Optional multimodal resized JPEG copies for Agent read_file inspection
    multimodal_images: list[str] = []
    if state.get("multimodal") and page_rows:
        img_dir = batches_dir / f"batch_{batch_idx + 1:03d}_images"
        img_dir.mkdir(parents=True, exist_ok=True)
        multimodal_images = _prepare_batch_attachments(
            project,
            {"pages": page_rows},
            img_dir,
            max_size=int(state.get("multimodal_max_size") or 1280),
        )

    # Match relevant terms from session glossary
    sg = SessionGlossary()
    sg.merge_terms(
        [
            {"category": cat, "original": item.get("original"), "translation": item.get("translation")}
            for cat, items in (state.get("session_glossary_data") or {}).items()
            for item in (items or [])
            if isinstance(item, dict)
        ]
    )
    batch_texts = [src for rows in page_rows.values() for _rid, src in rows]
    matched_glossary = sg.match_for_texts(batch_texts)

    proj_flag = f'--project "{project["project_path"]}" ' if project.get("project_path") else ""
    out_hint = str(batches_dir / f"batch_{batch_idx + 1:03d}_translated.tsv")
    prompt_file = state.get("prompt_file")
    lb_hint = (
        "Input rows include `L<n>` (original_region_count): output `<ID>\\t<translation>` (omit `L<n>`) and insert `[BR]` at natural semantic boundaries."
        if use_semantic_lb
        else "Output strictly `<ID>\\t<translation>` (escape literal newlines as `\\n`)."
    )
    coherence_hint = (
        "Read all bubbles on each page together first; for split sentences across adjacent bubbles, "
        "translate as one natural sentence and split cleanly back into their original IDs without repeating subjects/conjunctions. "
        "Keep speaker identity, gender tone, and honorifics consistent."
    )
    glossary_hint = (
        f"If new proper nouns/names appear, append `{NEW_TERMS_START_MARKER}` ... `{NEW_TERMS_END_MARKER}` with `Category\\tOriginal\\tTranslation` rows."
        if state.get("extract_glossary")
        else ""
    )
    ctx_size = int(state.get("context_size") or 0)
    prev_context_block = ""
    if ctx_size > 0 and page_indices:
        turns = build_prev_context_turns(project, min(page_indices), context_size=ctx_size)
        prev_context_block = format_prev_context_block(turns)

    return {
        "ok": True,
        "via": "agent",
        "self_translate": True,
        "status": "missing_entries" if retry_missing_info is not None else "awaiting_agent_translation",
        "batch_index": batch_idx + 1,
        "total_batches": len(batches),
        "pages": page_indices,
        "region_count": len(expected_regions),
        "cache_hits_in_batch": cache_hits,
        "source_tsv_file": str(tsv_file),
        "source_tsv": tsv_text,
        "prompt_file": prompt_file,
        "matched_glossary": matched_glossary,
        "previous_context": prev_context_block,
        "semantic_linebreak": use_semantic_lb,
        "extract_glossary": bool(state.get("extract_glossary", False)),
        "multimodal_images": multimodal_images,
        "instructions": " ".join(part for part in (lb_hint, coherence_hint, glossary_hint) if part),
        "next_command": f'manga-translator-ui-cli --json {proj_flag}translate agent-submit "{out_hint}"',
        "log_file": state.get("log_file", ""),
    }


def _finalize_agent_session(
    project: dict[str, Any],
    state: dict[str, Any],
    *,
    repo_root: Optional[Path] = None,
    save_glossary_override: Optional[bool] = None,
    aborted: bool = False,
) -> dict[str, Any]:
    should_save = (
        bool(state.get("save_glossary", False))
        if save_glossary_override is None
        else bool(save_glossary_override)
    )
    sg = SessionGlossary()
    sg.merge_terms(
        [
            {"category": cat, "original": item.get("original"), "translation": item.get("translation")}
            for cat, items in (state.get("session_glossary_data") or {}).items()
            for item in (items or [])
            if isinstance(item, dict)
        ]
    )
    saved_glossary_path = ""
    if should_save and sg.count() > 0:
        target_name = _default_glossary_name(project, state.get("save_glossary_name"))
        saved_glossary_path = str(sg.save_to(target_name, repo_root=repo_root))
    sg.clear()

    log_path = Path(state["log_file"]) if state.get("log_file") else None
    append_gemlatch_log(
        log_path,
        {
            "event": "agent_session_end",
            "aborted": aborted,
            "completed_pages": len(state.get("completed_pages") or []),
            "rendered_pages": len(state.get("rendered_paths") or []),
            "extracted_terms_count": int(state.get("extracted_terms_count") or 0),
            "saved_glossary_path": saved_glossary_path,
        },
    )
    _cleanup_session_files(project)
    refresh_project_pages(project)

    return {
        "ok": True,
        "via": "agent",
        "self_translate": True,
        "status": "aborted" if aborted else "completed",
        "completed_pages": list(state.get("completed_pages") or []),
        "rendered_paths": list(state.get("rendered_paths") or []),
        "cache_hits": int(state.get("cache_hits") or 0),
        "extracted_terms_count": int(state.get("extracted_terms_count") or 0),
        "saved_glossary_path": saved_glossary_path,
        "log_file": state.get("log_file", ""),
    }


def start_agent_session(
    project: dict[str, Any],
    *,
    target_lang: str = "CHS",
    prompt_file: Optional[str] = None,
    batch_pages: int = 5,
    preset: str = "chinese_png",
    output_dir: Optional[str] = None,
    inpaint: bool = True,
    no_render: bool = False,
    pages_spec: Optional[str] = None,
    timeout_sec: int = 3600,
    overwrite: bool = True,
    semantic_linebreak: Optional[bool] = None,
    multimodal: bool = False,
    multimodal_max_size: int = 1280,
    glossary_file: Optional[str] = None,
    extract_glossary: Optional[bool] = None,
    save_glossary: bool = False,
    save_glossary_name: Optional[str] = None,
    repo_root: Optional[Path] = None,
    concurrent: bool = True,
    daemon_idle_timeout: int = 600,
    context_size: Optional[int] = None,
    daemon_client: Optional[Any] = None,
) -> dict[str, Any]:
    """Extract missing pages, initialize a stateful Agent self-translation session, and emit batch 1."""
    from cli_anything.manga_translator.core.export import render, run_extract, run_inpaint

    pages = project.get("pages") or []
    selected_indices = parse_pages_spec(pages_spec, len(pages)) if pages_spec else list(range(len(pages)))

    effective_root = repo_root
    if effective_root is None:
        try:
            effective_root = find_repo_root()
        except Exception:
            effective_root = None

    resolved_prompt = resolve_default_prompt_file(prompt_file, repo_root=effective_root)
    if prompt_file:
        load_prompt_instructions(prompt_file, repo_root=effective_root)
    cfg_lb_enabled, _cfg_lb_prompt = _load_semantic_linebreak_config(effective_root)
    use_semantic_lb = cfg_lb_enabled if semantic_linebreak is None else bool(semantic_linebreak)
    use_extract_glossary = (
        load_extract_glossary_default(effective_root)
        if extract_glossary is None
        else bool(extract_glossary)
    )

    sg = SessionGlossary()
    sg.load_initial(
        glossary_file,
        repo_root=effective_root,
        extra_flat=project.get("glossary") if isinstance(project.get("glossary"), dict) else None,
    )

    log_path = create_gemlatch_log_path("cli_agent", repo_root=effective_root)
    pages_per_batch = max(1, int(batch_pages))
    effective_ctx_size = (
        load_context_size_default(effective_root)
        if context_size is None
        else max(0, int(context_size))
    )

    if not concurrent:
        missing_extract = [pidx for pidx in selected_indices if not _page_has_json(pages[pidx])]
        if missing_extract:
            extract_spec = ",".join(str(i) for i in missing_extract)
            ext_res = run_extract(project, pages_spec=extract_spec, overwrite=overwrite, timeout_sec=timeout_sec)
            if not ext_res.get("ok"):
                return {
                    "ok": False,
                    "via": "agent",
                    "self_translate": True,
                    "status": "extract_failed",
                    "extract": ext_res,
                }

        pages_needing_translation: list[int] = []
        already_translated_pages: list[int] = []
        for pidx in selected_indices:
            if _page_has_untranslated_rows(project, pidx):
                pages_needing_translation.append(pidx)
            else:
                already_translated_pages.append(pidx)

        batches = [
            pages_needing_translation[i : i + pages_per_batch]
            for i in range(0, len(pages_needing_translation), pages_per_batch)
        ]

        state: dict[str, Any] = {
            "version": 1,
            "concurrent": False,
            "daemon_idle_timeout": int(daemon_idle_timeout),
            "context_size": effective_ctx_size,
            "target_lang": target_lang,
            "prompt_file": resolved_prompt,
            "batch_pages": pages_per_batch,
            "preset": preset,
            "output_dir": output_dir,
            "inpaint": bool(inpaint),
            "no_render": bool(no_render),
            "timeout_sec": int(timeout_sec),
            "overwrite": bool(overwrite),
            "semantic_linebreak": use_semantic_lb,
            "multimodal": bool(multimodal),
            "multimodal_max_size": int(multimodal_max_size),
            "extract_glossary": use_extract_glossary,
            "save_glossary": bool(save_glossary),
            "save_glossary_name": save_glossary_name,
            "batches": batches,
            "current_batch_index": 0,
            "session_glossary_data": sg.export_data(),
            "translation_cache": _seed_cache_from_project(project),
            "cache_hits": 0,
            "extracted_terms_count": 0,
            "completed_pages": list(already_translated_pages),
            "rendered_paths": [],
            "current_expected_regions": [],
            "current_cached_patch": {},
            "partial_patch": {},
            "log_file": str(log_path) if log_path else "",
        }
        append_gemlatch_log(
            log_path,
            {
                "event": "agent_session_start",
                "concurrent": False,
                "total_pages": len(selected_indices),
                "batches": len(batches),
                "batch_pages": pages_per_batch,
            },
        )
        if not batches:
            if already_translated_pages:
                spec = ",".join(str(i) for i in already_translated_pages)
                if inpaint:
                    run_inpaint(project, pages_spec=spec, overwrite=overwrite, timeout_sec=timeout_sec)
                if not no_render:
                    rnd = render(
                        project,
                        preset=preset,
                        output_dir=output_dir,
                        pages_spec=spec,
                        overwrite=overwrite,
                        timeout_sec=timeout_sec,
                    )
                    for item in rnd.get("items") or []:
                        if item.get("output_path"):
                            state["rendered_paths"].append(item["output_path"])
            return _finalize_agent_session(project, state, repo_root=effective_root)

        session_path = get_agent_session_path(project)
        receipt = _build_batch_descriptor(project, state, 0)
        _save_session(session_path, state)
        return receipt

    batches = [
        selected_indices[i : i + pages_per_batch]
        for i in range(0, len(selected_indices), pages_per_batch)
    ]

    client = daemon_client
    if client is None:
        client = start_daemon(
            project,
            selected_indices=selected_indices,
            idle_timeout=int(daemon_idle_timeout),
            overwrite=bool(overwrite),
            timeout_sec=int(timeout_sec),
            repo_root=effective_root,
        )

    state = {
        "version": 1,
        "concurrent": True,
        "daemon_idle_timeout": int(daemon_idle_timeout),
        "context_size": effective_ctx_size,
        "target_lang": target_lang,
        "prompt_file": resolved_prompt,
        "batch_pages": pages_per_batch,
        "preset": preset,
        "output_dir": output_dir,
        "inpaint": bool(inpaint),
        "no_render": bool(no_render),
        "timeout_sec": int(timeout_sec),
        "overwrite": bool(overwrite),
        "semantic_linebreak": use_semantic_lb,
        "multimodal": bool(multimodal),
        "multimodal_max_size": int(multimodal_max_size),
        "extract_glossary": use_extract_glossary,
        "save_glossary": bool(save_glossary),
        "save_glossary_name": save_glossary_name,
        "batches": batches,
        "current_batch_index": 0,
        "session_glossary_data": sg.export_data(),
        "translation_cache": _seed_cache_from_project(project),
        "cache_hits": 0,
        "extracted_terms_count": 0,
        "completed_pages": [],
        "rendered_paths": [],
        "current_expected_regions": [],
        "current_cached_patch": {},
        "partial_patch": {},
        "log_file": str(log_path) if log_path else "",
    }
    append_gemlatch_log(
        log_path,
        {
            "event": "agent_session_start",
            "concurrent": True,
            "total_pages": len(selected_indices),
            "batches": len(batches),
            "batch_pages": pages_per_batch,
            "daemon_idle_timeout": int(daemon_idle_timeout),
        },
    )

    found_idx, _needs_pages = _find_next_untranslated_batch(
        project,
        state,
        0,
        daemon_client=client,
        timeout_sec=int(timeout_sec),
    )

    if found_idx is None:
        already = list(state.get("completed_pages") or [])
        already_enqueued = state.setdefault("enqueued_render_pages", [])
        remaining_to_render = [p for p in already if p not in already_enqueued]
        try:
            if (remaining_to_render or already_enqueued) and (inpaint or not no_render):
                if remaining_to_render:
                    client.enqueue_render(
                        remaining_to_render,
                        inpaint=bool(inpaint),
                        no_render=bool(no_render),
                        preset=str(preset),
                        output_dir=output_dir,
                        overwrite=bool(overwrite),
                    )
                    already_enqueued.extend(remaining_to_render)
                drain_res = client.drain_and_shutdown(timeout_sec=float(timeout_sec))
                for p in drain_res.get("rendered_paths") or []:
                    if p not in state["rendered_paths"]:
                        state["rendered_paths"].append(p)
                if drain_res.get("failed_render"):
                    state["failed_render"] = drain_res["failed_render"]
            else:
                client.shutdown()
        except Exception:
            stop_daemon(_project_work_dir(project), force=True)
        return _finalize_agent_session(project, state, repo_root=effective_root)

    state["current_batch_index"] = found_idx
    session_path = get_agent_session_path(project)
    receipt = _build_batch_descriptor(project, state, found_idx)
    daemon_status = _safe_daemon_status(client)
    if daemon_status is not None:
        receipt["daemon"] = daemon_status
    _save_session(session_path, state)
    return receipt


def get_current_agent_batch(project: dict[str, Any], *, daemon_client: Optional[Any] = None) -> dict[str, Any]:
    """Return the active batch descriptor for resuming an Agent self-translation session."""
    session_path, state = _load_session(project)
    idx = int(state.get("current_batch_index") or 0)
    batches = state.get("batches") or []
    if idx >= len(batches):
        return _finalize_agent_session(project, state)
    receipt = _build_batch_descriptor(project, state, idx)
    if state.get("concurrent"):
        client = _resolve_daemon_client(project, daemon_client)
        status = _safe_daemon_status(client)
        if status is not None:
            receipt["daemon"] = status
    _save_session(session_path, state)
    return receipt


def get_agent_status(project: dict[str, Any], *, daemon_client: Optional[Any] = None) -> dict[str, Any]:
    """Return Agent session progress combined with live daemon status if running."""
    session_path = get_agent_session_path(project)
    has_session = session_path.is_file()
    state: dict[str, Any] = {}
    if has_session:
        try:
            state = json.loads(session_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}

    client = _resolve_daemon_client(project, daemon_client)
    daemon_status = _safe_daemon_status(client)
    daemon_running = daemon_status is not None

    batches = state.get("batches") or []
    return {
        "ok": True,
        "via": "agent",
        "self_translate": True,
        "active_session": has_session,
        "concurrent": bool(state.get("concurrent", False)),
        "current_batch_index": int(state.get("current_batch_index") or 0) if has_session else 0,
        "total_batches": len(batches),
        "completed_pages": list(state.get("completed_pages") or []),
        "rendered_paths": list(state.get("rendered_paths") or []),
        "daemon_running": daemon_running,
        "daemon": daemon_status,
        "session_file": str(session_path),
        "daemon_file": str(get_agent_daemon_path(_project_work_dir(project))),
    }


def submit_agent_batch(
    project: dict[str, Any],
    translated_text: str,
    *,
    skip_missing: bool = False,
    repo_root: Optional[Path] = None,
    daemon_client: Optional[Any] = None,
) -> dict[str, Any]:
    """Apply Agent's translated TSV for the current batch, enqueue/render completed pages, and advance."""
    from cli_anything.manga_translator.core.export import render, run_inpaint

    session_path, state = _load_session(project)
    idx = int(state.get("current_batch_index") or 0)
    batches: list[list[int]] = state.get("batches") or []
    if idx >= len(batches):
        return _finalize_agent_session(project, state, repo_root=repo_root)

    log_path = Path(state["log_file"]) if state.get("log_file") else None

    extracted_block = extract_translation_block({"summary": translated_text})
    tsv_body = extracted_block if extracted_block is not None else translated_text
    incoming_patch = parse_patch_text(tsv_body)

    if state.get("extract_glossary"):
        new_terms = parse_new_terms_block({"summary": translated_text})
        if new_terms:
            sg = SessionGlossary()
            sg.merge_terms(
                [
                    {"category": cat, "original": item.get("original"), "translation": item.get("translation")}
                    for cat, items in (state.get("session_glossary_data") or {}).items()
                    for item in (items or [])
                    if isinstance(item, dict)
                ]
            )
            added = sg.merge_terms(new_terms)
            state["session_glossary_data"] = sg.export_data()
            state["extracted_terms_count"] = int(state.get("extracted_terms_count") or 0) + added

    combined_pages: dict[int, dict[int, Any]] = {}
    for pkey, rmap in (state.get("partial_patch") or {}).items():
        combined_pages[int(pkey)] = {int(rk): rv for rk, rv in (rmap or {}).items()}
    for pidx, rmap in (incoming_patch.get("pages") or {}).items():
        combined_pages.setdefault(int(pidx), {}).update(rmap)

    expected_regions = state.get("current_expected_regions") or []
    expected_batch = {"expected_dedup_ids": [], "expected_page_regions": expected_regions}
    missing_info = find_missing_entries(expected_batch, {"dedup": {}, "pages": combined_pages})

    if missing_info["missing_count"] > 0 and not skip_missing:
        state["partial_patch"] = {
            str(p): {str(r): v for r, v in rmap.items()} for p, rmap in combined_pages.items()
        }
        append_gemlatch_log(
            log_path,
            {
                "event": "agent_batch_missing",
                "batch": idx + 1,
                "missing_count": missing_info["missing_count"],
                "missing_regions": missing_info["missing_regions"],
            },
        )
        receipt = _build_batch_descriptor(project, state, idx, retry_missing_info=missing_info)
        receipt["missing"] = missing_info
        _save_session(session_path, state)
        return receipt

    final_patch: dict[str, Any] = {"dedup": {}, "pages": {}}
    for pkey, rmap in (state.get("current_cached_patch") or {}).items():
        final_patch["pages"].setdefault(int(pkey), {}).update({int(rk): rv for rk, rv in (rmap or {}).items()})
    for pidx, rmap in combined_pages.items():
        final_patch["pages"].setdefault(int(pidx), {}).update(rmap)

    apply_receipt = apply_translations(project, final_patch, keep_original_txt=False, postprocess=True)

    cache: dict[str, str] = state.setdefault("translation_cache", {})
    batch_pages_list = batches[idx]
    for pidx in batch_pages_list:
        page = (project.get("pages") or [])[pidx]
        img_path = str(page.get("image_path") or "")
        json_path = Path(page["json_path"]) if page.get("json_path") else get_work_json_path(img_path)
        if json_path.is_file():
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
                entry = next(iter(data.values()))
                regs = entry.get("regions", []) if isinstance(entry, dict) else []
                for reg in regs:
                    src = str(reg.get("text") or "").strip()
                    tr = str(reg.get("translation") or "").strip()
                    if src and tr:
                        cache[src] = tr
            except Exception:
                pass

    batch_rendered: list[str] = []
    batch_spec = ",".join(str(i) for i in batch_pages_list)
    used_daemon_render = False
    client: Optional[Any] = None

    if state.get("concurrent"):
        client = _resolve_daemon_client(project, daemon_client)
        if client is not None and _safe_daemon_status(client) is not None:
            try:
                if state.get("inpaint") or not state.get("no_render"):
                    client.enqueue_render(
                        batch_pages_list,
                        inpaint=bool(state.get("inpaint", True)),
                        no_render=bool(state.get("no_render", False)),
                        preset=str(state.get("preset") or "chinese_png"),
                        output_dir=state.get("output_dir"),
                        overwrite=bool(state.get("overwrite", True)),
                    )
                used_daemon_render = True
            except Exception:
                client = None
                used_daemon_render = False

    if not used_daemon_render:
        if state.get("inpaint"):
            run_inpaint(
                project,
                pages_spec=batch_spec,
                overwrite=bool(state.get("overwrite", True)),
                timeout_sec=int(state.get("timeout_sec") or 3600),
            )
        if not state.get("no_render"):
            rnd_res = render(
                project,
                preset=str(state.get("preset") or "chinese_png"),
                output_dir=state.get("output_dir"),
                pages_spec=batch_spec,
                overwrite=bool(state.get("overwrite", True)),
                timeout_sec=int(state.get("timeout_sec") or 3600),
            )
            for item in rnd_res.get("items") or []:
                if item.get("output_path"):
                    batch_rendered.append(item["output_path"])
                    state.setdefault("rendered_paths", []).append(item["output_path"])

    for pidx in batch_pages_list:
        if pidx not in state["completed_pages"]:
            state["completed_pages"].append(pidx)

    append_gemlatch_log(
        log_path,
        {
            "event": "agent_batch_completed",
            "batch": idx + 1,
            "pages": batch_pages_list,
            "regions_updated": apply_receipt.get("regions_updated", 0),
            "rendered": batch_rendered,
            "queued_to_daemon": used_daemon_render,
        },
    )

    state["partial_patch"] = {}
    state["current_cached_patch"] = {}
    state["current_expected_regions"] = []

    if state.get("concurrent"):
        next_idx, _needs = _find_next_untranslated_batch(
            project,
            state,
            idx + 1,
            daemon_client=client,
            timeout_sec=int(state.get("timeout_sec") or 3600),
        )
        if next_idx is None:
            if used_daemon_render and client is not None:
                try:
                    drain_res = client.drain_and_shutdown(timeout_sec=float(state.get("timeout_sec") or 3600))
                    for p in drain_res.get("rendered_paths") or []:
                        if p not in state.setdefault("rendered_paths", []):
                            state["rendered_paths"].append(p)
                        if p not in batch_rendered:
                            batch_rendered.append(p)
                    if drain_res.get("failed_render"):
                        state["failed_render"] = drain_res["failed_render"]
                except Exception:
                    pass
            state["current_batch_index"] = len(batches)
            final_res = _finalize_agent_session(project, state, repo_root=repo_root)
            final_res["last_batch_apply"] = apply_receipt
            final_res["last_batch_rendered"] = batch_rendered
            return final_res

        state["current_batch_index"] = next_idx
        next_receipt = _build_batch_descriptor(project, state, next_idx)
        next_receipt["previous_batch_apply"] = apply_receipt
        next_receipt["previous_batch_rendered"] = batch_rendered
        daemon_status = _safe_daemon_status(client)
        if daemon_status is not None:
            next_receipt["daemon"] = daemon_status
        _save_session(session_path, state)
        return next_receipt

    state["current_batch_index"] = idx + 1
    if idx + 1 >= len(batches):
        final_res = _finalize_agent_session(project, state, repo_root=repo_root)
        final_res["last_batch_apply"] = apply_receipt
        final_res["last_batch_rendered"] = batch_rendered
        return final_res

    next_receipt = _build_batch_descriptor(project, state, idx + 1)
    next_receipt["previous_batch_apply"] = apply_receipt
    next_receipt["previous_batch_rendered"] = batch_rendered
    _save_session(session_path, state)
    return next_receipt


def abort_agent_session(
    project: dict[str, Any],
    *,
    save_glossary_override: Optional[bool] = None,
    repo_root: Optional[Path] = None,
) -> dict[str, Any]:
    """Abort the active Agent self-translation session, stop daemon, and clean up temporary state."""
    _session_path, state = _load_session(project)
    stop_daemon(_project_work_dir(project), force=True)
    return _finalize_agent_session(
        project,
        state,
        repo_root=repo_root,
        save_glossary_override=save_glossary_override,
        aborted=True,
    )
