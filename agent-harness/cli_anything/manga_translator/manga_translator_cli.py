"""Click CLI and interactive REPL for manga-translator-ui-cli."""

from __future__ import annotations

import functools
import json
import shlex
import sys
from pathlib import Path
from typing import Any, Callable, Optional

import click
from click.core import ParameterSource

from cli_anything.manga_translator import __version__
from cli_anything.manga_translator.core.agent_translator import (
    abort_agent_session,
    get_current_agent_batch,
    submit_agent_batch,
)
from cli_anything.manga_translator.core.api_translator import (
    ApiTranslateError,
    inspect_api_config,
    translate_via_api,
)
from cli_anything.manga_translator.core.cli_config import (
    DEFAULT_CLI_CONFIG,
    GEMLATCH_ONLY_OPTIONS,
    get_cli_config_paths,
    load_cli_config,
    save_cli_config,
    validate_cli_mode_exclusivity,
)
from cli_anything.manga_translator.core.export import (
    EXPORT_PRESETS,
    render as render_pages,
    run_extract,
    run_inpaint,
    run_pipeline,
)
from cli_anything.manga_translator.core.doctor import (
    format_doctor_report,
    run_doctor,
)
from cli_anything.manga_translator.core.gemlatch_translator import (
    GemlatchError,
    check_gemlatch_health,
    translate_via_gemlatch,
)
from cli_anything.manga_translator.core.glossary import (
    list_glossary_files,
    load_glossary_file,
    resolve_glossary_path,
)
from cli_anything.manga_translator.core.manifest import (
    apply_translations,
    audit_project_translations,
    export_manifest,
    get_work_json_path,
    parse_patch_text,
)
from cli_anything.manga_translator.core.project import (
    create_project,
    list_profiles,
    open_project,
    project_info,
    refresh_project_pages,
    save_project,
)
from cli_anything.manga_translator.core.session import Session, _locked_save_json
from cli_anything.manga_translator.core.styles import (
    apply_preset_to_page,
    apply_style_to_region,
    load_style_presets,
)
from cli_anything.manga_translator.utils.repl_skin import ReplSkin


def _ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 where supported to prevent Windows GBK crashes."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not getattr(stream, "closed", True):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


class _CliState:
    """Shared Click context state across command invocations and REPL loops."""

    def __init__(self) -> None:
        self.json_mode: bool = False
        self.dry_run: bool = False
        self.project_path: Optional[Path] = None
        self.session: Session = Session()
        self.repl_mode: bool = False
        self.skin: ReplSkin = ReplSkin("manga-translator", version=__version__)


_PASS_STATE = click.make_pass_decorator(_CliState, ensure=True)


def _emit(state: _CliState, payload: dict[str, Any], human_text: Optional[str] = None) -> None:
    """Emit either single-line compact JSON (in ``--json`` mode) or clean human output."""
    if state.json_mode:
        click.echo(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return
    if human_text is not None:
        click.echo(human_text)
    else:
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _require_project(state: _CliState) -> dict[str, Any]:
    """Load the project referenced by ``--project`` if not already open in session."""
    if not state.session.has_project():
        if state.project_path is not None and state.project_path.is_file():
            loaded = open_project(state.project_path)
            state.session.set_project(loaded, state.project_path, modified=False)
        else:
            raise click.UsageError(
                "No project loaded. Pass --project <file.json> or run 'project new' / 'project open'."
            )
    assert state.session.project is not None
    return state.session.project


def _resolve_auto_project_path(inputs: tuple[str, ...]) -> Path:
    """Resolve ``<base_dir>/manga_translator_work/cli_project.json`` for auto-project commands."""
    first = Path(inputs[0]).expanduser().resolve()
    base_dir = first if first.is_dir() else first.parent
    return base_dir / "manga_translator_work" / "cli_project.json"


def _require_or_auto_project(state: _CliState, inputs: tuple[str, ...]) -> dict[str, Any]:
    """Return the active project, or auto-create/load one when ``inputs`` are passed without ``--project``."""
    if state.session.has_project():
        assert state.session.project is not None
        return state.session.project
    if state.project_path is None and inputs:
        auto_path = _resolve_auto_project_path(inputs)
        if auto_path.is_file():
            proj = open_project(auto_path)
            refresh_project_pages(proj)
            state.session.set_project(proj, auto_path, modified=False)
        else:
            proj = create_project(list(inputs), profile="default")
            if not state.dry_run:
                save_project(proj, auto_path)
            state.session.set_project(proj, auto_path, modified=False)
        state.project_path = auto_path
        return proj
    return _require_project(state)


def _parse_cli_value(raw: str) -> Any:
    """Parse a CLI configuration value as JSON when possible, falling back to plain string."""
    text = raw.strip()
    if text.lower() in {"true", "false", "null"}:
        return json.loads(text.lower())
    if text.startswith("{") or text.startswith("[") or text.startswith('"'):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return raw
    try:
        if "." in text:
            return float(text)
        return int(text)
    except ValueError:
        return raw


def _set_nested_key(target: dict[str, Any], dot_key: str, value: Any) -> None:
    """Assign ``value`` into nested dictionaries using dot-separated path notation."""
    parts = [p for p in dot_key.split(".") if p]
    if not parts:
        raise ValueError("Configuration key must not be empty.")
    cursor = target
    for part in parts[:-1]:
        node = cursor.get(part)
        if not isinstance(node, dict):
            node = {}
            cursor[part] = node
        cursor = node
    cursor[parts[-1]] = value


def _unset_nested_key(target: dict[str, Any], dot_key: str) -> bool:
    """Remove a nested key addressed by dot notation; return True if removed."""
    parts = [p for p in dot_key.split(".") if p]
    if not parts:
        return False
    cursor: Any = target
    for part in parts[:-1]:
        if not isinstance(cursor, dict) or part not in cursor:
            return False
        cursor = cursor[part]
    if isinstance(cursor, dict) and parts[-1] in cursor:
        del cursor[parts[-1]]
        return True
    return False


def _handle_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator converting exceptions into clean CLI/JSON errors preserving GemLatch exit codes."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        ctx = click.get_current_context(silent=True)
        state = ctx.find_object(_CliState) if ctx is not None else None
        json_mode = bool(state.json_mode) if state is not None else False
        try:
            return fn(*args, **kwargs)
        except GemlatchError as exc:
            payload = {
                "ok": False,
                "error": exc.error,
                "message": str(exc),
                "exit_code": exc.exit_code,
                "details": exc.details,
            }
            if json_mode:
                click.echo(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            else:
                click.echo(f"Error [{exc.error}]: {exc}", err=True)
            if state is not None and state.repl_mode:
                return None
            sys.exit(exc.exit_code)
        except ApiTranslateError as exc:
            payload = {
                "ok": False,
                "error": exc.error,
                "message": str(exc),
                "exit_code": exc.exit_code,
                "refusal": exc.refusal,
                "details": exc.details,
            }
            if json_mode:
                click.echo(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            else:
                click.echo(f"Error [{exc.error}]: {exc}", err=True)
            if state is not None and state.repl_mode:
                return None
            sys.exit(exc.exit_code)
        except click.ClickException:
            raise
        except Exception as exc:
            payload = {
                "ok": False,
                "error": type(exc).__name__,
                "message": str(exc),
            }
            if json_mode:
                click.echo(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            else:
                click.echo(f"Error: {exc}", err=True)
            if state is not None and state.repl_mode:
                return None
            sys.exit(1)

    return wrapper


def _resolve_page_json_path(project: dict[str, Any], page_index: int) -> Path:
    """Resolve the on-disk ``*_translations.json`` path for ``page_index``."""
    pages = project.get("pages") or []
    if not (0 <= page_index < len(pages)):
        raise IndexError(f"Page index {page_index} out of range (0..{max(0, len(pages) - 1)}).")
    page = pages[page_index]
    return Path(page["json_path"]) if page.get("json_path") else get_work_json_path(page["image_path"])


@click.group(invoke_without_command=True)
@click.option("--json", "json_mode", is_flag=True, help="Emit compact single-line JSON output to stdout.")
@click.option("--project", "project_path", type=click.Path(dir_okay=False), default=None, help="Path to project JSON file.")
@click.option("--dry-run", is_flag=True, help="Skip persisting automatic project changes.")
@click.version_option(version=__version__, prog_name="manga-translator-ui-cli")
@click.pass_context
def cli(ctx: click.Context, json_mode: bool, project_path: Optional[str], dry_run: bool) -> None:
    """CLI-Anything harness for manga-translator-ui."""
    state = ctx.ensure_object(_CliState)
    state.json_mode = json_mode or state.json_mode
    state.dry_run = dry_run or state.dry_run
    if project_path:
        state.project_path = Path(project_path).expanduser().resolve()
        if state.project_path.is_file() and not state.session.has_project():
            state.session.set_project(open_project(state.project_path), state.project_path, modified=False)

    if ctx.invoked_subcommand is None:
        ctx.invoke(repl)


@cli.result_callback()
@_PASS_STATE
def _auto_save_callback(state: _CliState, _result: Any, **_kwargs: Any) -> None:
    """Persist modified project state after single-shot CLI commands."""
    if state.repl_mode or state.dry_run:
        return
    if state.session.has_project() and state.session._modified and state.session.project_path is not None:
        state.session.save_session()


# ---------------------------------------------------------------------------
# project group
# ---------------------------------------------------------------------------

@cli.group()
def project() -> None:
    """Create, open, inspect, and manage manga translation projects."""


@project.command("new")
@click.argument("inputs", nargs=-1, required=True)
@click.option("-o", "--output", "output_path", type=click.Path(dir_okay=False), required=True, help="Output project JSON path.")
@click.option("--name", default=None, help="Optional project display name.")
@click.option("--profile", default="default", show_default=True, help="Profile name (default, hayai_fast, baberu_jp, hq_blur).")
@_PASS_STATE
@_handle_errors
def project_new(state: _CliState, inputs: tuple[str, ...], output_path: str, name: Optional[str], profile: str) -> None:
    """Scan images/folders and create a new project file."""
    proj = create_project(list(inputs), name=name, profile=profile)
    target = Path(output_path).expanduser().resolve()
    if not state.dry_run:
        save_project(proj, target)
    state.session.set_project(proj, target, modified=False)
    state.project_path = target
    info = {"ok": True, **project_info(proj, target)}
    _emit(state, info, f"Created project '{proj['name']}' ({len(proj['pages'])} pages) -> {target}")


@project.command("open")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@_PASS_STATE
@_handle_errors
def project_open(state: _CliState, path: str) -> None:
    """Load an existing project JSON file into the session."""
    target = Path(path).expanduser().resolve()
    proj = open_project(target)
    refresh_project_pages(proj)
    state.session.set_project(proj, target, modified=False)
    state.project_path = target
    info = {"ok": True, **project_info(proj, target)}
    _emit(state, info, f"Opened project '{proj['name']}' ({len(proj['pages'])} pages).")


@project.command("save")
@click.option("-o", "--output", "output_path", type=click.Path(dir_okay=False), default=None, help="Optional destination path.")
@_PASS_STATE
@_handle_errors
def project_save(state: _CliState, output_path: Optional[str]) -> None:
    """Persist the active project to disk."""
    _require_project(state)
    saved = state.session.project_path if state.dry_run and not output_path else state.session.save_session(output_path)
    payload = {"ok": True, "saved_to": str(saved) if saved else None, "dry_run": state.dry_run}
    _emit(state, payload, f"Saved project to {saved}")


@project.command("info")
@_PASS_STATE
@_handle_errors
def project_info_cmd(state: _CliState) -> None:
    """Display summary metadata for the active project."""
    proj = _require_project(state)
    info = {"ok": True, **project_info(proj, state.session.project_path)}
    _emit(state, info)


@project.command("status")
@_PASS_STATE
@_handle_errors
def project_status(state: _CliState) -> None:
    """Refresh on-disk artifact states and list per-page statuses."""
    proj = _require_project(state)
    refresh_project_pages(proj)
    pages_summary = [
        {
            "page_index": p["page_index"],
            "image_path": p["image_path"],
            "status": p.get("status"),
            "has_json": bool(p.get("json_path") and Path(p["json_path"]).is_file()),
            "has_inpainted": bool(p.get("inpainted_path") and Path(p["inpainted_path"]).is_file()),
            "has_output": bool(p.get("output_path") and Path(p["output_path"]).is_file()),
        }
        for p in proj.get("pages") or []
    ]
    payload = {"ok": True, **project_info(proj, state.session.project_path), "pages": pages_summary}
    if state.json_mode:
        _emit(state, payload)
    else:
        rows = [[str(p["page_index"]), Path(p["image_path"]).name, str(p["status"])] for p in pages_summary]
        state.skin.table(["#", "File", "Status"], rows)


@project.command("profiles")
@_PASS_STATE
@_handle_errors
def project_profiles(state: _CliState) -> None:
    """List available OCR and inpainter project profiles."""
    profiles = list_profiles()
    payload = {"ok": True, "profiles": profiles}
    if state.json_mode:
        _emit(state, payload)
    else:
        rows = [[p["name"], p["description"]] for p in profiles]
        state.skin.table(["Profile", "Description"], rows)


# ---------------------------------------------------------------------------
# config group
# ---------------------------------------------------------------------------

@cli.group()
def config() -> None:
    """Inspect or modify project-level configuration overrides."""


@config.command("show")
@_PASS_STATE
@_handle_errors
def config_show(state: _CliState) -> None:
    """Show the active project's ``config_overrides`` dictionary."""
    proj = _require_project(state)
    payload = {"ok": True, "profile": proj.get("profile"), "config_overrides": proj.get("config_overrides") or {}}
    _emit(state, payload)


@config.command("set")
@click.argument("key")
@click.argument("value")
@_PASS_STATE
@_handle_errors
def config_set(state: _CliState, key: str, value: str) -> None:
    """Set a dotted configuration override key (e.g. ``ocr.ocr baberu_ocr``)."""
    proj = _require_project(state)
    state.session.snapshot(f"config_set:{key}")
    parsed = _parse_cli_value(value)
    overrides = proj.setdefault("config_overrides", {})
    _set_nested_key(overrides, key, parsed)
    _emit(state, {"ok": True, "key": key, "value": parsed}, f"Set {key} = {parsed!r}")


@config.command("unset")
@click.argument("key")
@_PASS_STATE
@_handle_errors
def config_unset(state: _CliState, key: str) -> None:
    """Remove a dotted configuration override key."""
    proj = _require_project(state)
    overrides = proj.setdefault("config_overrides", {})
    state.session.snapshot(f"config_unset:{key}")
    removed = _unset_nested_key(overrides, key)
    _emit(state, {"ok": True, "key": key, "removed": removed}, f"Unset {key} (removed={removed})")


@config.command("cli-show")
@_PASS_STATE
@_handle_errors
def config_cli_show(state: _CliState) -> None:
    """Show effective global CLI preferences (config/cli_config.json)."""
    user_path, example_path = get_cli_config_paths()
    cfg = load_cli_config()
    payload = {
        "ok": True,
        "user_config_path": str(user_path),
        "user_config_exists": user_path.is_file(),
        "example_config_path": str(example_path),
        "config": cfg,
    }
    _emit(
        state,
        payload,
        f"CLI config (via={cfg.get('via')}, self_translate={cfg.get('self_translate')}, batch_pages={cfg.get('batch_pages')}) from {user_path if user_path.is_file() else example_path}",
    )


@config.command("cli-set")
@click.argument("key")
@click.argument("value")
@_PASS_STATE
@_handle_errors
def config_cli_set(state: _CliState, key: str, value: str) -> None:
    """Set one preference in global ``config/cli_config.json``."""
    cfg = load_cli_config()
    parsed = _parse_cli_value(value)
    if key == "via":
        norm_via = str(parsed or "").strip().lower()
        if norm_via not in {"gemlatch", "agent", "api", "cmd", "builtin"}:
            raise click.UsageError(f"Invalid via '{norm_via}'. Expected gemlatch, agent, api, cmd, or builtin.")
        cfg["via"] = norm_via
        cfg["self_translate"] = norm_via == "agent"
    elif key == "self_translate":
        flag = bool(parsed)
        cfg["self_translate"] = flag
        if flag:
            cfg["via"] = "agent"
        elif cfg.get("via") == "agent":
            cfg["via"] = "gemlatch"
    else:
        cfg[key] = parsed
    saved = save_cli_config(cfg) if not state.dry_run else get_cli_config_paths()[0]
    _emit(
        state,
        {"ok": True, "key": key, "value": cfg.get(key), "config_path": str(saved), "dry_run": state.dry_run},
        f"Updated CLI config {key}={cfg.get(key)!r} ({saved})",
    )


@config.command("cli-reset")
@_PASS_STATE
@_handle_errors
def config_cli_reset(state: _CliState) -> None:
    """Reset ``config/cli_config.json`` back to ``cli_config.example.json`` defaults."""
    user_path, example_path = get_cli_config_paths()
    base = dict(DEFAULT_CLI_CONFIG)
    if example_path.is_file():
        try:
            loaded = json.loads(example_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base.update(loaded)
        except Exception:
            pass
    if not state.dry_run:
        save_cli_config(base)
    _emit(state, {"ok": True, "config_path": str(user_path), "config": base}, f"Reset CLI config at {user_path}")


# ---------------------------------------------------------------------------
# extract group
# ---------------------------------------------------------------------------

@cli.group()
def extract() -> None:
    """Extract text regions, OCR text, and masks via MangaTranslator."""


@extract.command("run")
@click.argument("inputs", nargs=-1, required=False)
@click.option("--pages", "pages_spec", default=None, help="Page subset expression (e.g. 0,2-4).")
@click.option("--overwrite/--no-overwrite", default=True, show_default=True)
@click.option("--timeout-sec", type=int, default=3600, show_default=True)
@_PASS_STATE
@_handle_errors
def extract_run(
    state: _CliState,
    inputs: tuple[str, ...],
    pages_spec: Optional[str],
    overwrite: bool,
    timeout_sec: int,
) -> None:
    """Execute ``template+save_text`` extraction subprocess."""
    proj = _require_or_auto_project(state, inputs)
    state.session.snapshot("extract_run")
    res = run_extract(proj, pages_spec=pages_spec, overwrite=overwrite, timeout_sec=timeout_sec)
    _emit(state, res, f"Extract ok={res['ok']} processed={res['processed']} failed={res['failed']} log={res['log_file']}")


# ---------------------------------------------------------------------------
# text group (Compact TSV protocol)
# ---------------------------------------------------------------------------

@cli.group()
def text() -> None:
    """Export minimal Compact TSV manifests and apply translated patches."""


@text.command("export")
@click.option("--pages", "pages_spec", default=None, help="Page subset expression (e.g. 0,2-4).")
@click.option("--all", "include_all", is_flag=True, help="Include already translated regions.")
@click.option("--no-dedup", is_flag=True, help="Disable cross-page #D deduplication.")
@click.option("--no-skip-punct", is_flag=True, help="Include punctuation-only bubbles.")
@click.option("--with-meta", is_flag=True, help="Include lightweight layout metadata in JSON output.")
@click.option("-o", "--output", "output_file", type=click.Path(dir_okay=False), default=None, help="Optional TSV/JSON output path.")
@_PASS_STATE
@_handle_errors
def text_export(
    state: _CliState,
    pages_spec: Optional[str],
    include_all: bool,
    no_dedup: bool,
    no_skip_punct: bool,
    with_meta: bool,
    output_file: Optional[str],
) -> None:
    """Export stripped, deduplicated Compact TSV entries for translation."""
    proj = _require_project(state)
    state.session.snapshot("text_export")
    manifest = export_manifest(
        proj,
        pages_spec=pages_spec,
        untranslated_only=not include_all,
        dedup=not no_dedup,
        skip_punct=not no_skip_punct,
        with_meta=with_meta,
    )
    out_path_str: Optional[str] = None
    if output_file:
        out_path = Path(output_file).expanduser().resolve()
        out_path_str = str(out_path)
        if not state.dry_run:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if out_path.suffix.lower() == ".json":
                out_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                out_path.write_text(manifest["tsv"], encoding="utf-8")
            manifest["output_file"] = out_path_str
    if output_file and state.json_mode:
        receipt: dict[str, Any] = {
            "ok": bool(manifest["ok"]),
            "output_file": out_path_str,
            "pages": manifest["pages"],
            "total_candidates": manifest["total_candidates"],
            "dedup_count": manifest["dedup_count"],
            "dedup_saved_regions": manifest["dedup_saved_regions"],
            "punct_skipped": manifest["punct_skipped"],
        }
        if state.dry_run:
            receipt["dry_run"] = True
        _emit(state, receipt, manifest["tsv"])
        return
    _emit(state, manifest, manifest["tsv"])


@text.command("apply")
@click.argument("patch_file", type=click.Path(dir_okay=False))
@click.option("--keep-original-txt", is_flag=True, help="Do not delete manga_translator_work/originals/*_original.txt.")
@_PASS_STATE
@_handle_errors
def text_apply(state: _CliState, patch_file: str, keep_original_txt: bool) -> None:
    """Parse a Compact TSV or JSON patch (or ``-`` for stdin) and apply it atomically to project JSONs."""
    proj = _require_project(state)
    if patch_file == "-":
        raw = sys.stdin.read()
    else:
        patch_path = Path(patch_file).expanduser()
        if not patch_path.is_file():
            raise FileNotFoundError(f"Patch file not found: {patch_path}")
        raw = patch_path.read_text(encoding="utf-8")
    parsed = parse_patch_text(raw)
    if state.dry_run:
        payload = {
            "ok": True,
            "dry_run": True,
            "dedup_entries": len(parsed["dedup"]),
            "pages": {str(k): len(v) for k, v in parsed["pages"].items()},
        }
        _emit(state, payload)
        return
    receipt = apply_translations(
        proj,
        parsed,
        keep_original_txt=keep_original_txt,
        session=state.session,
    )
    state.session.mark_modified(True)
    _emit(
        state,
        receipt,
        f"Applied {receipt['regions_updated']} regions across {receipt['pages_updated']} pages "
        f"(dedup={receipt['dedup_expanded']}, punct={receipt['punct_filled']}, "
        f"removed_orig_txt={receipt['original_txt_removed']}).",
    )


@text.command("qa")
@click.option("--target-lang", default="CHS", show_default=True, help="Target language code (kana check skipped for JPN).")
@click.option("--pages", "pages_spec", default=None, help="Optional 0-based page selection (e.g. '0,2-5').")
@click.option("--strict", is_flag=True, help="Exit with code 2 when any QA issues are found.")
@_PASS_STATE
@_handle_errors
def text_qa(state: _CliState, target_lang: str, pages_spec: Optional[str], strict: bool) -> None:
    """Audit translated project regions for empty translations and residual Japanese kana."""
    from cli_anything.manga_translator.core.project import parse_pages_spec

    proj = _require_project(state)
    selected = parse_pages_spec(pages_spec, len(proj.get("pages") or [])) if pages_spec else None
    report = audit_project_translations(proj, target_lang=target_lang, page_indices=selected)
    lines = [
        f"QA audit ({report['target_lang']}): checked {report['regions_checked']} regions across {report['pages_checked']} pages",
        f"  empty_translation={report['empty_count']}, residual_kana={report['residual_kana_count']}, total_issues={report['total_issues']}",
    ]
    for issue in (report.get("issues") or [])[:20]:
        kind = issue.get("kind", "")
        pidx = issue.get("page_index")
        rid = issue.get("region_id")
        if kind == "residual_kana":
            lines.append(
                f"  - [P{pidx}#{rid}] residual_kana ({','.join(issue.get('kana_matches') or [])}): {issue.get('translation', '')}"
            )
        else:
            lines.append(f"  - [P{pidx}#{rid}] empty_translation (src: {issue.get('source', '')})")
    if len(report.get("issues") or []) > 20:
        lines.append(f"  ... and {len(report['issues']) - 20} more issues (use --json for full list)")
    _emit(state, report, "\n".join(lines))
    if strict and not report.get("ok") and not state.repl_mode:
        sys.exit(2)


# ---------------------------------------------------------------------------
# translate group (GemLatch)
# ---------------------------------------------------------------------------

@cli.group()
def translate() -> None:
    """Delegate translation through GemLatch with zero API popups."""


@translate.command("check-gemlatch")
@click.option("--port", type=int, default=3006, show_default=True)
@_PASS_STATE
@_handle_errors
def translate_check_gemlatch(state: _CliState, port: int) -> None:
    """Verify local GemLatch gateway health (bypasses system proxies)."""
    res = check_gemlatch_health(port=port)
    _emit(state, res, f"GemLatch health ok={res['ok']} url={res['url']}")
    if not res["ok"] and not state.repl_mode:
        sys.exit(int(res.get("exit_code") or 10))


@translate.command("check-api")
@click.option("--api-provider", type=click.Choice(["openai", "gemini", "sakura"]), default=None, help="Override desktop API provider.")
@click.option("--api-model", default=None, help="Override desktop API model.")
@click.option("--api-base", default=None, help="Override desktop API base URL.")
@_PASS_STATE
@_handle_errors
def translate_check_api(
    state: _CliState,
    api_provider: Optional[str],
    api_model: Optional[str],
    api_base: Optional[str],
) -> None:
    """Inspect resolved desktop MTU API configuration (sanitized, never prints keys)."""
    res = inspect_api_config(provider=api_provider, model=api_model, base_url=api_base)
    _emit(
        state,
        res,
        f"API config ok={res['ok']} provider={res['provider']} model={res['model']} "
        f"base={res['base_url']} slots={res['slot_count']} has_key={res['has_api_key']}",
    )
    if not res["ok"] and not state.repl_mode:
        sys.exit(2)


@translate.command("api")
@click.option("--pages", "pages_spec", default=None, help="Page subset expression.")
@click.option("--target-lang", default="CHS", show_default=True)
@click.option("--prompt-file", type=click.Path(exists=True, dir_okay=False), default=None)
@click.option("--batch-regions", type=int, default=150, show_default=True)
@click.option("--batch-pages", type=int, default=5, show_default=True)
@click.option("--timeout-sec", type=int, default=180, show_default=True)
@click.option("--max-retries", type=int, default=3, show_default=True)
@click.option("--semantic-linebreak/--no-semantic-linebreak", default=None)
@click.option("--multimodal/--no-multimodal", default=False, show_default=True)
@click.option("--glossary", "glossary_file", default=None)
@click.option("--extract-glossary/--no-extract-glossary", default=None)
@click.option("--save-glossary/--no-save-glossary", default=False, show_default=True)
@click.option("--save-glossary-name", default=None)
@click.option("--api-provider", type=click.Choice(["openai", "gemini", "sakura"]), default=None)
@click.option("--api-model", default=None)
@click.option("--api-base", default=None)
@click.option("--context-size", type=int, default=None, help="Previous translated pages to include as multi-turn context (defaults to config.json cli.context_size).")
@click.option("--all", "include_all", is_flag=True, help="Re-translate regions that already have translations.")
@click.option("--no-apply", is_flag=True, help="Return translated TSV/JSON without writing page JSONs.")
@click.option("--keep-original-txt", is_flag=True, help="Keep originals/*_original.txt after apply.")
@_PASS_STATE
@_handle_errors
def translate_api_cmd(
    state: _CliState,
    pages_spec: Optional[str],
    target_lang: str,
    prompt_file: Optional[str],
    batch_regions: int,
    batch_pages: int,
    timeout_sec: int,
    max_retries: int,
    semantic_linebreak: Optional[bool],
    multimodal: bool,
    glossary_file: Optional[str],
    extract_glossary: Optional[bool],
    save_glossary: bool,
    save_glossary_name: Optional[str],
    api_provider: Optional[str],
    api_model: Optional[str],
    api_base: Optional[str],
    context_size: Optional[int],
    include_all: bool,
    no_apply: bool,
    keep_original_txt: bool,
) -> None:
    """Export manifest, translate via desktop-configured API in batches, and apply."""
    proj = _require_project(state)
    manifest = export_manifest(
        proj,
        pages_spec=pages_spec,
        untranslated_only=not include_all,
        dedup=True,
        skip_punct=True,
    )
    batch_apply_receipts: list[dict[str, Any]] = []
    snapshot_taken = False

    def _apply_batch_immediately(
        batch_idx: int,
        total_batches: int,
        batch_patch: dict[str, Any],
        missing_info: dict[str, Any],
    ) -> None:
        nonlocal snapshot_taken
        if no_apply or state.dry_run:
            return
        has_any = bool(batch_patch.get("dedup")) or any(
            bool(v) for v in (batch_patch.get("pages") or {}).values()
        )
        if not has_any:
            return
        receipt = apply_translations(
            proj,
            batch_patch,
            keep_original_txt=keep_original_txt,
            session=state.session if not snapshot_taken else None,
            postprocess=True,
        )
        snapshot_taken = True
        state.session.mark_modified(True)
        batch_apply_receipts.append(receipt)
        click.echo(
            f"[api batch {batch_idx}/{total_batches}] applied {receipt['regions_updated']} regions "
            f"across {receipt['pages_updated']} pages (missing={missing_info.get('missing_count', 0)})",
            err=True,
        )

    trans_res = translate_via_api(
        proj,
        manifest,
        target_lang=target_lang,
        prompt_file=prompt_file,
        batch_regions=batch_regions,
        batch_pages=batch_pages,
        max_retries=max_retries,
        timeout_sec=timeout_sec,
        on_batch_done=_apply_batch_immediately,
        semantic_linebreak=semantic_linebreak,
        multimodal=multimodal,
        glossary_file=glossary_file,
        extract_glossary=extract_glossary,
        save_glossary=save_glossary,
        save_glossary_name=save_glossary_name,
        api_provider=api_provider,
        api_model=api_model,
        api_base=api_base,
        context_size=context_size,
    )
    if not no_apply and not state.dry_run:
        trans_res["batch_apply_receipts"] = batch_apply_receipts
        trans_res["apply"] = {
            "ok": True,
            "batches_applied": len(batch_apply_receipts),
            "regions_updated": sum(r.get("regions_updated", 0) for r in batch_apply_receipts),
        }
    _emit(
        state,
        trans_res,
        f"API ({trans_res['provider']}/{trans_res['model']}) translated {trans_res['translated_dedup']} dedup + "
        f"{trans_res['translated_regions']} regions in {trans_res['batches']} batches "
        f"(missing={trans_res['missing']['missing_count']}).",
    )


@translate.command("gemlatch")
@click.option("--pages", "pages_spec", default=None, help="Page subset expression.")
@click.option("--target-lang", default="CHS", show_default=True)
@click.option("--prompt-file", type=click.Path(exists=True, dir_okay=False), default=None)
@click.option("--batch-regions", type=int, default=150, show_default=True)
@click.option("--port", type=int, default=3006, show_default=True)
@click.option("--cdp-port", type=int, default=9333, show_default=True)
@click.option("--mention", default="Gemlatch", show_default=True)
@click.option("--web-model", default=None)
@click.option("--ui-mode", default=None)
@click.option("--gemlatch-bin", default=None)
@click.option("--timeout-sec", type=int, default=600, show_default=True)
@click.option("--max-retries", type=int, default=3, show_default=True)
@click.option("--batch-pages", type=int, default=5, show_default=True, help="Number of pages per GemLatch batch (auto-falls back to 1 page at a time on failure/refusal).")
@click.option("--prompt-refresh-every", type=int, default=30, show_default=True, help="Re-send guidelines/prompt every N batches (0 = first batch only).")
@click.option("--semantic-linebreak/--no-semantic-linebreak", default=None, help="Include [BR] semantic line-break rules (defaults to config.json).")
@click.option("--multimodal/--no-multimodal", default=False, show_default=True, help="Attach resized manga page image(s) to Gemini Web for visual context.")
@click.option("--delete-old-chat/--no-delete-old-chat", default=True, show_default=True, help="Delete the previous GemLatch-created Gemini chat from sidebar when opening a new chat.")
@click.option("--all", "include_all", is_flag=True, help="Re-translate regions that already have translations.")
@click.option("--no-apply", is_flag=True, help="Return translated TSV/JSON without writing page JSONs.")
@click.option("--keep-original-txt", is_flag=True, help="Keep originals/*_original.txt after apply.")
@_PASS_STATE
@_handle_errors
def translate_gemlatch_cmd(
    state: _CliState,
    pages_spec: Optional[str],
    target_lang: str,
    prompt_file: Optional[str],
    batch_regions: int,
    port: int,
    cdp_port: int,
    mention: str,
    web_model: Optional[str],
    ui_mode: Optional[str],
    gemlatch_bin: Optional[str],
    timeout_sec: int,
    max_retries: int,
    batch_pages: int,
    prompt_refresh_every: int,
    semantic_linebreak: Optional[bool],
    multimodal: bool,
    delete_old_chat: bool,
    include_all: bool,
    no_apply: bool,
    keep_original_txt: bool,
) -> None:
    """Export manifest, translate via GemLatch batches, retry missing lines, and apply."""
    proj = _require_project(state)
    manifest = export_manifest(
        proj,
        pages_spec=pages_spec,
        untranslated_only=not include_all,
        dedup=True,
        skip_punct=True,
    )
    batch_apply_receipts: list[dict[str, Any]] = []
    snapshot_taken = False

    def _apply_batch_immediately(
        batch_idx: int,
        total_batches: int,
        batch_patch: dict[str, Any],
        missing_info: dict[str, Any],
    ) -> None:
        nonlocal snapshot_taken
        if no_apply or state.dry_run:
            return
        has_any = bool(batch_patch.get("dedup")) or any(
            bool(v) for v in (batch_patch.get("pages") or {}).values()
        )
        if not has_any:
            return
        receipt = apply_translations(
            proj,
            batch_patch,
            keep_original_txt=keep_original_txt,
            session=state.session if not snapshot_taken else None,
        )
        snapshot_taken = True
        state.session.mark_modified(True)
        batch_apply_receipts.append(receipt)
        click.echo(
            f"[batch {batch_idx}/{total_batches}] applied {receipt['regions_updated']} regions "
            f"across {receipt['pages_updated']} pages (missing={missing_info.get('missing_count', 0)})",
            err=True,
        )

    trans_res = translate_via_gemlatch(
        proj,
        manifest,
        target_lang=target_lang,
        prompt_file=prompt_file,
        batch_regions=batch_regions,
        cdp_port=cdp_port,
        port=port,
        mention=mention,
        web_model=web_model,
        ui_mode=ui_mode,
        timeout_sec=timeout_sec,
        max_retries=max_retries,
        gemlatch_bin=gemlatch_bin,
        on_batch_done=_apply_batch_immediately,
        prompt_refresh_every=prompt_refresh_every,
        semantic_linebreak=semantic_linebreak,
        multimodal=multimodal,
        delete_old_chat=delete_old_chat,
        batch_pages=batch_pages,
    )
    if not no_apply and not state.dry_run:
        trans_res["batch_apply_receipts"] = batch_apply_receipts
        trans_res["apply"] = {
            "ok": True,
            "batches_applied": len(batch_apply_receipts),
            "regions_updated": sum(r.get("regions_updated", 0) for r in batch_apply_receipts),
            "pages_updated": len({
                p for r in batch_apply_receipts for p in (r.get("updated_pages") or [])
            }) if any("updated_pages" in r for r in batch_apply_receipts) else max(
                (r.get("pages_updated", 0) for r in batch_apply_receipts), default=0
            ),
        }
    _emit(
        state,
        trans_res,
        f"GemLatch translated {trans_res['translated_dedup']} dedup + {trans_res['translated_regions']} regions "
        f"in {trans_res['batches']} batches (missing={trans_res['missing']['missing_count']}).",
    )


@translate.command("agent-submit")
@click.argument("translated_source")
@click.option("--skip-missing", is_flag=True, help="Proceed even if some regions are missing in this batch.")
@_PASS_STATE
@_handle_errors
def translate_agent_submit_cmd(
    state: _CliState,
    translated_source: str,
    skip_missing: bool,
) -> None:
    """Submit Agent-translated Compact TSV for the active batch, render completed pages, and advance."""
    proj = _require_project(state)
    if translated_source == "-":
        raw_text = sys.stdin.read()
    else:
        src_path = Path(translated_source).expanduser()
        if src_path.is_file():
            raw_text = src_path.read_text(encoding="utf-8")
        else:
            raise FileNotFoundError(f"Translated TSV file not found: {src_path}")
    res = submit_agent_batch(proj, raw_text, skip_missing=skip_missing)
    _emit(
        state,
        res,
        f"Agent batch status={res.get('status')} batch={res.get('batch_index', '-')}/{res.get('total_batches', '-')}",
    )


@translate.command("agent-next")
@_PASS_STATE
@_handle_errors
def translate_agent_next_cmd(state: _CliState) -> None:
    """Show or resume the active batch in an Agent self-translation session."""
    proj = _require_project(state)
    res = get_current_agent_batch(proj)
    _emit(
        state,
        res,
        f"Agent batch status={res.get('status')} batch={res.get('batch_index', '-')}/{res.get('total_batches', '-')} tsv={res.get('source_tsv_file', '')}",
    )


@translate.command("agent-abort")
@click.option("--save-glossary/--no-save-glossary", default=None, help="Override whether to persist session glossary on abort.")
@_PASS_STATE
@_handle_errors
def translate_agent_abort_cmd(state: _CliState, save_glossary: Optional[bool]) -> None:
    """Abort the active Agent self-translation session and clean up temporary files."""
    proj = _require_project(state)
    res = abort_agent_session(proj, save_glossary_override=save_glossary)
    _emit(state, res, f"Agent session aborted (saved_glossary={res.get('saved_glossary_path') or 'none'})")


@translate.command("agent-status")
@_PASS_STATE
@_handle_errors
def translate_agent_status_cmd(state: _CliState) -> None:
    """Show Agent self-translation session progress and GPU daemon status."""
    from cli_anything.manga_translator.core.agent_translator import get_agent_status

    proj = _require_project(state)
    res = get_agent_status(proj)
    _emit(
        state,
        res,
        f"Agent status active={res.get('active_session')} daemon_running={res.get('daemon_running')} "
        f"batch={res.get('current_batch_index', 0)}/{res.get('total_batches', 0)}",
    )


# ---------------------------------------------------------------------------
# region group
# ---------------------------------------------------------------------------

@cli.group()
def region() -> None:
    """Inspect, edit, or delete individual text regions inside a page JSON."""


@region.command("list")
@click.argument("page_index", type=int)
@_PASS_STATE
@_handle_errors
def region_list(state: _CliState, page_index: int) -> None:
    """List text regions for ``PAGE_INDEX`` (stripped of masks and overlays)."""
    proj = _require_project(state)
    json_path = _resolve_page_json_path(proj, page_index)
    if not json_path.is_file():
        raise FileNotFoundError(f"Page JSON not found: {json_path}")
    with open(json_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    entry = next(iter(data.values()))
    regions = entry.get("regions", []) if isinstance(entry, dict) else entry
    compact = [
        {
            "id": idx,
            "text": r.get("text", ""),
            "translation": r.get("translation", ""),
            "font_family": r.get("font_family"),
            "direction": r.get("direction"),
        }
        for idx, r in enumerate(regions)
        if isinstance(r, dict)
    ]
    payload = {"ok": True, "page_index": page_index, "count": len(compact), "regions": compact}
    if state.json_mode:
        _emit(state, payload)
    else:
        rows = [[str(r["id"]), str(r["text"])[:28], str(r["translation"])[:28]] for r in compact]
        state.skin.table(["ID", "Source", "Translation"], rows)


@region.command("set")
@click.argument("page_index", type=int)
@click.argument("region_id", type=int)
@click.option("--text", "src_text", default=None, help="Update source OCR text.")
@click.option("--translation", default=None, help="Update translated text.")
@click.option("--font-family", default=None)
@click.option("--font-size", type=int, default=None)
@click.option("--font-color", default=None)
@click.option("--stroke-color", default=None)
@click.option("--stroke-width", type=float, default=None)
@click.option("--line-spacing", type=float, default=None)
@click.option("--letter-spacing", type=float, default=None)
@click.option("--direction", default=None)
@click.option("--alignment", default=None)
@_PASS_STATE
@_handle_errors
def region_set(
    state: _CliState,
    page_index: int,
    region_id: int,
    src_text: Optional[str],
    translation: Optional[str],
    font_family: Optional[str],
    font_size: Optional[int],
    font_color: Optional[str],
    stroke_color: Optional[str],
    stroke_width: Optional[float],
    line_spacing: Optional[float],
    letter_spacing: Optional[float],
    direction: Optional[str],
    alignment: Optional[str],
) -> None:
    """Modify text or style attributes on a single region atomically."""
    proj = _require_project(state)
    json_path = _resolve_page_json_path(proj, page_index)
    if not json_path.is_file():
        raise FileNotFoundError(f"Page JSON not found: {json_path}")

    with open(json_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    image_key = next(iter(data.keys()))
    entry = data[image_key]
    regions = entry.get("regions", []) if isinstance(entry, dict) else entry
    if not (0 <= region_id < len(regions)) or not isinstance(regions[region_id], dict):
        raise IndexError(f"Region ID {region_id} out of range (0..{max(0, len(regions) - 1)}).")

    state.session.snapshot(f"region_set:{page_index}:{region_id}", page_files=[json_path])
    reg = regions[region_id]
    if src_text is not None:
        reg["text"] = src_text
    if translation is not None:
        reg["translation"] = translation.replace("\\n", "\n")

    style_patch = {
        k: v
        for k, v in {
            "font_family": font_family,
            "font_size": font_size,
            "font_color": font_color,
            "stroke_color": stroke_color,
            "stroke_width": stroke_width,
            "line_spacing": line_spacing,
            "letter_spacing": letter_spacing,
            "direction": direction,
            "alignment": alignment,
        }.items()
        if v is not None
    }
    if style_patch:
        apply_style_to_region(reg, style_patch)

    if not state.dry_run:
        _locked_save_json(json_path, data, ensure_ascii=False, indent=2)
    _emit(state, {"ok": True, "page_index": page_index, "region_id": region_id, "json_path": str(json_path)})


@region.command("delete")
@click.argument("page_index", type=int)
@click.argument("region_id", type=int)
@_PASS_STATE
@_handle_errors
def region_delete(state: _CliState, page_index: int, region_id: int) -> None:
    """Remove a text region from ``PAGE_INDEX``."""
    proj = _require_project(state)
    json_path = _resolve_page_json_path(proj, page_index)
    if not json_path.is_file():
        raise FileNotFoundError(f"Page JSON not found: {json_path}")

    with open(json_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    image_key = next(iter(data.keys()))
    entry = data[image_key]
    regions = entry.get("regions", []) if isinstance(entry, dict) else entry
    if not (0 <= region_id < len(regions)):
        raise IndexError(f"Region ID {region_id} out of range (0..{max(0, len(regions) - 1)}).")

    state.session.snapshot(f"region_delete:{page_index}:{region_id}", page_files=[json_path])
    deleted = regions.pop(region_id)
    if not state.dry_run:
        _locked_save_json(json_path, data, ensure_ascii=False, indent=2)
    state.session.mark_modified(True)
    _emit(
        state,
        {
            "ok": True,
            "page_index": page_index,
            "deleted_id": region_id,
            "deleted_text": deleted.get("text", "") if isinstance(deleted, dict) else "",
            "remaining": len(regions),
        },
    )


# ---------------------------------------------------------------------------
# style group
# ---------------------------------------------------------------------------

@cli.group()
def style() -> None:
    """Inspect and apply saved editor style presets."""


@style.command("list-presets")
@_PASS_STATE
@_handle_errors
def style_list_presets(state: _CliState) -> None:
    """List saved style presets from ``config/config.json``."""
    presets = load_style_presets()
    _emit(state, {"ok": True, "count": len(presets), "presets": presets})


@style.command("apply-preset")
@click.argument("page_index", type=int)
@click.argument("preset_name")
@click.option("--regions", "region_ids", default="", help="Comma-separated region IDs.")
@click.option("--all", "all_regions", is_flag=True, help="Apply preset to all regions on the page.")
@_PASS_STATE
@_handle_errors
def style_apply_preset(
    state: _CliState,
    page_index: int,
    preset_name: str,
    region_ids: str,
    all_regions: bool,
) -> None:
    """Apply a saved style preset to selected regions on ``PAGE_INDEX``."""
    proj = _require_project(state)
    json_path = _resolve_page_json_path(proj, page_index)
    presets = load_style_presets()
    ids = [int(x.strip()) for x in region_ids.split(",") if x.strip()]
    if not all_regions and not ids:
        raise click.UsageError("Specify --regions <id1,id2> or --all.")
    state.session.snapshot(f"style_apply:{page_index}:{preset_name}", page_files=[json_path])
    if state.dry_run:
        _emit(state, {"ok": True, "dry_run": True, "page_index": page_index, "preset": preset_name, "regions": ids, "all": all_regions})
        return
    res = apply_preset_to_page(json_path, ids, preset_name, presets, all_regions=all_regions)
    _emit(state, res, f"Applied preset '{preset_name}' to {res['regions_updated']} region(s).")


# ---------------------------------------------------------------------------
# render group
# ---------------------------------------------------------------------------

@cli.group()
def render() -> None:
    """Run inpainting and final image rendering through MangaTranslator."""


@render.command("presets")
@_PASS_STATE
@_handle_errors
def render_presets(state: _CliState) -> None:
    """List available render/export presets."""
    items = list(EXPORT_PRESETS.values())
    if state.json_mode:
        _emit(state, {"ok": True, "presets": items})
    else:
        rows = [[p["name"], p["description"]] for p in items]
        state.skin.table(["Preset", "Description"], rows)


@render.command("inpaint")
@click.argument("inputs", nargs=-1, required=False)
@click.option("--pages", "pages_spec", default=None)
@click.option("--overwrite/--no-overwrite", default=True, show_default=True)
@click.option("--timeout-sec", type=int, default=3600, show_default=True)
@_PASS_STATE
@_handle_errors
def render_inpaint(
    state: _CliState,
    inputs: tuple[str, ...],
    pages_spec: Optional[str],
    overwrite: bool,
    timeout_sec: int,
) -> None:
    """Erase text using existing ``mask_raw`` fast path (or full ``inpaint_only``)."""
    proj = _require_or_auto_project(state, inputs)
    state.session.snapshot("render_inpaint")
    res = run_inpaint(proj, pages_spec=pages_spec, overwrite=overwrite, timeout_sec=timeout_sec)
    _emit(state, res, f"Inpaint ok={res['ok']} processed={res['processed']} failed={res['failed']} log={res['log_file']}")


@render.command("run")
@click.argument("inputs", nargs=-1, required=False)
@click.option("--preset", default="chinese_png", show_default=True)
@click.option("--output-dir", default=None, type=click.Path(file_okay=False))
@click.option("--format", "output_format", default=None)
@click.option("--pages", "pages_spec", default=None)
@click.option("--overwrite/--no-overwrite", default=True, show_default=True)
@click.option("--timeout-sec", type=int, default=3600, show_default=True)
@_PASS_STATE
@_handle_errors
def render_run(
    state: _CliState,
    inputs: tuple[str, ...],
    preset: str,
    output_dir: Optional[str],
    output_format: Optional[str],
    pages_spec: Optional[str],
    overwrite: bool,
    timeout_sec: int,
) -> None:
    """Render translated pages via ``MangaTranslator`` ``load_text`` mode."""
    proj = _require_or_auto_project(state, inputs)
    state.session.snapshot("render_run")
    res = render_pages(
        proj,
        preset=preset,
        output_dir=output_dir,
        output_format=output_format,
        pages_spec=pages_spec,
        overwrite=overwrite,
        timeout_sec=timeout_sec,
    )
    _emit(state, res, f"Render ok={res['ok']} processed={res['processed']} failed={res['failed']} log={res['log_file']}")


# ---------------------------------------------------------------------------
# pipeline group
# ---------------------------------------------------------------------------

@cli.group()
def pipeline() -> None:
    """Run end-to-end extract -> translate -> inpaint -> render pipelines."""


@pipeline.command("run")
@click.argument("inputs", nargs=-1, required=False)
@click.option("--via", "--mode", "via", type=click.Choice(["gemlatch", "agent", "api", "cmd", "builtin"]), default="gemlatch", show_default=True)
@click.option("--self-translate/--no-self-translate", default=False, show_default=True, help="Translate directly by the calling AI Agent without GemLatch (mutually exclusive with --via gemlatch / --via api).")
@click.option("--api-provider", type=click.Choice(["openai", "gemini", "sakura"]), default=None, help="Override desktop API provider for --via api (defaults to config/config.json + .env).")
@click.option("--api-model", default=None, help="Override desktop API model for --via api.")
@click.option("--api-base", default=None, help="Override desktop API base URL for --via api.")
@click.option("--target-lang", default="CHS", show_default=True)
@click.option("--prompt-file", type=click.Path(exists=True, dir_okay=False), default=None)
@click.option("--translate-cmd", default=None, help="External command for --via cmd (reads TSV from stdin, outputs translated TSV to stdout).")
@click.option("--batch-regions", type=int, default=150, show_default=True)
@click.option("--preset", default="chinese_png", show_default=True)
@click.option("--output-dir", default=None, type=click.Path(file_okay=False))
@click.option("--inpaint/--no-inpaint", default=True, show_default=True, help="Run mask-reuse inpainting before render.")
@click.option("--render/--no-render", "render_enabled", default=True, show_default=True, help="Render final translated images.")
@click.option("--concurrent/--no-concurrent", default=True, show_default=True, help="Enable page-level concurrent Extract <-> Translate <-> Render pipeline.")
@click.option("--pages", "pages_spec", default=None)
@click.option("--port", type=int, default=3006, show_default=True)
@click.option("--cdp-port", type=int, default=9333, show_default=True)
@click.option("--mention", default="Gemlatch", show_default=True)
@click.option("--web-model", default=None)
@click.option("--ui-mode", default=None)
@click.option("--gemlatch-bin", default=None)
@click.option("--max-retries", type=int, default=3, show_default=True)
@click.option("--batch-pages", type=int, default=5, show_default=True, help="Number of pages per GemLatch batch (auto-falls back to 1 page at a time on failure/refusal).")
@click.option("--skip-on-refusal/--no-skip-on-refusal", default=True, show_default=True)
@click.option("--prompt-refresh-every", type=int, default=30, show_default=True, help="Re-send guidelines/prompt every N batches (0 = first batch only).")
@click.option("--semantic-linebreak/--no-semantic-linebreak", default=None, help="Include [BR] semantic line-break rules (defaults to config.json).")
@click.option("--multimodal/--no-multimodal", default=False, show_default=True, help="Attach resized manga page image(s) to Gemini Web for visual context.")
@click.option("--multimodal-max-size", type=int, default=1280, show_default=True)
@click.option("--delete-old-chat/--no-delete-old-chat", default=True, show_default=True, help="Delete the previous GemLatch-created Gemini chat from sidebar when opening a new chat.")
@click.option("--glossary", "glossary_file", default=None, help="Optional glossary name (in dict/glossaries/) or file path; defaults to empty.")
@click.option("--extract-glossary/--no-extract-glossary", default=None, help="Auto-extract proper nouns/names during translation (defaults to config.json).")
@click.option("--save-glossary/--no-save-glossary", default=False, show_default=True, help="Persist extracted session glossary to dict/glossaries/ after translation (default: discard on finish).")
@click.option("--save-glossary-name", default=None, help="Target glossary filename when --save-glossary is enabled (defaults to manga folder name).")
@click.option("--timeout-sec", type=int, default=3600, show_default=True)
@click.option("--gemlatch-timeout-sec", type=int, default=600, show_default=True)
@click.option("--daemon-idle-timeout", type=int, default=600, show_default=True, help="Idle seconds before Agent GPU daemon auto-shuts down (0 = disable).")
@click.option("--context-size", type=int, default=None, help="Previous translated pages to include as context (defaults to config.json cli.context_size).")
@click.option("--overwrite/--no-overwrite", default=True, show_default=True)
@_PASS_STATE
@_handle_errors
def pipeline_run(
    state: _CliState,
    inputs: tuple[str, ...],
    via: str,
    self_translate: bool,
    api_provider: Optional[str],
    api_model: Optional[str],
    api_base: Optional[str],
    target_lang: str,
    prompt_file: Optional[str],
    translate_cmd: Optional[str],
    batch_regions: int,
    preset: str,
    output_dir: Optional[str],
    inpaint: bool,
    render_enabled: bool,
    concurrent: bool,
    pages_spec: Optional[str],
    port: int,
    cdp_port: int,
    mention: str,
    web_model: Optional[str],
    ui_mode: Optional[str],
    gemlatch_bin: Optional[str],
    max_retries: int,
    batch_pages: int,
    skip_on_refusal: bool,
    prompt_refresh_every: int,
    semantic_linebreak: Optional[bool],
    multimodal: bool,
    multimodal_max_size: int,
    delete_old_chat: bool,
    glossary_file: Optional[str],
    extract_glossary: Optional[bool],
    save_glossary: bool,
    save_glossary_name: Optional[str],
    timeout_sec: int,
    gemlatch_timeout_sec: int,
    daemon_idle_timeout: int,
    context_size: Optional[int],
    overwrite: bool,
) -> None:
    """Execute the full automated manga translation workflow."""
    ctx = click.get_current_context()
    cli_cfg = load_cli_config()

    def _from_cli(param_name: str) -> bool:
        return ctx.get_parameter_source(param_name) == ParameterSource.COMMANDLINE

    def _pick(param_name: str, current_val: Any, cfg_key: Optional[str] = None) -> Any:
        if _from_cli(param_name):
            return current_val
        key = cfg_key or param_name
        if key in cli_cfg and cli_cfg[key] is not None:
            return cli_cfg[key]
        return current_val

    via_from_cli = _from_cli("via")
    self_from_cli = _from_cli("self_translate")
    raw_via = via if via_from_cli else str(cli_cfg.get("via", via))
    raw_self = self_translate if self_from_cli else bool(cli_cfg.get("self_translate", self_translate))

    explicit_gl_opts = [
        name for name in GEMLATCH_ONLY_OPTIONS if _from_cli(name)
    ]
    try:
        effective_via, _effective_self = validate_cli_mode_exclusivity(
            via=raw_via,
            self_translate=raw_self,
            via_from_cli=via_from_cli,
            self_translate_from_cli=self_from_cli,
            explicit_gemlatch_opts=explicit_gl_opts,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc), ctx=ctx) from exc

    target_lang = _pick("target_lang", target_lang)
    prompt_file = _pick("prompt_file", prompt_file)
    batch_regions = int(_pick("batch_regions", batch_regions))
    preset = str(_pick("preset", preset))
    inpaint = bool(_pick("inpaint", inpaint))
    render_enabled = bool(_pick("render_enabled", render_enabled, "render"))
    concurrent = bool(_pick("concurrent", concurrent))
    port = int(_pick("port", port))
    cdp_port = int(_pick("cdp_port", cdp_port))
    mention = str(_pick("mention", mention))
    web_model = _pick("web_model", web_model)
    ui_mode = _pick("ui_mode", ui_mode)
    gemlatch_bin = _pick("gemlatch_bin", gemlatch_bin)
    max_retries = int(_pick("max_retries", max_retries))
    batch_pages = int(_pick("batch_pages", batch_pages))
    skip_on_refusal = bool(_pick("skip_on_refusal", skip_on_refusal))
    prompt_refresh_every = int(_pick("prompt_refresh_every", prompt_refresh_every))
    semantic_linebreak = _pick("semantic_linebreak", semantic_linebreak)
    multimodal = bool(_pick("multimodal", multimodal))
    multimodal_max_size = int(_pick("multimodal_max_size", multimodal_max_size))
    delete_old_chat = bool(_pick("delete_old_chat", delete_old_chat))
    glossary_file = _pick("glossary_file", glossary_file, "glossary")
    extract_glossary = _pick("extract_glossary", extract_glossary)
    save_glossary = bool(_pick("save_glossary", save_glossary))
    save_glossary_name = _pick("save_glossary_name", save_glossary_name)
    timeout_sec = int(_pick("timeout_sec", timeout_sec))
    gemlatch_timeout_sec = int(_pick("gemlatch_timeout_sec", gemlatch_timeout_sec))
    daemon_idle_timeout = int(_pick("daemon_idle_timeout", daemon_idle_timeout))
    context_size = _pick("context_size", context_size)
    api_provider = _pick("api_provider", api_provider)
    api_model = _pick("api_model", api_model)
    api_base = _pick("api_base", api_base)
    overwrite = bool(_pick("overwrite", overwrite))

    proj = _require_or_auto_project(state, inputs)
    state.session.snapshot(f"pipeline_run:{effective_via}")
    res = run_pipeline(
        proj,
        via=effective_via,
        target_lang=target_lang,
        prompt_file=prompt_file,
        translate_cmd=translate_cmd,
        batch_regions=batch_regions,
        preset=preset,
        output_dir=output_dir,
        inpaint=inpaint,
        no_render=not render_enabled,
        pages_spec=pages_spec,
        cdp_port=cdp_port,
        port=port,
        mention=mention,
        web_model=web_model,
        ui_mode=ui_mode,
        gemlatch_bin=gemlatch_bin,
        max_retries=max_retries,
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
        concurrent=concurrent,
        timeout_sec=timeout_sec,
        gemlatch_timeout_sec=gemlatch_timeout_sec,
        daemon_idle_timeout=daemon_idle_timeout,
        context_size=int(context_size) if context_size is not None else None,
        api_provider=api_provider,
        api_model=api_model,
        api_base=api_base,
        overwrite=overwrite,
    )
    stages_keys = list((res.get("stages") or {}).keys())
    extra = f"status={res['status']}" if "status" in res else f"stages={stages_keys}"
    _emit(state, res, f"Pipeline ({effective_via}) ok={res['ok']} {extra}")


# ---------------------------------------------------------------------------
# glossary group
# ---------------------------------------------------------------------------

@cli.group()
def glossary() -> None:
    """List, inspect, and delete standalone glossary files under dict/glossaries/."""


@glossary.command("list")
@_PASS_STATE
@_handle_errors
def glossary_list(state: _CliState) -> None:
    """List available glossaries under ``dict/glossaries/``."""
    items = list_glossary_files()
    payload = {"ok": True, "glossaries": items}
    if state.json_mode:
        _emit(state, payload)
    else:
        rows = [[g["name"], g["filename"], str(g["term_count"])] for g in items]
        state.skin.table(["Name", "File", "Terms"], rows)


@glossary.command("show")
@click.argument("name")
@_PASS_STATE
@_handle_errors
def glossary_show(state: _CliState, name: str) -> None:
    """Display the contents of a glossary file."""
    path = resolve_glossary_path(name, for_save=False)
    data = load_glossary_file(path)
    payload = {"ok": True, "name": path.stem, "path": str(path), "glossary": data}
    _emit(state, payload)


@glossary.command("delete")
@click.argument("name")
@_PASS_STATE
@_handle_errors
def glossary_delete(state: _CliState, name: str) -> None:
    """Delete a glossary file from ``dict/glossaries/``."""
    path = resolve_glossary_path(name, for_save=False)
    if not path.is_file():
        raise FileNotFoundError(f"Glossary file not found: {path}")
    path.unlink()
    _emit(state, {"ok": True, "deleted": str(path)}, f"Deleted glossary {path}")


# ---------------------------------------------------------------------------
# session group
# ---------------------------------------------------------------------------

@cli.group()
def session() -> None:
    """Inspect session status and undo/redo history."""


@session.command("status")
@_PASS_STATE
@_handle_errors
def session_status(state: _CliState) -> None:
    """Report active project path, modified flag, and undo/redo depths."""
    payload = {
        "ok": True,
        "has_project": state.session.has_project(),
        "project_path": str(state.session.project_path) if state.session.project_path else None,
        "modified": state.session._modified,
        "undo_depth": len(state.session.undo_stack),
        "redo_depth": len(state.session.redo_stack),
    }
    _emit(state, payload)


@session.command("undo")
@_PASS_STATE
@_handle_errors
def session_undo(state: _CliState) -> None:
    """Undo the most recent state change in the current session."""
    res = state.session.undo()
    _emit(state, res)


@session.command("redo")
@_PASS_STATE
@_handle_errors
def session_redo(state: _CliState) -> None:
    """Redo the most recently undone change in the current session."""
    res = state.session.redo()
    _emit(state, res)


@session.command("history")
@_PASS_STATE
@_handle_errors
def session_history(state: _CliState) -> None:
    """Show undo and redo stack entries."""
    _emit(state, {"ok": True, **state.session.history()})


# ---------------------------------------------------------------------------
# Environment diagnostics (doctor)
# ---------------------------------------------------------------------------

@cli.command("doctor")
@click.option("--no-api", is_flag=True, help="Skip desktop API configuration check.")
@click.option("--no-gemlatch", is_flag=True, help="Skip GemLatch gateway connectivity check.")
@_PASS_STATE
@_handle_errors
def doctor_cmd(state: _CliState, no_api: bool, no_gemlatch: bool) -> None:
    """Inspect Python/CUDA, packages, configs, models, API, and GemLatch health."""
    report = run_doctor(check_api=not no_api, check_gemlatch=not no_gemlatch)
    _emit(state, report, format_doctor_report(report))
    if not report.get("ok") and not state.repl_mode:
        sys.exit(2)


# ---------------------------------------------------------------------------
# REPL
# ---------------------------------------------------------------------------

@cli.command("repl")
@_PASS_STATE
def repl(state: _CliState) -> None:
    """Start the interactive terminal shell powered by ``ReplSkin``."""
    state.repl_mode = True
    skin = state.skin
    skin.print_banner()
    commands_help = {
        "project new|open|save|info|status|profiles": "Manage manga translation projects",
        "config show|set|unset": "Edit runtime config overrides",
        "extract run": "Detect, OCR, and generate refined masks",
        "text export|apply|qa": "Export Compact TSV, apply patches, or run QA audit",
        "doctor": "Check Python/CUDA, packages, configs, API, and GemLatch health",
        "translate check-gemlatch|gemlatch": "Delegate translation via GemLatch",
        "region list|set|delete": "Inspect or edit page text regions",
        "style list-presets|apply-preset": "Manage saved editor style presets",
        "render inpaint|run|presets": "Inpaint and render final pages",
        "pipeline run": "Run full extract -> translate -> render pipeline",
        "session status|undo|redo|history": "Inspect session undo/redo stack",
        "help": "Show this help message",
        "quit / exit": "Exit the REPL",
    }
    try:
        pt_session = skin.create_prompt_session()
    except Exception:
        pt_session = None
    try:
        while True:
            proj_name = state.session.project.get("name", "") if state.session.project else ""
            try:
                line = skin.get_input(
                    pt_session,
                    project_name=proj_name,
                    modified=state.session._modified,
                )
            except (EOFError, KeyboardInterrupt):
                break
            if not line:
                continue
            low = line.lower()
            if low in {"quit", "exit", "q"}:
                break
            if low in {"help", "?"}:
                skin.help(commands_help)
                continue
            try:
                args = shlex.split(line, posix=(sys.platform != "win32"))
            except ValueError as exc:
                skin.error(f"Parse error: {exc}")
                continue
            try:
                cli.main(args=args, standalone_mode=False, obj=state)
            except SystemExit:
                continue
            except click.ClickException as exc:
                skin.error(exc.format_message())
            except Exception as exc:
                skin.error(str(exc))
    finally:
        state.repl_mode = False
        skin.print_goodbye()


def main() -> None:
    """Console script entry point for ``manga-translator-ui-cli``."""
    _ensure_utf8_stdio()
    cli(obj=_CliState())


if __name__ == "__main__":
    main()
