"""Pure synthetic unit tests for manga-translator-ui-cli (no GPU or network)."""

from __future__ import annotations

import json
import sys
import threading
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from cli_anything.manga_translator import manga_translator_cli as cli_mod
from cli_anything.manga_translator.core import export as export_mod
from cli_anything.manga_translator.core import gemlatch_translator as gl_mod
from cli_anything.manga_translator.core.manifest import (
    apply_translations,
    export_manifest,
    is_punctuation_only,
    parse_patch_text,
)
from cli_anything.manga_translator.core.project import (
    create_project,
    list_profiles,
    open_project,
    parse_pages_spec,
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
from cli_anything.manga_translator.utils.manga_backend import _RUNNER_SCRIPT


def _write_dummy_image(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    return path


def _write_page_json(
    img_path: Path,
    regions: list[dict[str, Any]],
    *,
    mask_raw: str = "BASE64_MASK_DATA",
    paint_overlay: str = "PAINT_LAYER",
    paste_overlays: list[dict[str, Any]] | None = None,
    skip_font_scaling: bool = True,
) -> Path:
    json_path = img_path.parent / "manga_translator_work" / "json" / f"{img_path.stem}_translations.json"
    json_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        str(img_path.resolve()): {
            "regions": regions,
            "mask_raw": mask_raw,
            "mask_is_refined": True,
            "paint_overlay": paint_overlay,
            "stamp_overlay": "STAMP_LAYER",
            "paste_overlays": paste_overlays if paste_overlays is not None else [{"id": "ov1"}],
            "skip_font_scaling": skip_font_scaling,
            "skip_text_replacements": True,
        }
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return json_path


def _make_two_page_workspace(tmp_path: Path) -> tuple[dict[str, Any], Path, Path, Path, Path]:
    ch_dir = tmp_path / "ch01"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    j0 = _write_page_json(
        p0,
        [
            {"text": "おはよう", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": "…！？", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": "一行目\n二行目", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
        ],
    )
    j1 = _write_page_json(
        p1,
        [
            {"text": "おはよう", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": "行くぞ", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
        ],
    )
    proj = create_project([str(ch_dir)], profile="default")
    return proj, p0, p1, j0, j1


# ---------------------------------------------------------------------------
# project.py tests (7)
# ---------------------------------------------------------------------------


def test_project_create_save_open_roundtrip(tmp_path: Path) -> None:
    ch_dir = tmp_path / "vol1"
    _write_dummy_image(ch_dir / "01.png")
    proj_file = tmp_path / "proj.json"

    proj = create_project([str(ch_dir)], name="Vol1", profile="default")
    save_project(proj, proj_file)
    reopened = open_project(proj_file)

    assert reopened["schema_version"] == 1
    assert reopened["name"] == "Vol1"
    assert len(reopened["pages"]) == 1
    info = project_info(reopened, proj_file)
    assert info["page_count"] == 1
    assert info["status_counts"] == {"pending": 1}


def test_project_natural_sort_order(tmp_path: Path) -> None:
    ch_dir = tmp_path / "chapter"
    for name in ("10.png", "2.png", "1.png", "20.png", "3.jpg"):
        _write_dummy_image(ch_dir / name)

    proj = create_project([str(ch_dir)])
    names = [Path(p["image_path"]).name for p in proj["pages"]]
    assert names == ["1.png", "2.png", "3.jpg", "10.png", "20.png"]


def test_project_skips_chinese_and_work_subdirs(tmp_path: Path) -> None:
    ch_dir = tmp_path / "chapter"
    _write_dummy_image(ch_dir / "01.png")
    _write_dummy_image(ch_dir / "Chinese" / "01.png")
    _write_dummy_image(ch_dir / "chinese" / "02.png")
    _write_dummy_image(ch_dir / "manga_translator_work" / "inpainted" / "01_inpainted.png")
    _write_dummy_image(ch_dir / ".git" / "hidden.png")

    proj = create_project([str(ch_dir)])
    assert [Path(p["image_path"]).name for p in proj["pages"]] == ["01.png"]


def test_project_allows_chinese_as_direct_root(tmp_path: Path) -> None:
    cn_dir = tmp_path / "chapter" / "Chinese"
    _write_dummy_image(cn_dir / "01.png")
    _write_dummy_image(cn_dir / "02.png")

    proj = create_project([str(cn_dir)])
    assert [Path(p["image_path"]).name for p in proj["pages"]] == ["01.png", "02.png"]


def test_project_list_profiles_and_unknown_profile(tmp_path: Path) -> None:
    profiles = list_profiles()
    names = {p["name"] for p in profiles}
    assert {"default", "hayai_fast", "baberu_jp", "hq_blur"}.issubset(names)

    ch_dir = tmp_path / "ch"
    _write_dummy_image(ch_dir / "1.png")
    with pytest.raises(ValueError, match="Unknown profile"):
        create_project([str(ch_dir)], profile="nonexistent_profile")


def test_project_parse_pages_spec() -> None:
    assert parse_pages_spec(None, 4) == [0, 1, 2, 3]
    assert parse_pages_spec("", 4) == [0, 1, 2, 3]
    assert parse_pages_spec("2,0,1-2", 5) == [0, 1, 2]
    assert parse_pages_spec("3-1", 5) == [1, 2, 3]
    with pytest.raises(ValueError, match="matched no valid pages"):
        parse_pages_spec("9,10", 3)


def test_project_refresh_statuses(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch"
    p0 = _write_dummy_image(ch_dir / "1.png")
    proj = create_project([str(ch_dir)])
    assert proj["pages"][0]["status"] == "pending"

    _write_page_json(p0, [{"text": "A", "translation": ""}, {"text": "B", "translation": ""}])
    refresh_project_pages(proj)
    assert proj["pages"][0]["status"] == "extracted"

    _write_page_json(p0, [{"text": "A", "translation": "甲"}, {"text": "B", "translation": ""}])
    refresh_project_pages(proj)
    assert proj["pages"][0]["status"] == "partial"

    _write_page_json(p0, [{"text": "A", "translation": "甲"}, {"text": "B", "translation": "乙"}])
    refresh_project_pages(proj)
    assert proj["pages"][0]["status"] == "translated"

    _write_dummy_image(ch_dir / "Chinese" / "1.png")
    refresh_project_pages(proj)
    assert proj["pages"][0]["status"] == "rendered"


# ---------------------------------------------------------------------------
# session.py tests (4)
# ---------------------------------------------------------------------------


def test_session_snapshot_undo_redo_project_state(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch"
    _write_dummy_image(ch_dir / "1.png")
    proj = create_project([str(ch_dir)])
    sess = Session(proj, tmp_path / "proj.json")

    sess.snapshot("set_profile")
    sess.project["profile"] = "hayai_fast"
    assert sess.history()["undo"][0]["label"] == "set_profile"

    undo_res = sess.undo()
    assert undo_res["ok"] is True
    assert sess.project["profile"] == "default"

    redo_res = sess.redo()
    assert redo_res["ok"] is True
    assert sess.project["profile"] == "hayai_fast"


def test_session_undo_redo_restores_page_json_and_preserves_masks(tmp_path: Path) -> None:
    proj, _p0, _p1, j0, _j1 = _make_two_page_workspace(tmp_path)
    sess = Session(proj, tmp_path / "proj.json")

    sess.snapshot("edit_text", page_files=[j0])
    data = json.loads(j0.read_text(encoding="utf-8"))
    entry = next(iter(data.values()))
    entry["regions"][0]["translation"] = "早上好"
    _locked_save_json(j0, data)

    undo_res = sess.undo()
    assert undo_res["ok"] is True
    restored = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))
    assert restored["regions"][0]["translation"] == ""
    assert restored["mask_raw"] == "BASE64_MASK_DATA"
    assert restored["paint_overlay"] == "PAINT_LAYER"

    redo_res = sess.redo()
    assert redo_res["ok"] is True
    reapplied = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))
    assert reapplied["regions"][0]["translation"] == "早上好"


def test_session_undo_restores_deleted_region(tmp_path: Path) -> None:
    proj, _p0, _p1, j0, _j1 = _make_two_page_workspace(tmp_path)
    sess = Session(proj, tmp_path / "proj.json")

    before = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"]
    assert len(before) == 3

    sess.snapshot("region_delete:0:1", page_files=[j0])
    data = json.loads(j0.read_text(encoding="utf-8"))
    entry = next(iter(data.values()))
    entry["regions"].pop(1)
    _locked_save_json(j0, data)

    after_del = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"]
    assert len(after_del) == 2

    undo_res = sess.undo()
    assert undo_res["ok"] is True
    restored_entry = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))
    assert restored_entry["regions"] == before
    assert restored_entry["mask_raw"] == "BASE64_MASK_DATA"

    redo_res = sess.redo()
    assert redo_res["ok"] is True
    redeleted = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"]
    assert len(redeleted) == 2


def test_locked_save_json_atomic_and_concurrent(tmp_path: Path) -> None:
    target = tmp_path / "concurrent.json"
    errors: list[Exception] = []

    def writer(idx: int) -> None:
        try:
            for step in range(8):
                payload = {"worker": idx, "step": step, "items": list(range(step + 1))}
                _locked_save_json(target, payload, ensure_ascii=False, indent=2)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    loaded = json.loads(target.read_text(encoding="utf-8"))
    assert "worker" in loaded and "step" in loaded and isinstance(loaded["items"], list)


# ---------------------------------------------------------------------------
# manifest.py tests (9)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("…", True),
        ("！？", True),
        ("♡", True),
        ("01", True),
        ("——", True),
        ("♪★", True),
        ("   ", True),
        ("おはよう", False),
        ("你好", False),
        ("Hello!", False),
        ("01a", False),
    ],
)
def test_is_punctuation_only_cases(text: str, expected: bool) -> None:
    assert is_punctuation_only(text) is expected


def test_export_manifest_strips_masks_and_overlays(tmp_path: Path) -> None:
    proj, *_ = _make_two_page_workspace(tmp_path)
    manifest = export_manifest(proj)
    serialized = json.dumps(manifest, ensure_ascii=False)
    for forbidden in ("mask_raw", "BASE64_MASK_DATA", "paint_overlay", "PAINT_LAYER", "paste_overlays"):
        assert forbidden not in serialized


def test_export_manifest_dedup_pool_and_punct_passthrough(tmp_path: Path) -> None:
    proj, *_ = _make_two_page_workspace(tmp_path)
    manifest = export_manifest(proj)
    assert manifest["dedup_count"] == 1
    assert manifest["dedup_saved_regions"] == 1
    assert manifest["dedup_texts"] == {"D0": "おはよう"}
    assert manifest["dedup_map"] == {"D0": [[0, 0], [1, 0]]}
    assert manifest["punct_skipped"] == 1
    assert manifest["punct_passthrough"] == {"0:1": "…！？"}
    assert "#D\nD0\tおはよう" in manifest["tsv"]
    assert "#P0" in manifest["tsv"]
    assert "#P1" in manifest["tsv"]


def test_export_manifest_untranslated_only_and_multiline_escape(tmp_path: Path) -> None:
    proj, _p0, _p1, j0, _j1 = _make_two_page_workspace(tmp_path)
    data = json.loads(j0.read_text(encoding="utf-8"))
    next(iter(data.values()))["regions"][2]["translation"] = "第一行\n第二行"
    j0.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    untrans = export_manifest(proj, untranslated_only=True)
    assert "一行目\\n二行目" not in untrans["tsv"]

    all_manifest = export_manifest(proj, untranslated_only=False)
    assert "2\t一行目\\n二行目" in all_manifest["tsv"]


def test_parse_patch_text_compact_tsv_with_style_column() -> None:
    raw = "#D\nD0\t早上好\n#P0\n2\t第一行\\n第二行\tbold_shout\n#P1\n1\t走吧\n"
    parsed = parse_patch_text(raw)
    assert parsed["dedup"]["D0"] == {"translation": "早上好"}
    assert parsed["pages"][0][2] == {"translation": "第一行\n第二行", "style_preset": "bold_shout"}
    assert parsed["pages"][1][1] == {"translation": "走吧"}


def test_parse_patch_text_json_formats() -> None:
    structured = json.dumps(
        {
            "dedup": {"D0": "早上好"},
            "pages": {"0": {"2": {"translation": "第一行\\n第二行"}}},
        }
    )
    p1 = parse_patch_text(structured)
    assert p1["dedup"]["D0"]["translation"] == "早上好"
    assert p1["pages"][0][2]["translation"] == "第一行\n第二行"

    list_fmt = json.dumps({"translations": [{"id": "D1", "translation": "嗯"}, {"id": "1:0", "translation": "出发"}]})
    p2 = parse_patch_text(list_fmt)
    assert p2["dedup"]["D1"]["translation"] == "嗯"
    assert p2["pages"][1][0]["translation"] == "出发"

    flat_fmt = json.dumps({"D0": "早", "0:1": "哎"})
    p3 = parse_patch_text(flat_fmt)
    assert p3["dedup"]["D0"]["translation"] == "早"
    assert p3["pages"][0][1]["translation"] == "哎"


def test_apply_translations_expands_dedup_and_punct_preserves_masks(tmp_path: Path) -> None:
    proj, _p0, _p1, j0, j1 = _make_two_page_workspace(tmp_path)
    export_manifest(proj)
    patch_obj = parse_patch_text("#D\nD0\t早上好\n#P0\n2\t第一行\\n第二行\temphasis\n#P1\n1\t走吧\n")
    receipt = apply_translations(
        proj,
        patch_obj,
        styles_presets={"emphasis": {"font_color": "#ff0000", "stroke_color": "#ffffff"}},
    )

    assert receipt["pages_updated"] == 2
    assert receipt["dedup_expanded"] == 2
    assert receipt["punct_filled"] == 1
    assert receipt["missing"] == []

    e0 = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))
    e1 = next(iter(json.loads(j1.read_text(encoding="utf-8")).values()))
    assert e0["regions"][0]["translation"] == "早上好"
    assert e0["regions"][1]["translation"] == "…！？"
    assert e0["regions"][2]["translation"] == "第一行\n第二行"
    assert e0["regions"][2]["fg_colors"] == [255, 0, 0]
    assert e0["regions"][2]["bg_colors"] == [255, 255, 255]
    assert e0["mask_raw"] == "BASE64_MASK_DATA"
    assert e0["paint_overlay"] == "PAINT_LAYER"
    assert e0["paste_overlays"] == [{"id": "ov1"}]
    assert e0["skip_font_scaling"] is False
    assert e1["regions"][0]["translation"] == "早上好"
    assert e1["regions"][1]["translation"] == "走吧"


def test_apply_translations_removes_original_txt_by_default(tmp_path: Path) -> None:
    proj, p0, _p1, _j0, _j1 = _make_two_page_workspace(tmp_path)
    orig_txt = p0.parent / "manga_translator_work" / "originals" / f"{p0.stem}_original.txt"
    orig_txt.parent.mkdir(parents=True, exist_ok=True)
    orig_txt.write_text("stale original", encoding="utf-8")

    export_manifest(proj)
    receipt = apply_translations(proj, parse_patch_text("#D\nD0\t早\n#P0\n2\t行\n#P1\n1\t走\n"))
    assert receipt["original_txt_removed"] == 1
    assert not orig_txt.exists()


def test_apply_translations_keep_original_txt_true(tmp_path: Path) -> None:
    proj, p0, _p1, _j0, _j1 = _make_two_page_workspace(tmp_path)
    orig_txt = p0.parent / "manga_translator_work" / "originals" / f"{p0.stem}_original.txt"
    orig_txt.parent.mkdir(parents=True, exist_ok=True)
    orig_txt.write_text("keep me", encoding="utf-8")

    export_manifest(proj)
    receipt = apply_translations(
        proj,
        parse_patch_text("#D\nD0\t早\n#P0\n2\t行\n#P1\n1\t走\n"),
        keep_original_txt=True,
    )
    assert receipt["original_txt_removed"] == 0
    assert orig_txt.exists()


# ---------------------------------------------------------------------------
# styles.py tests (4)
# ---------------------------------------------------------------------------


def test_load_style_presets_from_repo_config(tmp_path: Path) -> None:
    cfg = tmp_path / "config" / "config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps({"app": {"saved_style_presets": {"narrator": {"font_size": 28, "font_color": "#112233"}}}}),
        encoding="utf-8",
    )
    presets = load_style_presets(repo_root=tmp_path)
    assert "narrator" in presets
    assert presets["narrator"]["font_size"] == 28


def test_apply_style_to_region_syncs_hex_and_rgb_colors() -> None:
    reg: dict[str, Any] = {}
    apply_style_to_region(
        reg,
        {
            "font_color": "#336699",
            "bg_colors": [10, 20, 30],
            "direction": "竖排",
            "alignment": "Center",
            "stroke_width": 2.5,
        },
    )
    assert reg["font_color"] == "#336699"
    assert reg["fg_colors"] == [51, 102, 153]
    assert reg["stroke_color"] == "#0a141e"
    assert reg["bg_colors"] == [10, 20, 30]
    assert reg["direction"] == "vertical"
    assert reg["alignment"] == "center"
    assert reg["stroke_width"] == 2.5


def test_apply_preset_to_page_selected_and_all(tmp_path: Path) -> None:
    _proj, _p0, _p1, j0, _j1 = _make_two_page_workspace(tmp_path)
    presets = {"shout": {"font_color": "#ff0000", "font_size": 42}}

    res_sel = apply_preset_to_page(j0, [0], "shout", presets, all_regions=False)
    assert res_sel["regions_updated"] == 1
    regs = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"]
    assert regs[0]["fg_colors"] == [255, 0, 0]
    assert "fg_colors" not in regs[1]

    res_all = apply_preset_to_page(j0, [], "shout", presets, all_regions=True)
    assert res_all["regions_updated"] == 3
    regs_all = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"]
    assert all(r["font_size"] == 42 for r in regs_all)


def test_apply_preset_missing_raises(tmp_path: Path) -> None:
    _proj, _p0, _p1, j0, _j1 = _make_two_page_workspace(tmp_path)
    with pytest.raises(ValueError, match="not found"):
        apply_preset_to_page(j0, [0], "missing_preset", {})


# ---------------------------------------------------------------------------
# gemlatch_translator.py tests (8)
# ---------------------------------------------------------------------------


def test_slice_manifest_batches_keeps_whole_pages() -> None:
    manifest = {
        "entries": {
            "dedup": {"D0": "a"},
            "pages": {
                "0": [{"id": 0, "text": "b"}, {"id": 1, "text": "c"}],
                "1": [{"id": 0, "text": "d"}, {"id": 1, "text": "e"}],
            },
        }
    }
    batches = gl_mod.slice_manifest_batches(manifest, max_regions_per_batch=3)
    assert len(batches) == 2
    assert batches[0]["expected_dedup_ids"] == ["D0"]
    assert batches[0]["expected_page_regions"] == [[0, 0], [0, 1]]
    assert batches[1]["expected_page_regions"] == [[1, 0], [1, 1]]


def test_slice_manifest_batches_splits_oversized_page() -> None:
    manifest = {
        "entries": {
            "dedup": {},
            "pages": {"0": [{"id": i, "text": f"t{i}"} for i in range(5)]},
        }
    }
    batches = gl_mod.slice_manifest_batches(manifest, max_regions_per_batch=2)
    assert [b["region_count"] for b in batches] == [2, 2, 1]


def test_extract_translation_block_with_and_without_fences() -> None:
    bare = {"summary": "done\n<<<TRANSLATIONS_START>>>\n#P0\n0\t你好\n<<<TRANSLATIONS_END>>>\n"}
    assert gl_mod.extract_translation_block(bare) == "#P0\n0\t你好"

    fenced = {
        "web_reply": (
            "<<<TRANSLATIONS_START>>>\n"
            "```tsv\n#D\nD0\t早安\n```\n"
            "<<<TRANSLATIONS_END>>>"
        )
    }
    assert gl_mod.extract_translation_block(fenced) == "#D\nD0\t早安"
    assert gl_mod.extract_translation_block({"summary": "no markers here"}) is None


def test_find_missing_entries_detects_dedup_and_regions() -> None:
    batch = {
        "expected_dedup_ids": ["D0", "D1"],
        "expected_page_regions": [[0, 1], [0, 2]],
    }
    parsed = {
        "dedup": {"D0": {"translation": "早"}, "D1": {"translation": "  "}},
        "pages": {0: {1: {"translation": "好"}}},
    }
    missing = gl_mod.find_missing_entries(batch, parsed)
    assert missing == {
        "missing_dedup": ["D1"],
        "missing_regions": [[0, 2]],
        "missing_count": 2,
    }


def test_translate_via_gemlatch_batches_and_missing_retry(tmp_path: Path) -> None:
    fake_bin = tmp_path / "gemlatch"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    manifest = {
        "entries": {
            "dedup": {"D0": "おはよう"},
            "pages": {
                "0": [{"id": 1, "text": "ありがとう"}, {"id": 2, "text": "さようなら"}],
                "1": [{"id": 0, "text": "行くぞ"}],
            },
        }
    }
    recorded_cmds: list[list[str]] = []
    replies = [
        # Batch 1 omits region 2 intentionally -> triggers --continue retry.
        "<<<TRANSLATIONS_START>>>\n#D\nD0\t早上好\n#P0\n1\t谢谢\n<<<TRANSLATIONS_END>>>",
        # Retry fills missing region 2.
        "<<<TRANSLATIONS_START>>>\n#P0\n2\t再见\n<<<TRANSLATIONS_END>>>",
        # Batch 2 continues same chat.
        "<<<TRANSLATIONS_START>>>\n#P1\n0\t走吧\n<<<TRANSLATIONS_END>>>",
    ]

    def fake_run(cmd: list[str], **_kwargs: Any) -> types.SimpleNamespace:
        recorded_cmds.append(list(cmd))
        report_idx = cmd.index("--report-path") + 1
        report_path = Path(cmd[report_idx])
        summary_text = replies.pop(0)
        report_path.write_text(json.dumps({"summary": summary_text}, ensure_ascii=False), encoding="utf-8")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    with (
        patch.object(gl_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(gl_mod.subprocess, "run", side_effect=fake_run),
    ):
        result = gl_mod.translate_via_gemlatch(
            {"glossary": {"おはよう": "早上好"}},
            manifest,
            batch_regions=3,
            max_retries=2,
            gemlatch_bin=str(fake_bin),
        )

    assert len(recorded_cmds) == 3
    assert "--new-chat" in recorded_cmds[0] and "--mention" in recorded_cmds[0]
    assert "--new-chat" in recorded_cmds[1] and "--mention" in recorded_cmds[1] and "--continue" not in recorded_cmds[1]
    assert "--continue" in recorded_cmds[2] and "--new-chat" not in recorded_cmds[2]
    assert result["batches"] == 2
    assert result["missing"]["missing_count"] == 0
    assert result["patch"]["dedup"]["D0"]["translation"] == "早上好"
    assert result["patch"]["pages"][0][2]["translation"] == "再见"
    assert result["patch"]["pages"][1][0]["translation"] == "走吧"


def test_translate_via_gemlatch_gateway_unreachable_exit_10() -> None:
    with patch.object(
        gl_mod,
        "check_gemlatch_health",
        return_value={"ok": False, "error": "gateway_unreachable", "detail": "refused"},
    ):
        with pytest.raises(gl_mod.GemlatchError) as exc_info:
            gl_mod.translate_via_gemlatch({}, {"entries": {"dedup": {}, "pages": {}}})
    assert exc_info.value.exit_code == 10
    assert exc_info.value.error == "gateway_unreachable"


def test_translate_via_gemlatch_needs_human_exit_4(tmp_path: Path) -> None:
    fake_bin = tmp_path / "gemlatch"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    manifest = {"entries": {"dedup": {}, "pages": {"0": [{"id": 0, "text": "テスト"}]}}}

    fake_proc = types.SimpleNamespace(returncode=4, stdout="", stderr="login required")
    with (
        patch.object(gl_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(gl_mod.subprocess, "run", return_value=fake_proc),
    ):
        with pytest.raises(gl_mod.GemlatchError) as exc_info:
            gl_mod.translate_via_gemlatch({}, manifest, gemlatch_bin=str(fake_bin))
    assert exc_info.value.exit_code == 4
    assert exc_info.value.error == "needs_human"


def test_load_prompt_instructions_yaml_json_txt(tmp_path: Path) -> None:
    txt_file = tmp_path / "rules.txt"
    txt_file.write_text("  Keep tone natural.  ", encoding="utf-8")
    assert gl_mod.load_prompt_instructions(str(txt_file)) == "Keep tone natural."

    json_file = tmp_path / "rules.json"
    json_file.write_text(json.dumps({"style": "casual"}), encoding="utf-8")
    assert '"style": "casual"' in gl_mod.load_prompt_instructions(str(json_file))

    yaml_file = tmp_path / "rules.yaml"
    yaml_file.write_text("style: witty\nnotes: Keep honorifics\n", encoding="utf-8")
    loaded_yaml = gl_mod.load_prompt_instructions(str(yaml_file))
    assert "witty" in loaded_yaml and "honorifics" in loaded_yaml


# ---------------------------------------------------------------------------
# manga_backend.py & export.py hardening tests (3)
# ---------------------------------------------------------------------------


def test_backend_runner_checks_translation_error_before_error() -> None:
    compile(_RUNNER_SCRIPT, "<backend_runner>", "exec")
    expr = 'getattr(ctx, "translation_error", None) or getattr(ctx, "error", None)'
    assert expr in _RUNNER_SCRIPT

    assert eval(expr, {"ctx": types.SimpleNamespace(translation_error="tr_err", error=None)}) == "tr_err"
    assert eval(expr, {"ctx": types.SimpleNamespace(translation_error=None, error="gen_err")}) == "gen_err"
    assert eval(expr, {"ctx": types.SimpleNamespace(translation_error=None, error=None)}) is None


def test_run_pipeline_cmd_mode_stdin_stdout(tmp_path: Path) -> None:
    proj, _p0, _p1, j0, j1 = _make_two_page_workspace(tmp_path)
    translator_py = tmp_path / "fake_tr.py"
    translator_py.write_text(
        "import sys\n"
        "text = sys.stdin.buffer.read().decode('utf-8')\n"
        "out = []\n"
        "for line in text.splitlines():\n"
        "    if '\\t' in line:\n"
        "        k, v = line.split('\\t', 1)\n"
        "        out.append(f'{k}\\tZH:{v}')\n"
        "    else:\n"
        "        out.append(line)\n"
        "sys.stdout.buffer.write('\\n'.join(out).encode('utf-8'))\n",
        encoding="utf-8",
    )
    cmd = f'"{sys.executable}" "{translator_py}"'

    with patch.object(export_mod, "run_extract", return_value={"ok": True, "processed": 2, "failed": 0, "log_file": ""}):
        res = export_mod.run_pipeline(proj, via="cmd", translate_cmd=cmd, no_render=True)

    assert res["ok"] is True
    assert res["stages"]["translate_cmd"]["ok"] is True
    assert res["stages"]["apply"]["regions_updated"] == 4
    e0 = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))
    e1 = next(iter(json.loads(j1.read_text(encoding="utf-8")).values()))
    assert e0["regions"][0]["translation"] == "ZH:おはよう"
    assert e0["regions"][1]["translation"] == "…！？"
    assert e1["regions"][0]["translation"] == "ZH:おはよう"
    assert e1["regions"][1]["translation"] == "ZH:行くぞ"


def test_run_pipeline_cmd_mode_handoff_without_cmd(tmp_path: Path) -> None:
    proj, *_ = _make_two_page_workspace(tmp_path)
    with patch.object(export_mod, "run_extract", return_value={"ok": True, "processed": 2, "failed": 0, "log_file": ""}):
        res = export_mod.run_pipeline(proj, via="cmd", no_render=True)

    assert res["ok"] is True
    tsv_path = Path(res["stages"]["cmd_handoff"]["tsv_path"])
    assert tsv_path.is_file()
    assert "#D" in res["tsv"]


# ---------------------------------------------------------------------------
# manga_translator_cli.py tests (9)
# ---------------------------------------------------------------------------


def test_cli_help_lists_all_command_groups() -> None:
    runner = CliRunner()
    res = runner.invoke(cli_mod.cli, ["--help"])
    assert res.exit_code == 0
    for grp in ("project", "config", "extract", "translate", "text", "region", "style", "render", "pipeline", "session", "repl"):
        assert grp in res.output


def test_cli_project_new_info_status_profiles_json(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch01"
    _write_dummy_image(ch_dir / "1.png")
    proj_file = tmp_path / "proj.json"
    runner = CliRunner()

    r_new = runner.invoke(cli_mod.cli, ["--json", "project", "new", str(ch_dir), "-o", str(proj_file)])
    assert r_new.exit_code == 0
    assert json.loads(r_new.output)["page_count"] == 1

    r_info = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "project", "info"])
    assert r_info.exit_code == 0
    assert json.loads(r_info.output)["ok"] is True

    r_status = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "project", "status"])
    assert r_status.exit_code == 0
    assert json.loads(r_status.output)["pages"][0]["status"] == "pending"

    r_prof = runner.invoke(cli_mod.cli, ["--json", "project", "profiles"])
    assert r_prof.exit_code == 0
    assert len(json.loads(r_prof.output)["profiles"]) >= 4


def test_cli_config_set_unset_autosave_and_dry_run(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch01"
    _write_dummy_image(ch_dir / "1.png")
    proj_file = tmp_path / "proj.json"
    runner = CliRunner()

    runner.invoke(cli_mod.cli, ["--json", "project", "new", str(ch_dir), "-o", str(proj_file)])

    r_set = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "config", "set", "ocr.ocr", "baberu_ocr"])
    assert r_set.exit_code == 0
    assert json.loads(proj_file.read_text(encoding="utf-8"))["config_overrides"]["ocr"]["ocr"] == "baberu_ocr"

    r_dry = runner.invoke(
        cli_mod.cli,
        ["--json", "--dry-run", "--project", str(proj_file), "config", "set", "ocr.ocr", "should_not_save"],
    )
    assert r_dry.exit_code == 0
    assert json.loads(proj_file.read_text(encoding="utf-8"))["config_overrides"]["ocr"]["ocr"] == "baberu_ocr"

    r_unset = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "config", "unset", "ocr.ocr"])
    assert r_unset.exit_code == 0
    assert json.loads(r_unset.output)["removed"] is True
    assert "ocr" not in json.loads(proj_file.read_text(encoding="utf-8"))["config_overrides"].get("ocr", {})


def test_cli_text_export_output_json_compact_receipt(tmp_path: Path) -> None:
    proj, *_ = _make_two_page_workspace(tmp_path)
    proj_file = tmp_path / "proj.json"
    save_project(proj, proj_file)
    out_tsv = tmp_path / "manifest.tsv"
    runner = CliRunner()

    r_file = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "text", "export", "-o", str(out_tsv)])
    assert r_file.exit_code == 0
    receipt = json.loads(r_file.output)
    assert set(receipt.keys()) == {
        "ok",
        "output_file",
        "pages",
        "total_candidates",
        "dedup_count",
        "dedup_saved_regions",
        "punct_skipped",
    }
    assert "tsv" not in receipt and "entries" not in receipt
    assert out_tsv.is_file()

    r_full = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "text", "export"])
    assert r_full.exit_code == 0
    full_payload = json.loads(r_full.output)
    assert "tsv" in full_payload and "entries" in full_payload


def test_cli_text_export_and_apply_stdin(tmp_path: Path) -> None:
    proj, _p0, _p1, j0, j1 = _make_two_page_workspace(tmp_path)
    proj_file = tmp_path / "proj.json"
    save_project(proj, proj_file)
    runner = CliRunner()

    r_exp = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "text", "export"])
    assert r_exp.exit_code == 0

    patch_tsv = "#D\nD0\t早安\n#P0\n2\t一行\\n二行\n#P1\n1\t走咯\n"
    r_app = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "text", "apply", "-"], input=patch_tsv)
    assert r_app.exit_code == 0
    assert json.loads(r_app.output)["regions_updated"] == 4

    e0 = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))
    e1 = next(iter(json.loads(j1.read_text(encoding="utf-8")).values()))
    assert e0["regions"][0]["translation"] == "早安"
    assert e1["regions"][1]["translation"] == "走咯"


def test_cli_text_apply_missing_file_errors(tmp_path: Path) -> None:
    proj, *_ = _make_two_page_workspace(tmp_path)
    proj_file = tmp_path / "proj.json"
    save_project(proj, proj_file)
    runner = CliRunner()

    res = runner.invoke(
        cli_mod.cli,
        ["--json", "--project", str(proj_file), "text", "apply", str(tmp_path / "does_not_exist.tsv")],
    )
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert payload["error"] == "FileNotFoundError"


def test_cli_region_set_delete_and_session_undo(tmp_path: Path) -> None:
    proj, _p0, _p1, j0, _j1 = _make_two_page_workspace(tmp_path)
    proj_file = tmp_path / "proj.json"
    save_project(proj, proj_file)
    runner = CliRunner()

    state = cli_mod._CliState()
    state.json_mode = True
    state.project_path = proj_file
    state.session.set_project(open_project(proj_file), proj_file, modified=False)

    r_set = runner.invoke(cli_mod.cli, ["region", "set", "0", "0", "--translation", "你好"], obj=state)
    assert r_set.exit_code == 0
    assert next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"][0]["translation"] == "你好"

    r_del = runner.invoke(cli_mod.cli, ["region", "delete", "0", "1"], obj=state)
    assert r_del.exit_code == 0
    assert len(next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"]) == 2

    r_undo = runner.invoke(cli_mod.cli, ["session", "undo"], obj=state)
    assert r_undo.exit_code == 0
    restored = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))
    assert len(restored["regions"]) == 3
    assert restored["regions"][0]["translation"] == "你好"
    assert restored["regions"][1]["text"] == "…！？"


def test_cli_auto_project_creation_on_inputs(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_auto"
    img = _write_dummy_image(ch_dir / "1.png")
    auto_proj = ch_dir / "manga_translator_work" / "cli_project.json"
    runner = CliRunner()
    fake_stage = {"ok": True, "processed": 1, "failed": 0, "log_file": "dummy.log", "items": []}
    fake_pipe = {"ok": True, "via": "gemlatch", "stages": {"extract": fake_stage}}

    with (
        patch.object(cli_mod, "run_extract", return_value=fake_stage),
        patch.object(cli_mod, "run_inpaint", return_value=fake_stage),
        patch.object(cli_mod, "render_pages", return_value=fake_stage),
        patch.object(cli_mod, "run_pipeline", return_value=fake_pipe),
    ):
        r_ext = runner.invoke(cli_mod.cli, ["--json", "extract", "run", str(img)])
        assert r_ext.exit_code == 0
        assert auto_proj.is_file()

        r_inp = runner.invoke(cli_mod.cli, ["--json", "render", "inpaint", str(ch_dir)])
        assert r_inp.exit_code == 0

        r_rnd = runner.invoke(cli_mod.cli, ["--json", "render", "run", str(ch_dir)])
        assert r_rnd.exit_code == 0

        r_pip = runner.invoke(cli_mod.cli, ["--json", "pipeline", "run", str(ch_dir), "--via", "gemlatch", "--no-render"])
        assert r_pip.exit_code == 0


def test_cli_pipeline_run_passes_translate_cmd(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_cmd"
    _write_dummy_image(ch_dir / "1.png")
    proj_file = tmp_path / "proj.json"
    runner = CliRunner()
    runner.invoke(cli_mod.cli, ["--json", "project", "new", str(ch_dir), "-o", str(proj_file)])

    with patch.object(
        cli_mod,
        "run_pipeline",
        return_value={"ok": True, "via": "cmd", "stages": {}},
    ) as mock_pipe:
        res = runner.invoke(
            cli_mod.cli,
            [
                "--json",
                "--project",
                str(proj_file),
                "pipeline",
                "run",
                "--via",
                "cmd",
                "--translate-cmd",
                "python my_tr.py",
                "--no-render",
            ],
        )

    assert res.exit_code == 0
    assert mock_pipe.call_args.kwargs["translate_cmd"] == "python my_tr.py"


class _FakeWorker:
    def __init__(self, events: list[tuple[str, int, float]], p0_entered_gl: threading.Event, p1_extracted: threading.Event, pages: list[dict[str, Any]]) -> None:
        self._events = events
        self._p0_entered_gl = p0_entered_gl
        self._p1_extracted = p1_extracted
        self._pages = pages

    def __enter__(self) -> "_FakeWorker":
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
        img = Path(image_paths[0])
        pidx = 0 if img.stem == "1" else 1
        t = threading.Event()
        import time as _t
        self._events.append((f"{stage}_start", pidx, _t.monotonic()))
        if stage == "extract":
            if pidx == 0:
                # Wait briefly or proceed; p0 goes to GL.
                pass
            else:
                # Ensure p0 is already in GL before p1 finishes extracting.
                self._p0_entered_gl.wait(timeout=2.0)
            jp = _write_page_json(
                img,
                [{"text": f"台詞_{pidx}", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}],
            )
            self._pages[pidx]["json_path"] = str(jp)
            if pidx == 1:
                self._p1_extracted.set()
            self._events.append((f"{stage}_end", pidx, _t.monotonic()))
            return {"ok": True, "items": [{"json_path": str(jp)}]}
        if stage == "inpaint":
            self._events.append((f"{stage}_end", pidx, _t.monotonic()))
            return {"ok": True, "items": [{"inpainted_path": str(img)}]}
        if stage == "render":
            out_dir = img.parent / "Chinese"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_file = out_dir / f"{img.stem}.png"
            out_file.write_bytes(b"PNG")
            self._events.append((f"{stage}_end", pidx, _t.monotonic()))
            return {"ok": True, "items": [{"output_path": str(out_file)}]}
        return {"ok": True, "items": []}


def test_concurrent_pipeline_overlap_and_cache(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_conc"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    proj = create_project([str(ch_dir)], profile="default")

    events: list[tuple[str, int, float]] = []
    p0_entered_gl = threading.Event()
    p1_extracted = threading.Event()
    call_count = 0
    lock = threading.Lock()

    def fake_invoke(binary: str, task_text: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal call_count
        import time as _t
        with lock:
            call_count += 1
            n = call_count
        if n == 1:
            p0_entered_gl.set()
            self_wait = p1_extracted.wait(timeout=2.0)
            assert self_wait, "Expected GPU to extract page 1 while page 0 is in GemLatch"
            events.append(("gl_p0", 0, _t.monotonic()))
            tsv = "<<<TRANSLATIONS_START>>>\n#P0\n0\t你好世界\n<<<TRANSLATIONS_END>>>"
        else:
            events.append(("gl_p1", 1, _t.monotonic()))
            tsv = "<<<TRANSLATIONS_START>>>\n#P1\n0\t你好世界\n<<<TRANSLATIONS_END>>>"
        return {"summary": tsv}

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        res = export_mod.run_concurrent_pipeline(
            proj,
            preset="chinese_png",
            inpaint=True,
            worker_factory=lambda: _FakeWorker(events, p0_entered_gl, p1_extracted, proj["pages"]),
            invoke_gemlatch_fn=fake_invoke,
        )

    assert res["ok"] is True
    assert res["extracted_pages"] == 2
    assert res["translated_pages"] == 2
    assert res["rendered_pages"] == 2
    assert call_count == 2


def test_concurrent_pipeline_retry_fresh_chat_and_guidelines(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_retry"
    p0 = _write_dummy_image(ch_dir / "1.png")
    _write_page_json(p0, [{"text": "テスト", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")
    proj["glossary"] = {"テスト": "测试"}

    invocations: list[tuple[bool, str]] = []

    def fake_invoke(binary: str, task_text: str, **kwargs: Any) -> dict[str, Any]:
        invocations.append((bool(kwargs.get("continue_chat")), task_text))
        if len(invocations) == 1:
            return {"summary": "no block"}
        return {"summary": "<<<TRANSLATIONS_START>>>\n#P0\n0\t测试\n<<<TRANSLATIONS_END>>>"}

    class _NoExtractWorker:
        def __enter__(self) -> "_NoExtractWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            if stage == "render":
                out = Path(image_paths[0]).parent / "Chinese" / "1.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PNG")
                return {"ok": True, "items": [{"output_path": str(out)}]}
            return {"ok": True, "items": [{"inpainted_path": image_paths[0]}]}

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        res = export_mod.run_concurrent_pipeline(
            proj,
            preset="chinese_png",
            max_retries=2,
            worker_factory=_NoExtractWorker,
            invoke_gemlatch_fn=fake_invoke,
        )

    assert res["ok"] is True
    assert len(invocations) == 2
    retry_continue_chat, retry_prompt = invocations[1]
    assert retry_continue_chat is False
    assert "GLOSSARY:" in retry_prompt
    assert "テスト => 测试" in retry_prompt


def test_concurrent_pipeline_refusal_skip_does_not_stall(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_refusal"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    _write_page_json(p0, [{"text": "NG", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [{"text": "OK", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    def fake_invoke(binary: str, task_text: str, **kwargs: Any) -> dict[str, Any]:
        if "#P0" in task_text:
            return {"summary": "I cannot fulfill this request due to safety policy."}
        return {"summary": "<<<TRANSLATIONS_START>>>\n#P1\n0\t好的\n<<<TRANSLATIONS_END>>>"}

    class _NoExtractWorker:
        def __init__(self) -> None:
            self.stages: list[tuple[str, str]] = []
        def __enter__(self) -> "_NoExtractWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            stem = Path(image_paths[0]).stem
            self.stages.append((stage, stem))
            if stage == "render":
                out = Path(image_paths[0]).parent / "Chinese" / f"{stem}.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PNG")
                return {"ok": True, "items": [{"output_path": str(out)}]}
            return {"ok": True, "items": [{"inpainted_path": image_paths[0]}]}

    worker_holder: list[_NoExtractWorker] = []

    def _factory() -> _NoExtractWorker:
        w = _NoExtractWorker()
        worker_holder.append(w)
        return w

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        res = export_mod.run_concurrent_pipeline(
            proj,
            preset="chinese_png",
            max_retries=1,
            skip_on_refusal=True,
            worker_factory=_factory,
            invoke_gemlatch_fn=fake_invoke,
        )

    assert res["ok"] is True
    assert len(res["skipped_pages"]) == 1
    assert res["skipped_pages"][0]["page"] == 0
    assert res["rendered_pages"] == 1
    assert ("render", "1") not in worker_holder[0].stages
    assert ("inpaint", "1") not in worker_holder[0].stages
    assert ("render", "2") in worker_holder[0].stages


def test_concurrent_pipeline_inpaint_with_no_render(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_inpaint_only"
    p0 = _write_dummy_image(ch_dir / "1.png")
    _write_page_json(p0, [{"text": "台词", "translation": "台词", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    calls: list[str] = []

    class _InpaintWorker:
        def __enter__(self) -> "_InpaintWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            calls.append(stage)
            return {"ok": True, "items": [{"inpainted_path": image_paths[0]}]}

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        res = export_mod.run_concurrent_pipeline(
            proj,
            preset="chinese_png",
            inpaint=True,
            no_render=True,
            worker_factory=_InpaintWorker,
            invoke_gemlatch_fn=lambda *a, **kw: {"summary": ""},
        )

    assert res["ok"] is True
    assert calls == ["inpaint"]
    assert res["rendered_pages"] == 0


def test_concurrent_pipeline_stage_failures_recorded(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_fail"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    _write_page_json(p1, [{"text": "待翻", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    class _FailWorker:
        def __enter__(self) -> "_FailWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            if stage == "extract":
                return {"ok": False, "error": "extract boom", "items": []}
            if stage == "render":
                return {"ok": False, "error": "render boom", "items": []}
            return {"ok": True, "items": []}

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        res = export_mod.run_concurrent_pipeline(
            proj,
            preset="chinese_png",
            worker_factory=_FailWorker,
            invoke_gemlatch_fn=lambda *a, **kw: {"summary": "<<<TRANSLATIONS_START>>>\n#P1\n0\t已翻\n<<<TRANSLATIONS_END>>>"},
        )

    assert res["ok"] is False
    assert res["extracted_pages"] == 0
    assert res["rendered_pages"] == 0
    assert any(f["stage"] == "extract" and f["page"] == 0 for f in res["failed_pages"])
    assert any(f["stage"] == "render" and f["page"] == 1 for f in res["failed_pages"])


def test_run_pipeline_serial_gemlatch_forwards_params_and_logs(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_serial"
    p0 = _write_dummy_image(ch_dir / "1.png")
    _write_page_json(p0, [{"text": "原文", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    captured: dict[str, Any] = {}

    def fake_translate_via_gemlatch(project: Any, manifest: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "batches": 1,
            "translated_dedup": 1,
            "translated_regions": 1,
            "missing": [],
            "skipped_batches": [{"batch": 0, "reason": "refusal"}],
            "log_file": str(tmp_path / "gemlatch.jsonl"),
            "patch": {"dedup": {}, "pages": {}},
        }

    with (
        patch.object(export_mod, "run_extract", return_value={"ok": True, "processed": 1, "items": []}),
        patch.object(export_mod, "translate_via_gemlatch", side_effect=fake_translate_via_gemlatch),
        patch.object(export_mod, "apply_translations", return_value={"ok": True}),
    ):
        summary = export_mod.run_pipeline(
            proj,
            via="gemlatch",
            concurrent=False,
            no_render=True,
            skip_on_refusal=False,
            multimodal_max_size=960,
            delete_old_chat=False,
        )

    assert captured["skip_on_refusal"] is False
    assert captured["multimodal_max_size"] == 960
    assert captured["delete_old_chat"] is False
    assert summary["stages"]["translate_gemlatch"]["skipped_batches"] == [{"batch": 0, "reason": "refusal"}]
    assert summary["stages"]["translate_gemlatch"]["log_file"] == str(tmp_path / "gemlatch.jsonl")
    assert summary["log_file"] == str(tmp_path / "gemlatch.jsonl")


def test_concurrent_pipeline_gpu_exception_exits_translator_promptly(tmp_path: Path) -> None:
    import time

    ch_dir = tmp_path / "ch_boom"
    _write_dummy_image(ch_dir / "1.png")
    proj = create_project([str(ch_dir)], profile="default")

    class _BoomWorker:
        def __enter__(self) -> "_BoomWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("gpu crashed")

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        t0 = time.monotonic()
        try:
            export_mod.run_concurrent_pipeline(
                proj,
                preset="chinese_png",
                worker_factory=_BoomWorker,
                invoke_gemlatch_fn=lambda *a, **kw: {"summary": ""},
            )
            assert False, "expected RuntimeError"
        except RuntimeError as exc:
            assert "gpu crashed" in str(exc)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0


def test_concurrent_pipeline_resume_skips_extracted_and_translated(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_resume"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    p2 = _write_dummy_image(ch_dir / "3.png")
    _write_page_json(p0, [{"text": "已翻", "translation": "已翻", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [{"text": "待翻", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    extracted_pages: list[str] = []
    gl_calls: list[str] = []

    class _ResumeWorker:
        def __enter__(self) -> "_ResumeWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            img = Path(image_paths[0])
            if stage == "extract":
                extracted_pages.append(img.stem)
                jp = _write_page_json(img, [{"text": "新页", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
                return {"ok": True, "items": [{"json_path": str(jp)}]}
            if stage == "render":
                out = img.parent / "Chinese" / f"{img.stem}.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PNG")
                return {"ok": True, "items": [{"output_path": str(out)}]}
            return {"ok": True, "items": [{"inpainted_path": str(img)}]}

    def fake_invoke(binary: str, task_text: str, **kwargs: Any) -> dict[str, Any]:
        gl_calls.append(task_text)
        if "#P1" in task_text:
            return {"summary": "<<<TRANSLATIONS_START>>>\n#P1\n0\t已译1\n<<<TRANSLATIONS_END>>>"}
        return {"summary": "<<<TRANSLATIONS_START>>>\n#P2\n0\t已译2\n<<<TRANSLATIONS_END>>>"}

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        res = export_mod.run_concurrent_pipeline(
            proj,
            preset="chinese_png",
            worker_factory=_ResumeWorker,
            invoke_gemlatch_fn=fake_invoke,
        )

    assert res["ok"] is True
    assert extracted_pages == ["3"]
    assert len(gl_calls) == 2
    assert all("#P0" not in t for t in gl_calls)


def test_cli_pipeline_run_help_includes_concurrent_options() -> None:
    runner = CliRunner()
    res = runner.invoke(cli_mod.cli, ["pipeline", "run", "--help"])
    assert res.exit_code == 0
    for opt in (
        "--concurrent",
        "--no-concurrent",
        "--skip-on-refusal",
        "--multimodal",
        "--multimodal-max-size",
        "--prompt-refresh-every",
        "--max-retries",
        "--batch-pages",
    ):
        assert opt in res.output


def test_concurrent_pipeline_default_batch_pages_5_splits_6_pages(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_batch6"
    for i in range(6):
        p = _write_dummy_image(ch_dir / f"{i + 1}.png")
        _write_page_json(p, [{"text": f"台词{i}", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")
    calls: list[str] = []

    def fake_invoke(binary: str, task_text: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(task_text)
        lines = ["<<<TRANSLATIONS_START>>>"]
        for line in task_text.splitlines():
            if line.startswith("#P"):
                pidx = int(line[2:].strip())
                lines.append(f"#P{pidx}")
                lines.append(f"0\t译文{pidx}")
        lines.append("<<<TRANSLATIONS_END>>>")
        return {"summary": "\n".join(lines)}

    class _NoExtractWorker:
        def __enter__(self) -> "_NoExtractWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            stem = Path(image_paths[0]).stem
            if stage == "render":
                out = Path(image_paths[0]).parent / "Chinese" / f"{stem}.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PNG")
                return {"ok": True, "items": [{"output_path": str(out)}]}
            return {"ok": True, "items": [{"inpainted_path": image_paths[0]}]}

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        res = export_mod.run_concurrent_pipeline(
            proj,
            preset="chinese_png",
            worker_factory=_NoExtractWorker,
            invoke_gemlatch_fn=fake_invoke,
        )

    assert res["ok"] is True
    assert res["translated_pages"] == 6
    assert res["rendered_pages"] == 6
    assert len(calls) == 2
    assert sum(1 for p in range(6) if f"#P{p}" in calls[0]) == 5
    assert sum(1 for p in range(6) if f"#P{p}" in calls[1]) == 1


def test_concurrent_pipeline_batch_fallback_to_single_page_retry(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_fallback"
    for i in range(3):
        p = _write_dummy_image(ch_dir / f"{i + 1}.png")
        _write_page_json(p, [{"text": f"行{i}", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")
    calls: list[str] = []

    def fake_invoke(binary: str, task_text: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(task_text)
        page_headers = [line.strip() for line in task_text.splitlines() if line.startswith("#P")]
        if len(page_headers) > 1:
            return {"summary": "PERMISSION_DENIED: content policy refusal"}
        if page_headers == ["#P0"]:
            return {"summary": "<<<TRANSLATIONS_START>>>\n#P0\n0\t译0\n<<<TRANSLATIONS_END>>>"}
        if page_headers == ["#P1"]:
            return {"summary": "PERMISSION_DENIED: blocked by safety"}
        if page_headers == ["#P2"]:
            return {"summary": "<<<TRANSLATIONS_START>>>\n#P2\n0\t译2\n<<<TRANSLATIONS_END>>>"}
        return {"summary": ""}

    class _NoExtractWorker:
        def __init__(self) -> None:
            self.stages: list[tuple[str, str]] = []
        def __enter__(self) -> "_NoExtractWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            stem = Path(image_paths[0]).stem
            self.stages.append((stage, stem))
            if stage == "render":
                out = Path(image_paths[0]).parent / "Chinese" / f"{stem}.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PNG")
                return {"ok": True, "items": [{"output_path": str(out)}]}
            return {"ok": True, "items": [{"inpainted_path": image_paths[0]}]}

    holder: list[_NoExtractWorker] = []

    def _factory() -> _NoExtractWorker:
        w = _NoExtractWorker()
        holder.append(w)
        return w

    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
    ):
        res = export_mod.run_concurrent_pipeline(
            proj,
            preset="chinese_png",
            batch_pages=5,
            max_retries=2,
            skip_on_refusal=True,
            worker_factory=_factory,
            invoke_gemlatch_fn=fake_invoke,
        )

    assert res["ok"] is True
    assert res["rendered_pages"] == 2
    assert len(res["skipped_pages"]) == 1
    assert res["skipped_pages"][0]["page"] == 1
    assert ("render", "2") not in holder[0].stages
    assert ("render", "1") in holder[0].stages
    assert ("render", "3") in holder[0].stages
    assert sum(1 for t in calls if "#P1" in t and len([l for l in t.splitlines() if l.startswith("#P")]) == 1) == 2


def test_cli_batch_pages_and_max_retries_defaults_in_help() -> None:
    runner = CliRunner()
    for cmd in (["pipeline", "run", "--help"], ["translate", "gemlatch", "--help"]):
        res = runner.invoke(cli_mod.cli, cmd)
        assert res.exit_code == 0
        assert "--batch-pages" in res.output
        assert "5" in res.output
        assert "--max-retries" in res.output
        assert "3" in res.output


def test_session_glossary_lifecycle_and_parsing(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.glossary import (
        SessionGlossary,
        load_glossary_file,
        parse_new_terms_block,
    )

    repo_root = tmp_path / "repo"
    gloss_dir = repo_root / "dict" / "glossaries"
    gloss_dir.mkdir(parents=True, exist_ok=True)
    initial_file = gloss_dir / "init.yaml"
    initial_file.write_text(
        "glossary:\n  Person:\n    - original: 田中\n      translation: 田中\n",
        encoding="utf-8",
    )

    parsed = parse_new_terms_block(
        {
            "summary": (
                "<<<TRANSLATIONS_START>>>\n#P0\n0\t译文\n<<<TRANSLATIONS_END>>>\n"
                "<<<NEW_TERMS_START>>>\n"
                "Category\tOriginal\tTranslation\n"
                "Person\t田中\t覆盖尝试\n"
                "Location\t王都\t王都\n"
                "organization\t騎士団\t骑士团\n"
                "<<<NEW_TERMS_END>>>"
            )
        }
    )
    assert len(parsed) == 3

    sg = SessionGlossary()
    sg.load_initial("init", repo_root=repo_root)
    added = sg.merge_terms(parsed)
    assert added == 2
    assert sg.to_flat_dict()["田中"] == "田中"
    matched = sg.match_for_texts(["王都の騎士団", "无关台词"])
    assert matched == {"王都": "王都", "騎士団": "骑士团"}

    saved_path = sg.save_to("saved_test", repo_root=repo_root)
    assert saved_path.is_file()
    reloaded = load_glossary_file(saved_path)
    assert {r["original"] for r in reloaded["Location"]} == {"王都"}

    sg.clear()
    assert sg.count() == 0


def test_decoupled_glossary_serial_and_concurrent_ephemeral(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    dict_dir = repo_root / "dict"
    dict_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = dict_dir / "日漫翻译提示词.yaml"
    prompt_bytes = b"system_prompt: |\n  Translate naturally.\n"
    prompt_path.write_bytes(prompt_bytes)

    ch_dir = tmp_path / "ch_gloss"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    _write_page_json(p0, [{"text": "アリアが来た", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [{"text": "アリアは強い", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    prompts_seen: list[str] = []

    def fake_invoke(binary: str, task_text: str, **kwargs: Any) -> dict[str, Any]:
        prompts_seen.append(task_text)
        if "#P0" in task_text:
            return {
                "summary": (
                    "<<<TRANSLATIONS_START>>>\n#P0\n0\t艾莉娅来了\n<<<TRANSLATIONS_END>>>\n"
                    "<<<NEW_TERMS_START>>>\nPerson\tアリア\t艾莉娅\n<<<NEW_TERMS_END>>>"
                )
            }
        return {
            "summary": (
                "<<<TRANSLATIONS_START>>>\n#P1\n0\t艾莉娅很强\n<<<TRANSLATIONS_END>>>"
            )
        }

    manifest = export_manifest(proj, untranslated_only=True, dedup=False, skip_punct=True)
    with (
        patch.object(gl_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(gl_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
        patch.object(gl_mod, "_invoke_gemlatch", side_effect=fake_invoke),
    ):
        res = gl_mod.translate_via_gemlatch(
            proj,
            manifest,
            batch_pages=1,
            prompt_refresh_every=0,
            repo_root=repo_root,
            extract_glossary=True,
            save_glossary=False,
        )

    assert res["extracted_terms_count"] == 1
    assert res["saved_glossary_path"] == ""
    assert len(prompts_seen) == 2
    assert "アリア => 艾莉娅" in prompts_seen[1]
    assert prompt_path.read_bytes() == prompt_bytes
    assert not (repo_root / "dict" / "glossaries").exists()

    class _NoExtractWorker:
        def __enter__(self) -> "_NoExtractWorker":
            return self
        def __exit__(self, *args: Any) -> None:
            pass
        def run_stage(self, stage: str, image_paths: list[str], **kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "items": [{"inpainted_path": image_paths[0]}]}

    prompts_seen.clear()
    with (
        patch.object(export_mod, "check_gemlatch_health", return_value={"ok": True}),
        patch.object(export_mod, "find_gemlatch_binary", return_value="/bin/gemlatch"),
        patch.object(export_mod, "find_repo_root", return_value=repo_root),
    ):
        c_res = export_mod.run_concurrent_pipeline(
            proj,
            batch_pages=1,
            prompt_refresh_every=0,
            no_render=True,
            extract_glossary=True,
            save_glossary=True,
            save_glossary_name="ch_gloss_saved",
            worker_factory=_NoExtractWorker,
            invoke_gemlatch_fn=fake_invoke,
        )

    assert c_res["extracted_terms_count"] == 1
    assert (repo_root / "dict" / "glossaries" / "ch_gloss_saved.yaml").is_file()
    assert len(prompts_seen) == 2
    assert "アリア => 艾莉娅" in prompts_seen[1]


def test_cli_glossary_commands_and_pipeline_help(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    gloss_dir = repo_root / "dict" / "glossaries"
    gloss_dir.mkdir(parents=True, exist_ok=True)
    target = gloss_dir / "demo.yaml"
    target.write_text("glossary:\n  Person:\n    - original: 佐藤\n      translation: 佐藤\n", encoding="utf-8")

    runner = CliRunner()
    with patch("cli_anything.manga_translator.core.glossary.find_repo_root", return_value=repo_root):
        r_list = runner.invoke(cli_mod.cli, ["--json", "glossary", "list"])
        assert r_list.exit_code == 0
        assert "demo" in r_list.output

        r_show = runner.invoke(cli_mod.cli, ["--json", "glossary", "show", "demo"])
        assert r_show.exit_code == 0
        assert "佐藤" in r_show.output

        r_del = runner.invoke(cli_mod.cli, ["--json", "glossary", "delete", "demo"])
        assert r_del.exit_code == 0
        assert not target.exists()

    r_help = runner.invoke(cli_mod.cli, ["pipeline", "run", "--help"])
    assert r_help.exit_code == 0
    for opt in ("--glossary", "--extract-glossary", "--save-glossary", "--save-glossary-name", "--self-translate"):
        assert opt in r_help.output


def test_cli_config_dual_defaults_and_exclusivity(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.cli_config import (
        load_cli_config,
        save_cli_config,
        validate_cli_mode_exclusivity,
    )

    repo_root = tmp_path / "repo"
    cfg_dir = repo_root / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "cli_config.example.json").write_text(
        json.dumps({"via": "agent", "self_translate": True, "batch_pages": 5}),
        encoding="utf-8",
    )

    # Without user cli_config.json -> GitHub example defaults to via=agent
    cfg_github = load_cli_config(repo_root)
    assert cfg_github["via"] == "agent"
    assert cfg_github["self_translate"] is True

    # With local cli_config.json -> user defaults override example
    save_cli_config({"via": "gemlatch", "self_translate": False, "batch_pages": 7}, repo_root)
    cfg_local = load_cli_config(repo_root)
    assert cfg_local["via"] == "gemlatch"
    assert cfg_local["self_translate"] is False
    assert cfg_local["batch_pages"] == 7

    # Mutual exclusion checks
    with pytest.raises(ValueError, match="mutually exclusive"):
        validate_cli_mode_exclusivity(
            via="gemlatch", self_translate=True, via_from_cli=True, self_translate_from_cli=True
        )
    with pytest.raises(ValueError, match="mutually exclusive"):
        validate_cli_mode_exclusivity(
            via="agent",
            self_translate=True,
            via_from_cli=True,
            self_translate_from_cli=False,
            explicit_gemlatch_opts=["mention"],
        )
    with pytest.raises(ValueError, match="cannot be combined"):
        validate_cli_mode_exclusivity(
            via="agent", self_translate=False, via_from_cli=True, self_translate_from_cli=True
        )
    # Single CLI flag cleanly overrides config file
    assert validate_cli_mode_exclusivity(
        via="gemlatch", self_translate=True, via_from_cli=False, self_translate_from_cli=True
    ) == ("agent", True)


def test_cli_pipeline_run_mutual_exclusion_enforcement(tmp_path: Path) -> None:
    ch_dir = tmp_path / "ch_excl"
    _write_dummy_image(ch_dir / "1.png")
    runner = CliRunner()

    r1 = runner.invoke(cli_mod.cli, ["pipeline", "run", str(ch_dir), "--via", "gemlatch", "--self-translate"])
    assert r1.exit_code != 0
    assert "mutually exclusive" in r1.output

    r2 = runner.invoke(cli_mod.cli, ["pipeline", "run", str(ch_dir), "--self-translate", "--mention", "Gemlatch"])
    assert r2.exit_code != 0
    assert "mutually exclusive" in r2.output

    r3 = runner.invoke(cli_mod.cli, ["pipeline", "run", str(ch_dir), "--via", "agent", "--no-self-translate"])
    assert r3.exit_code != 0


def test_agent_self_translate_batch_missing_glossary_and_render(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.agent_translator import (
        abort_agent_session,
        get_agent_session_path,
        get_current_agent_batch,
        start_agent_session,
        submit_agent_batch,
    )

    repo_root = tmp_path / "repo"
    (repo_root / "dict").mkdir(parents=True)
    ch_dir = tmp_path / "ch_agent"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    p2 = _write_dummy_image(ch_dir / "3.png")
    _write_page_json(p0, [{"text": "花海咲季です", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [{"text": "おはよう", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p2, [{"text": "花海咲季さん来て", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    rendered_specs: list[str] = []
    inpainted_specs: list[str] = []

    def fake_inpaint(_proj: Any, *, pages_spec: Optional[str] = None, **_kw: Any) -> dict[str, Any]:
        inpainted_specs.append(str(pages_spec))
        return {"ok": True, "processed": 1, "items": []}

    def fake_render(_proj: Any, *, pages_spec: Optional[str] = None, **_kw: Any) -> dict[str, Any]:
        rendered_specs.append(str(pages_spec))
        return {"ok": True, "processed": 1, "items": [{"output_path": str(ch_dir / "Chinese" / f"{pages_spec}.png")}]}

    with (
        patch.object(export_mod, "run_inpaint", side_effect=fake_inpaint),
        patch.object(export_mod, "render", side_effect=fake_render),
        patch.object(gl_mod, "check_gemlatch_health", side_effect=AssertionError("GemLatch must NOT be called")),
    ):
        # 1. Start session with batch_pages=2 (3 pages -> 2 batches)
        r1 = start_agent_session(
            proj,
            batch_pages=2,
            concurrent=False,
            inpaint=True,
            no_render=False,
            extract_glossary=True,
            save_glossary=False,
            semantic_linebreak=False,
            repo_root=repo_root,
        )
        assert r1["status"] == "awaiting_agent_translation"
        assert r1["batch_index"] == 1 and r1["total_batches"] == 2
        assert r1["pages"] == [0, 1]
        assert Path(r1["source_tsv_file"]).is_file()

        # Resume check
        resumed = get_current_agent_batch(proj)
        assert resumed["batch_index"] == 1

        # 2. Submit partial batch 1 (missing page 1) -> returns missing_entries retry TSV
        r_miss = submit_agent_batch(
            proj,
            "#P0\n0\t我是花海咲季\n<<<NEW_TERMS_START>>>\nPerson\t花海咲季\t花海咲季\n<<<NEW_TERMS_END>>>",
            repo_root=repo_root,
        )
        assert r_miss["status"] == "missing_entries"
        assert r_miss["missing"]["missing_count"] == 1
        assert rendered_specs == []

        # 3. Submit missing line -> batch 1 immediately renders, advances to batch 2 with matched term!
        r2 = submit_agent_batch(proj, "#P1\n0\t早上好", repo_root=repo_root)
        assert r2["status"] == "awaiting_agent_translation"
        assert r2["batch_index"] == 2
        assert r2["matched_glossary"] == {"花海咲季": "花海咲季"}
        assert inpainted_specs == ["0,1"]
        assert rendered_specs == ["0,1"]

        # 4. Submit batch 2 -> completed, ephemeral glossary discarded (save_glossary=False)
        r_done = submit_agent_batch(proj, "#P2\n0\t花海咲季请过来", repo_root=repo_root)
        assert r_done["status"] == "completed"
        assert r_done["extracted_terms_count"] == 1
        assert r_done["saved_glossary_path"] == ""
        assert not (repo_root / "dict" / "glossaries").exists()
        assert not get_agent_session_path(proj).exists()
        assert rendered_specs == ["0,1", "2"]

    # Abort cleanup check
    _write_page_json(p0, [{"text": "テスト", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    start_agent_session(proj, batch_pages=1, concurrent=False, extract_glossary=False, repo_root=repo_root)
    assert get_agent_session_path(proj).is_file()
    ab = abort_agent_session(proj, repo_root=repo_root)
    assert ab["status"] == "aborted"
    assert not get_agent_session_path(proj).exists()


def test_cli_config_commands(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / "config").mkdir(parents=True)
    (repo_root / "config" / "cli_config.example.json").write_text(
        json.dumps({"via": "agent", "self_translate": True, "batch_pages": 5}),
        encoding="utf-8",
    )
    runner = CliRunner()
    with patch("cli_anything.manga_translator.core.cli_config.find_repo_root", return_value=repo_root):
        r_show = runner.invoke(cli_mod.cli, ["--json", "config", "cli-show"])
        assert r_show.exit_code == 0
        assert json.loads(r_show.output)["config"]["via"] == "agent"

        r_set = runner.invoke(cli_mod.cli, ["--json", "config", "cli-set", "via", "gemlatch"])
        assert r_set.exit_code == 0
        r_show2 = runner.invoke(cli_mod.cli, ["--json", "config", "cli-show"])
        assert r_show2.exit_code == 0
        cfg2 = json.loads(r_show2.output)["config"]
        assert cfg2["via"] == "gemlatch"
        assert cfg2["self_translate"] is False

        r_set_idle = runner.invoke(cli_mod.cli, ["--json", "config", "cli-set", "daemon_idle_timeout", "120"])
        assert r_set_idle.exit_code == 0
        cfg3 = json.loads(runner.invoke(cli_mod.cli, ["--json", "config", "cli-show"]).output)["config"]
        assert cfg3["daemon_idle_timeout"] == 120


def test_agent_daemon_priority_and_drain(tmp_path: Path) -> None:
    import time
    from cli_anything.manga_translator.core.agent_daemon import (
        AgentDaemonClient,
        AgentGpuDaemonServer,
        _DaemonState,
    )

    ch_dir = tmp_path / "ch_daemon"
    p0 = _write_dummy_image(ch_dir / "0.png")
    p1 = _write_dummy_image(ch_dir / "1.png")
    p2 = _write_dummy_image(ch_dir / "2.png")
    proj = create_project([str(ch_dir)], profile="default")

    order: list[tuple[str, str]] = []
    gate = threading.Event()

    class MockWorker:
        def __enter__(self) -> "MockWorker":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def run_stage(self, stage: str, paths: list[str], **_kw: Any) -> dict[str, Any]:
            name = Path(paths[0]).name
            order.append((stage, name))
            if stage == "extract" and name == "2.png":
                gate.wait(timeout=1.0)
            if stage == "render":
                out = ch_dir / "Chinese" / name
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PNG")
                return {"ok": True, "items": [{"output_path": str(out)}]}
            return {"ok": True, "items": []}

    work_dir = ch_dir / "manga_translator_work"
    state_path = work_dir / "agent_daemon.json"
    init_data = {
        "work_dir": str(work_dir),
        "state_path": str(state_path),
        "pages": proj["pages"],
        "prefetch_pages": [],
        "idle_timeout": 0,
    }
    token = "test-token-1234"
    dstate = _DaemonState(init_data, worker_cls=MockWorker)
    # Pre-queue prefetch [1] and render [0] while holding consumer lock so urgent [2] wins priority
    with dstate.cond:
        dstate.prefetch_extract = [1]
        dstate.render_queue = [{"pages": [0], "inpaint": False, "no_render": False, "preset": "chinese_png", "output_dir": None, "overwrite": True}]
        dstate.render_in_flight = 1
        dstate.current_task = {"stage": "render", "pages": [0]}

    server = AgentGpuDaemonServer(("127.0.0.1", 0), dstate, token)
    server.start_background_threads()
    srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    srv_thread.start()
    try:
        host, port = server.server_address[0], server.server_address[1]
        client = AgentDaemonClient(host, port, token)
        assert client.health()["ok"] is True

        # Wait for urgent [2]
        w = client.wait_extract([2], timeout_sec=5.0)
        assert w["ok"] is True and w["extracted"] == [2]

        # Now release held render_in_flight so queued render [0] runs after urgent [2]
        with dstate.cond:
            dstate.render_in_flight = 0
            dstate.current_task = None
            dstate.cond.notify_all()

        drained = client.drain_and_shutdown(timeout_sec=5.0)
        assert drained["ok"] is True
        assert ("extract", "2.png") in order
        assert len(drained["rendered_paths"]) == 1
    finally:
        server.shutdown_cleanly()


def test_agent_concurrent_lifecycle_retry_status_and_abort(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.agent_daemon import get_agent_daemon_path
    from cli_anything.manga_translator.core.agent_translator import (
        _project_work_dir,
        abort_agent_session,
        get_agent_session_path,
        get_agent_status,
        start_agent_session,
        submit_agent_batch,
    )

    ch_dir = tmp_path / "ch_conc"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    _write_page_json(p0, [{"text": "こんにちは", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [{"text": "さようなら", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    enqueued: list[list[int]] = []
    waited: list[list[int]] = []
    drained_calls = 0

    class FakeClient:
        def status(self) -> dict[str, Any]:
            return {
                "ok": True,
                "pid": 99999,
                "extracted_pages": [0, 1],
                "rendered_paths": [],
                "pending_extract": 0,
                "pending_render": len(enqueued),
                "failed_extract": {},
                "failed_render": {},
                "current_task": None,
                "idle_seconds": 0.1,
                "log_file": "",
                "worker_log_file": "",
            }

        def wait_extract(self, pages: list[int], timeout_sec: float = 300.0) -> dict[str, Any]:
            waited.append(list(pages))
            return {"ok": True, "extracted": list(pages), "failed": {}}

        def enqueue_render(self, pages: list[int], **_kw: Any) -> dict[str, Any]:
            enqueued.append(list(pages))
            return {"ok": True, "queued": list(pages)}

        def drain_and_shutdown(self, timeout_sec: float = 3600.0) -> dict[str, Any]:
            nonlocal drained_calls
            drained_calls += 1
            return {"ok": True, "rendered_paths": [str(ch_dir / "Chinese" / "all.png")], "failed_render": {}, "extracted_pages": [0, 1]}

    fake = FakeClient()
    r1 = start_agent_session(proj, batch_pages=1, concurrent=True, daemon_client=fake)
    assert r1["status"] == "awaiting_agent_translation"
    assert r1["pages"] == [0]
    assert "daemon" in r1

    # Missing-entry retry MUST NOT enqueue render
    r_miss = submit_agent_batch(proj, "", daemon_client=fake)
    assert r_miss["status"] == "missing_entries"
    assert enqueued == []

    # Submit page 0 -> enqueues render [0], advances to page 1
    r2 = submit_agent_batch(proj, "#P0\n0\t你好", daemon_client=fake)
    assert r2["status"] == "awaiting_agent_translation"
    assert r2["pages"] == [1]
    assert enqueued == [[0]]

    st = get_agent_status(proj, daemon_client=fake)
    assert st["active_session"] is True
    assert st["concurrent"] is True
    assert st["daemon_running"] is True

    # Submit page 1 -> enqueues render [1], drain_and_shutdown, finalized
    r_done = submit_agent_batch(proj, "#P1\n0\t再见", daemon_client=fake)
    assert r_done["status"] == "completed"
    assert drained_calls == 1
    assert enqueued == [[0], [1]]
    assert not get_agent_session_path(proj).exists()

    # CLI agent-status when inactive
    runner = CliRunner()
    proj_file = tmp_path / "proj.json"
    save_project(proj, proj_file)
    r_cli = runner.invoke(cli_mod.cli, ["--json", "--project", str(proj_file), "translate", "agent-status"])
    assert r_cli.exit_code == 0
    assert json.loads(r_cli.output)["active_session"] is False

    # Abort cleanup check with daemon state file
    _write_page_json(p0, [{"text": "テスト", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    start_agent_session(proj, batch_pages=1, concurrent=True, daemon_client=fake)
    dfile = get_agent_daemon_path(_project_work_dir(proj))
    dfile.write_text(json.dumps({"pid": 0, "host": "127.0.0.1", "port": 1, "token": "x"}), encoding="utf-8")
    with patch("cli_anything.manga_translator.core.agent_translator.stop_daemon", side_effect=lambda wd, force=False: dfile.unlink(missing_ok=True)):
        ab = abort_agent_session(proj)
        assert ab["status"] == "aborted"
        assert not dfile.exists()


def test_agent_concurrent_false_sync_fallback(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.agent_translator import start_agent_session, submit_agent_batch

    ch_dir = tmp_path / "ch_sync"
    p0 = _write_dummy_image(ch_dir / "1.png")
    _write_page_json(p0, [{"text": "テスト", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], profile="default")

    with (
        patch.object(export_mod, "run_inpaint", return_value={"ok": True, "items": []}) as m_inp,
        patch.object(export_mod, "render", return_value={"ok": True, "items": [{"output_path": str(ch_dir / "Chinese" / "1.png")}]}) as m_rnd,
    ):
        r1 = start_agent_session(proj, batch_pages=1, concurrent=False)
        assert r1["status"] == "awaiting_agent_translation"
        assert "daemon" not in r1
        done = submit_agent_batch(proj, "#P0\n0\t测试")
        assert done["status"] == "completed"
        assert m_inp.called and m_rnd.called


def test_daemon_idle_timeout_shutdown(tmp_path: Path) -> None:
    import time
    from cli_anything.manga_translator.core.agent_daemon import (
        AgentDaemonClient,
        AgentGpuDaemonServer,
        _DaemonState,
    )

    ch_dir = tmp_path / "ch_idle"
    _write_dummy_image(ch_dir / "0.png")
    proj = create_project([str(ch_dir)], profile="default")
    work_dir = ch_dir / "manga_translator_work"
    state_path = work_dir / "agent_daemon.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}", encoding="utf-8")

    class DummyWorker:
        def __enter__(self) -> "DummyWorker":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    dstate = _DaemonState(
        {"work_dir": str(work_dir), "state_path": str(state_path), "pages": proj["pages"], "idle_timeout": 0.4},
        worker_cls=DummyWorker,
    )
    server = AgentGpuDaemonServer(("127.0.0.1", 0), dstate, "idle-tok")
    server.start_background_threads()
    srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    srv_thread.start()
    try:
        client = AgentDaemonClient(server.server_address[0], server.server_address[1], "idle-tok")
        assert client.health()["ok"] is True
        deadline = time.monotonic() + 3.0
        while state_path.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not state_path.exists()
    finally:
        server.shutdown_cleanly()



# ---------------------------------------------------------------------------
# Direct API translation (--via api) tests
# ---------------------------------------------------------------------------


def test_api_resolve_settings_and_sanitized_inspect(tmp_path: Path, monkeypatch) -> None:
    from cli_anything.manga_translator.core.api_translator import (
        inspect_api_config,
        resolve_api_runtime_settings,
    )

    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "config.json").write_text(
        json.dumps(
            {
                "use_custom_api_params": True,
                "translator": {
                    "translator": "openai_hq",
                    "max_requests_per_minute": 12,
                },
            }
        ),
        encoding="utf-8",
    )
    (repo / "config" / "custom_api_params.json").write_text(
        json.dumps({"openai": {"temperature": 0.25}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "cli_anything.manga_translator.core.api_translator._load_dotenv_best_effort",
        lambda _root=None: None,
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-slot-one")
    monkeypatch.setenv("OPENAI_API_BASE", "https://proxy.example.com/v1")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("OPENAI_API_KEY_2", "sk-secret-slot-two")
    monkeypatch.setenv("OPENAI_API_KEY_ROTATION_STRATEGY", "failover")

    settings = resolve_api_runtime_settings(repo_root=repo)
    assert settings.provider == "openai"
    assert settings.translator_name == "openai_hq"
    assert settings.base_url == "https://proxy.example.com/v1"
    assert settings.model == "gpt-4o-mini"
    assert len(settings.candidates) >= 2
    assert settings.max_requests_per_minute == 12
    assert settings.custom_api_params.get("openai", {}).get("temperature") == 0.25

    summary = inspect_api_config(repo_root=repo)
    assert summary["ok"] is True
    assert summary["provider"] == "openai"
    assert summary["slot_count"] >= 2
    serialized = json.dumps(summary)
    assert "sk-secret-slot-one" not in serialized
    assert "sk-secret-slot-two" not in serialized


def test_api_call_failover_and_multimodal_payloads(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.api_translator import (
        ApiRuntimeSettings,
        call_api_translate,
    )

    img = tmp_path / "p0.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")

    calls: list[dict[str, Any]] = []

    def fake_post(url, headers, payload, timeout, proxy):
        calls.append({"url": url, "headers": headers, "payload": payload})
        if len(calls) == 1:
            return 429, {"error": "rate_limit"}, "rate limit exceeded"
        return (
            200,
            {"choices": [{"message": {"content": "<<<TRANSLATIONS_START>>>\n#P0\n0\t你好\n<<<TRANSLATIONS_END>>>"}}]},
            "",
        )

    settings = ApiRuntimeSettings(
        provider="openai",
        translator_name="openai",
        base_url="https://api.example.com/v1",
        model="gpt-4o",
        api_key="k1",
        candidates=[
            {"slot": 1, "api_key": "k1", "base_url": "https://api.example.com/v1", "model": "gpt-4o"},
            {"slot": 2, "api_key": "k2", "base_url": "https://api.example.com/v1", "model": "gpt-4o"},
        ],
        strategy="failover",
        custom_api_params={"openai": {"temperature": 0.2}},
        use_custom_api_params=True,
    )
    res = call_api_translate(
        "sys prompt",
        "user tsv",
        settings=settings,
        attach_files=[str(img)],
        http_post_fn=fake_post,
    )
    assert len(calls) == 2
    assert res["slot"] == 2
    assert "<<<TRANSLATIONS_START>>>" in res["summary"]
    # Verify multimodal image_url was attached
    user_msg = calls[1]["payload"]["messages"][-1]["content"]
    assert isinstance(user_msg, list)
    assert any(part.get("type") == "image_url" for part in user_msg)
    assert calls[1]["payload"]["temperature"] == 0.2

    # Verify Gemini inline_data multimodal payload
    gem_calls: list[dict[str, Any]] = []

    def fake_gem_post(url, headers, payload, timeout, proxy):
        gem_calls.append({"url": url, "payload": payload})
        return (
            200,
            {"candidates": [{"content": {"parts": [{"text": "<<<TRANSLATIONS_START>>>\n#P0\n0\t你好\n<<<TRANSLATIONS_END>>>"}]}}]},
            "",
        )

    gem_settings = ApiRuntimeSettings(
        provider="gemini",
        translator_name="gemini",
        base_url="https://generativelanguage.googleapis.com",
        model="gemini-2.0-flash",
        api_key="gk1",
        candidates=[
            {"slot": 1, "api_key": "gk1", "base_url": "https://generativelanguage.googleapis.com", "model": "gemini-2.0-flash"}
        ],
    )
    gres = call_api_translate(
        "sys prompt",
        "user tsv",
        settings=gem_settings,
        attach_files=[str(img)],
        http_post_fn=fake_gem_post,
    )
    assert gres["provider"] == "gemini"
    parts = gem_calls[0]["payload"]["contents"][0]["parts"]
    assert any("inline_data" in p for p in parts)


def test_concurrent_pipeline_via_api_batch_fallback_refusal_and_glossary(tmp_path: Path, monkeypatch) -> None:
    from cli_anything.manga_translator.core.api_translator import ApiTranslateError
    from cli_anything.manga_translator.core.export import run_concurrent_pipeline

    manga_dir = tmp_path / "api_book"
    manga_dir.mkdir()
    img0 = manga_dir / "01.png"
    img1 = manga_dir / "02.png"
    img0.write_bytes(b"\x89PNG\r\n\x1a\n")
    img1.write_bytes(b"\x89PNG\r\n\x1a\n")

    proj = create_project([str(manga_dir)], name="api_book")

    class _FakeWorker:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def run_stage(self, stage, image_paths, **kwargs):
            p = Path(image_paths[0])
            work_json = p.parent / "manga_translator_work" / "json" / f"{p.stem}_translations.json"
            work_json.parent.mkdir(parents=True, exist_ok=True)
            if stage == "extract":
                if p.stem == "01":
                    regs = [{"text": "太郎おはよう", "translation": "", "lines": 1}]
                else:
                    regs = [{"text": "禁断の台詞", "translation": "", "lines": 1}]
                work_json.write_text(json.dumps({str(p): {"regions": regs}}, ensure_ascii=False), encoding="utf-8")
                return {"ok": True, "items": [{"image_path": str(p), "json_path": str(work_json), "ok": True}]}
            if stage == "inpaint":
                return {"ok": True, "items": [{"image_path": str(p), "inpainted_path": str(p.with_suffix(".inp.png")), "ok": True}]}
            if stage == "render":
                out_dir = p.parent / "Chinese"
                out_dir.mkdir(exist_ok=True)
                out_p = out_dir / f"{p.stem}.png"
                out_p.write_bytes(b"rendered")
                return {"ok": True, "items": [{"image_path": str(p), "output_path": str(out_p), "ok": True}]}
            return {"ok": True, "items": []}

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-concurrent")

    def fake_api_call(sys_p, usr_p, *, settings, attach_files=None, timeout_sec=180, context_turns=None):
        # Batch with both pages: only return page 0 + extracted term, miss page 1
        if "#P0" in usr_p and "#P1" in usr_p:
            return {
                "summary": (
                    "<<<TRANSLATIONS_START>>>\n#P0\n0\t太郎早上好\n<<<TRANSLATIONS_END>>>\n"
                    "<<<NEW_TERMS_START>>>\nPerson\t太郎\t太郎\n<<<NEW_TERMS_END>>>"
                ),
                "provider": "openai",
                "model": "gpt-4o",
                "slot": 1,
            }
        # Single-page fallback for page 1: simulate safety refusal
        raise ApiTranslateError("PROHIBITED_CONTENT", error="api_refusal", refusal=True)

    res = run_concurrent_pipeline(
        proj,
        via="api",
        api_provider="openai",
        batch_pages=5,
        max_retries=2,
        skip_on_refusal=True,
        inpaint=True,
        no_render=False,
        extract_glossary=True,
        save_glossary=False,
        prompt_file="",
        worker_factory=_FakeWorker,
        api_call_fn=fake_api_call,
    )
    assert res["ok"] is True
    assert res["via"] == "api"
    assert res["translated_pages"] == 1
    assert res["rendered_pages"] == 1
    assert len(res["skipped_pages"]) == 1
    assert res["skipped_pages"][0]["page"] == 1
    assert res["extracted_terms_count"] == 1
    assert res["saved_glossary_path"] == ""
    assert (manga_dir / "Chinese" / "01.png").is_file()
    assert not (manga_dir / "Chinese" / "02.png").is_file()


def test_cli_check_api_and_mode_exclusivity(tmp_path: Path, monkeypatch) -> None:
    from cli_anything.manga_translator.manga_translator_cli import cli

    runner = CliRunner()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-cli-check-secret")
    monkeypatch.setenv("OPENAI_API_BASE", "https://api.example.com/v1")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
    monkeypatch.setattr(
        "cli_anything.manga_translator.core.api_translator._load_dotenv_best_effort",
        lambda _root=None: None,
    )

    r_check = runner.invoke(cli, ["--json", "translate", "check-api", "--api-provider", "openai"])
    assert r_check.exit_code == 0, r_check.output
    data = json.loads(r_check.output.strip())
    assert data["ok"] is True
    assert data["provider"] == "openai"
    assert data["has_api_key"] is True
    assert "sk-cli-check-secret" not in r_check.output

    # Mutual exclusion: --via api + --self-translate must fail
    manga_dir = tmp_path / "excl_book"
    manga_dir.mkdir()
    (manga_dir / "01.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    r_excl1 = runner.invoke(cli, ["--json", "pipeline", "run", str(manga_dir), "--via", "api", "--self-translate"])
    assert r_excl1.exit_code != 0

    # Mutual exclusion: --via api + GemLatch-only --port must fail
    r_excl2 = runner.invoke(cli, ["--json", "pipeline", "run", str(manga_dir), "--via", "api", "--port", "3006"])
    assert r_excl2.exit_code != 0



# ---------------------------------------------------------------------------
# Pure-text dialogue coherence improvements tests
# ---------------------------------------------------------------------------


def test_order_regions_for_reading_fixes_rtl_horizontal_band_inversion(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.manifest import order_regions_for_reading

    # Reproduces Chapter 12.1 page 9: region 4 (left, y=1424) vs region 5 (right, y=1446)
    regions = [
        {"text": "ざんねん", "lines": [[[1150, 220], [1200, 220], [1200, 270], [1150, 270]]]},
        {"text": "残念", "lines": [[[1100, 220], [1146, 220], [1146, 268], [1100, 268]]]},
        {"text": "俺なら描ける", "lines": [[[260, 820], [330, 820], [330, 890], [260, 890]]]},
        {"text": "いやん♡", "lines": [[[720, 1300], [780, 1300], [780, 1350], [720, 1350]]]},
        {"text": "描いたことがあるから!", "lines": [[[220, 1400], [280, 1400], [280, 1448], [220, 1448]]]},
        {"text": "だって俺はあれを", "lines": [[[1100, 1420], [1170, 1420], [1170, 1472], [1100, 1472]]]},
    ]
    order = order_regions_for_reading(regions, right_to_left=True)
    # Right-side region 5 MUST precede left-side region 4 in the same horizontal band!
    assert order.index(5) < order.index(4)
    assert order[:3] == [0, 1, 2]

    # Verify export_manifest emits region 5 before region 4 while preserving their original IDs
    ch_dir = tmp_path / "rtl_book"
    img = _write_dummy_image(ch_dir / "009.png")
    _write_page_json(img, regions)
    proj = create_project([str(ch_dir)], name="rtl_book")
    manifest = export_manifest(proj, dedup=False, skip_punct=True)
    p0_rows = manifest["entries"]["pages"]["0"]
    ids = [r["id"] for r in p0_rows]
    assert ids.index(5) < ids.index(4)


def test_prev_context_turns_and_api_multiturn_injection(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.api_translator import (
        ApiRuntimeSettings,
        call_api_translate,
    )
    from cli_anything.manga_translator.core.manifest import (
        build_prev_context_turns,
        format_prev_context_block,
    )

    ch_dir = tmp_path / "ctx_book"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    p2 = _write_dummy_image(ch_dir / "3.png")
    p3 = _write_dummy_image(ch_dir / "4.png")
    _write_page_json(p0, [{"text": "おはよう", "translation": "早上好", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [])  # empty page must be skipped
    _write_page_json(p2, [{"text": "試験開始!", "translation": "考试开始!", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p3, [{"text": "頑張ろう", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], name="ctx_book")

    turns = build_prev_context_turns(proj, 3, context_size=2)
    assert [t["page_index"] for t in turns] == [0, 2]
    block = format_prev_context_block(turns)
    assert "[Page 0]" in block and "[Page 2]" in block
    assert "#P0" not in block  # must not collide with active TSV page headers

    # OpenAI multi-turn injection
    captured_oai: list[dict[str, Any]] = []

    def fake_oai(url, headers, payload, timeout, proxy):
        captured_oai.append(payload)
        return 200, {"choices": [{"message": {"content": "<<<TRANSLATIONS_START>>>\n#P3\n0\t加油吧\n<<<TRANSLATIONS_END>>>"}}]}, ""

    oai_settings = ApiRuntimeSettings(
        provider="openai",
        translator_name="openai",
        base_url="https://api.example.com/v1",
        model="gpt-4o",
        api_key="k1",
        candidates=[{"slot": 1, "api_key": "k1", "base_url": "https://api.example.com/v1", "model": "gpt-4o"}],
    )
    call_api_translate("sys", "curr_user", settings=oai_settings, context_turns=turns, http_post_fn=fake_oai)
    roles = [m["role"] for m in captured_oai[0]["messages"]]
    assert roles == ["system", "user", "assistant", "user", "assistant", "user"]

    # Gemini multi-turn injection
    captured_gem: list[dict[str, Any]] = []

    def fake_gem(url, headers, payload, timeout, proxy):
        captured_gem.append(payload)
        return 200, {"candidates": [{"content": {"parts": [{"text": "<<<TRANSLATIONS_START>>>\n#P3\n0\t加油吧\n<<<TRANSLATIONS_END>>>"}]}}]}, ""

    gem_settings = ApiRuntimeSettings(
        provider="gemini",
        translator_name="gemini",
        base_url="https://generativelanguage.googleapis.com",
        model="gemini-2.0-flash",
        api_key="gk1",
        candidates=[{"slot": 1, "api_key": "gk1", "base_url": "https://generativelanguage.googleapis.com", "model": "gemini-2.0-flash"}],
    )
    call_api_translate("sys", "curr_user", settings=gem_settings, context_turns=turns, http_post_fn=fake_gem)
    gem_roles = [c["role"] for c in captured_gem[0]["contents"]]
    assert gem_roles == ["user", "model", "user", "model", "user"]


def test_no_static_cache_and_default_system_prompt_hq(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.agent_translator import start_agent_session
    from cli_anything.manga_translator.core.gemlatch_translator import (
        _build_task_prompt,
        resolve_default_prompt_file,
    )

    # Default prompt resolves to dict/system_prompt_hq.yaml
    default_p = resolve_default_prompt_file(None)
    assert default_p is not None and default_p.endswith("system_prompt_hq.yaml")
    rendered = _build_task_prompt(
        {"tsv": "#P0\n0\tテスト"},
        target_lang="CHS",
        prompt_instructions="TARGET: {{{target_lang}}}",
        glossary={},
        batch_index=1,
        total_batches=1,
        is_retry=False,
    )
    assert "TARGET: CHS" in rendered
    assert "{{{target_lang}}}" not in rendered
    assert "<<<TRANSLATIONS_START>>>" in rendered
    assert "<<<TRANSLATIONS_END>>>" in rendered
    assert "{_START_MARKER}" not in rendered
    assert "{_END_MARKER}" not in rendered

    # Static cache is completely disabled: both short and long repeated lines stay in source_tsv
    ch_dir = tmp_path / "no_cache_book"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    long_line = "これは十二文字以上のとても長い固定台詞テストです"
    _write_page_json(
        p0,
        [
            {"text": "残念", "translation": "真遗憾", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": long_line, "translation": "这是一句超过十二字的固定长台词", "lines": [[[0, 20], [10, 20], [10, 30], [0, 30]]]},
        ],
    )
    _write_page_json(
        p1,
        [
            {"text": "残念", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": long_line, "translation": "", "lines": [[[0, 20], [10, 20], [10, 30], [0, 30]]]},
        ],
    )
    proj = create_project([str(ch_dir)], name="no_cache_book")
    receipt = start_agent_session(proj, concurrent=False, prompt_file="", context_size=2)
    assert receipt["ok"] is True
    assert "残念" in receipt["source_tsv"]
    assert long_line in receipt["source_tsv"]
    assert receipt["cache_hits_in_batch"] == 0
    assert "[Page 0]" in receipt["previous_context"]



# ---------------------------------------------------------------------------
# Regression tests for 6 audited bugs
# ---------------------------------------------------------------------------


def test_serial_translate_via_api_batch_pages_no_typeerror(tmp_path: Path, monkeypatch) -> None:
    from cli_anything.manga_translator.core.api_translator import translate_via_api

    ch_dir = tmp_path / "serial_api_book"
    for i in range(3):
        p = _write_dummy_image(ch_dir / f"{i + 1}.png")
        _write_page_json(p, [{"text": f"台詞{i}", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], name="serial_api_book")
    manifest = export_manifest(proj, dedup=False, skip_punct=True)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-serial-test")
    monkeypatch.setattr(
        "cli_anything.manga_translator.core.api_translator._load_dotenv_best_effort",
        lambda _root=None: None,
    )
    batches_seen: list[str] = []

    def fake_call(sys_p, usr_p, *, settings, attach_files=None, timeout_sec=180, context_turns=None):
        batches_seen.append(usr_p)
        out_lines = ["<<<TRANSLATIONS_START>>>"]
        for line in usr_p.splitlines():
            if line.startswith("#P"):
                out_lines.append(line)
            elif "\t" in line:
                rid = line.split("\t")[0]
                out_lines.append(f"{rid}\t已翻{rid}")
        out_lines.append("<<<TRANSLATIONS_END>>>")
        return {"summary": "\n".join(out_lines), "provider": "openai", "model": "gpt-4o", "slot": 1}

    res = translate_via_api(
        proj,
        manifest,
        batch_pages=2,
        prompt_file="",
        api_provider="openai",
        call_fn=fake_call,
    )
    assert res["ok"] is True
    assert res["batches"] == 2
    assert len(batches_seen) == 2
    assert res["translated_regions"] == 3


def test_concurrent_pipeline_via_api_single_page_retry_uses_api_prompts_and_context(tmp_path: Path, monkeypatch) -> None:
    from cli_anything.manga_translator.core.export import run_concurrent_pipeline

    ch_dir = tmp_path / "api_single_retry"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    _write_page_json(p0, [{"text": "前頁", "translation": "前页", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [{"text": "太郎だよ", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], name="api_single_retry")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-retry-test")

    class _FakeWorker:
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False
        def run_stage(self, stage, image_paths, **kwargs):
            img = Path(image_paths[0])
            if stage == "render":
                out = img.parent / "Chinese" / f"{img.stem}.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PNG")
                return {"ok": True, "items": [{"image_path": str(img), "output_path": str(out), "ok": True}]}
            return {"ok": True, "items": [{"image_path": str(img), "inpainted_path": str(img), "ok": True}]}

    seen_calls: list[dict[str, Any]] = []

    def fake_api_call(sys_p, usr_p, *, settings, attach_files=None, timeout_sec=180, context_turns=None):
        seen_calls.append({"sys_p": sys_p, "usr_p": usr_p, "context_turns": context_turns})
        if len(seen_calls) == 1:
            return {"summary": "incomplete response without block", "provider": "openai", "model": "gpt-4o", "slot": 1}
        return {
            "summary": (
                "<<<TRANSLATIONS_START>>>\n#P1\n0\t我是太郎\n<<<TRANSLATIONS_END>>>\n"
                "<<<NEW_TERMS_START>>>\nPerson\t太郎\t太郎\n<<<NEW_TERMS_END>>>"
            ),
            "provider": "openai",
            "model": "gpt-4o",
            "slot": 1,
        }

    res = run_concurrent_pipeline(
        proj,
        via="api",
        api_provider="openai",
        batch_pages=1,
        max_retries=2,
        prompt_file="",
        extract_glossary=True,
        save_glossary=False,
        worker_factory=_FakeWorker,
        api_call_fn=fake_api_call,
    )
    assert res["ok"] is True
    assert len(seen_calls) == 2
    # Retry call must use clean API system prompt (no GemLatch report_task_done) and carry prev page context
    retry_call = seen_calls[1]
    assert retry_call["sys_p"] != ""
    assert "report_task_done" not in retry_call["sys_p"]
    assert "report_task_done" not in retry_call["usr_p"]
    assert retry_call["context_turns"] and retry_call["context_turns"][0]["page_index"] == 0
    assert res["extracted_terms_count"] == 1


def test_agent_daemon_client_bypasses_system_proxy(monkeypatch) -> None:
    from cli_anything.manga_translator.core.agent_daemon import AgentDaemonClient

    built_handlers: list[Any] = []

    class _DummyResp:
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False
        def read(self):
            return b'{"ok":true}'

    class _DummyOpener:
        def open(self, req, timeout=None):
            return _DummyResp()

    def fake_build_opener(*handlers):
        built_handlers.extend(handlers)
        return _DummyOpener()

    monkeypatch.setattr("urllib.request.build_opener", fake_build_opener)
    client = AgentDaemonClient("127.0.0.1", 12345, "tok")
    assert client.health() == {"ok": True}
    assert any(getattr(h, "proxies", None) == {} for h in built_handlers)


def test_agent_concurrent_resume_enqueues_skipped_translated_batch_for_render(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.agent_translator import start_agent_session

    ch_dir = tmp_path / "agent_resume_render"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    _write_page_json(p0, [{"text": "済", "translation": "已翻", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [{"text": "未翻", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], name="agent_resume_render")

    enqueued_renders: list[list[int]] = []

    class _FakeDaemonClient:
        def wait_extract(self, pages, timeout_sec=300.0):
            return {"ok": True, "extracted": list(pages), "failed": {}}
        def enqueue_render(self, pages, **kwargs):
            enqueued_renders.append(list(pages))
            return {"ok": True, "queued": list(pages)}
        def status(self):
            return {"ok": True, "pid": 999, "extracted_pages": [0, 1], "pending_extract": 0, "pending_render": len(enqueued_renders)}

    receipt = start_agent_session(
        proj,
        batch_pages=1,
        concurrent=True,
        inpaint=True,
        no_render=False,
        prompt_file="",
        daemon_client=_FakeDaemonClient(),
    )
    assert receipt["ok"] is True
    assert receipt["pages"] == [1]
    assert enqueued_renders == [[0]]



# ---------------------------------------------------------------------------
# Regression tests for GemLatch recon audit (12 bugs)
# ---------------------------------------------------------------------------


def test_cli_config_set_via_api_and_config_file_exclusivity(tmp_path: Path, monkeypatch) -> None:
    from cli_anything.manga_translator.core.cli_config import validate_cli_mode_exclusivity
    from cli_anything.manga_translator.manga_translator_cli import cli

    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    monkeypatch.setattr(
        "cli_anything.manga_translator.manga_translator_cli.load_cli_config",
        lambda: {"via": "agent", "self_translate": True},
    )
    saved_cfgs: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "cli_anything.manga_translator.manga_translator_cli.save_cli_config",
        lambda cfg: (saved_cfgs.append(dict(cfg)) or (repo / "config" / "cli_config.json")),
    )

    runner = CliRunner()
    res = runner.invoke(cli, ["--json", "config", "cli-set", "via", "api"])
    assert res.exit_code == 0, res.output
    assert saved_cfgs and saved_cfgs[0]["via"] == "api" and saved_cfgs[0]["self_translate"] is False

    # Config-file exclusivity must reject via='api' + self_translate=True
    with pytest.raises(ValueError):
        validate_cli_mode_exclusivity(
            via="api",
            self_translate=True,
            via_from_cli=False,
            self_translate_from_cli=False,
        )


def test_builtin_no_render_inpaint_runs_extract_before_inpaint(tmp_path: Path, monkeypatch) -> None:
    from cli_anything.manga_translator.core import export as exp_mod

    ch_dir = tmp_path / "builtin_order"
    _write_dummy_image(ch_dir / "1.png")
    proj = create_project([str(ch_dir)], name="builtin_order")

    order: list[str] = []
    monkeypatch.setattr(
        exp_mod,
        "run_extract",
        lambda *a, **kw: (order.append("extract") or {"ok": True, "processed": 1}),
    )
    monkeypatch.setattr(
        exp_mod,
        "run_inpaint",
        lambda *a, **kw: (order.append("inpaint") or {"ok": True, "processed": 1}),
    )

    res = exp_mod.run_pipeline(proj, via="builtin", inpaint=True, no_render=True)
    assert res["ok"] is True
    assert order == ["extract", "inpaint"]


def test_persistent_worker_resets_proc_on_timeout() -> None:
    from cli_anything.manga_translator.utils.manga_backend import PersistentBackendWorker

    worker = PersistentBackendWorker()
    killed: list[bool] = []

    class _HungProc:
        def __init__(self) -> None:
            self.stdin = self
            self.stdout = self

        def poll(self):
            return None

        def write(self, _s: str) -> None:
            pass

        def flush(self) -> None:
            pass

        def readline(self) -> str:
            import time as _t
            _t.sleep(0.5)
            return ""

        def kill(self) -> None:
            killed.append(True)

        def wait(self, timeout=None) -> int:
            return -9

    worker._proc = _HungProc()
    worker._log_file = Path("dummy.log")
    res = worker.run_stage("extract", ["a.png"], timeout_sec=0.05)
    assert res["ok"] is False
    assert "timed out" in res["error"]
    assert killed == [True]
    assert worker._proc is None


def test_translate_via_api_clears_glossary_in_finally_on_exception(tmp_path: Path, monkeypatch) -> None:
    from cli_anything.manga_translator.core.api_translator import ApiTranslateError, translate_via_api

    ch_dir = tmp_path / "api_finally_book"
    p0 = _write_dummy_image(ch_dir / "1.png")
    p1 = _write_dummy_image(ch_dir / "2.png")
    _write_page_json(p0, [{"text": "太郎だよ", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    _write_page_json(p1, [{"text": "次ページ", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}])
    proj = create_project([str(ch_dir)], name="api_finally_book")
    manifest = export_manifest(proj, dedup=False, skip_punct=True)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-finally-test")
    monkeypatch.setattr(
        "cli_anything.manga_translator.core.api_translator._load_dotenv_best_effort",
        lambda _root=None: None,
    )
    calls = 0

    def fake_call(sys_p, usr_p, *, settings, attach_files=None, timeout_sec=180, context_turns=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "summary": (
                    "<<<TRANSLATIONS_START>>>\n#P0\n0\t我是太郎\n<<<TRANSLATIONS_END>>>\n"
                    "<<<NEW_TERMS_START>>>\nPerson\t太郎\t太郎\n<<<NEW_TERMS_END>>>"
                ),
                "provider": "openai",
                "model": "gpt-4o",
                "slot": 1,
            }
        raise ApiTranslateError("auth expired", error="api_auth_error", exit_code=2)

    save_dir = tmp_path / "repo"
    (save_dir / "dict" / "glossaries").mkdir(parents=True)
    with pytest.raises(ApiTranslateError):
        translate_via_api(
            proj,
            manifest,
            batch_pages=1,
            prompt_file="",
            extract_glossary=True,
            save_glossary=True,
            save_glossary_name="saved_on_abort",
            api_provider="openai",
            call_fn=fake_call,
            repo_root=save_dir,
        )
    # Glossary extracted from batch 1 must have been persisted in finally: despite batch 2 auth error
    assert (save_dir / "dict" / "glossaries" / "saved_on_abort.yaml").is_file()



# ---------------------------------------------------------------------------
# Regression tests for Round-2 deep-audit bugs (9 fixes)
# ---------------------------------------------------------------------------


def test_get_original_txt_paths_handles_bracketed_filenames(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.manifest import get_original_txt_paths

    ch_dir = tmp_path / "bracket_book"
    img = _write_dummy_image(ch_dir / "[Group] Page [01].png")
    orig_dir = ch_dir / "manga_translator_work" / "originals"
    orig_dir.mkdir(parents=True)
    orig_txt = orig_dir / "[Group] Page [01]_original.txt"
    orig_txt.write_text("stale original", encoding="utf-8")

    hits = get_original_txt_paths(str(img))
    assert hits == [orig_txt]


def test_persistent_worker_respawns_after_timeout(monkeypatch) -> None:
    from cli_anything.manga_translator.utils.manga_backend import (
        PersistentBackendWorker,
        _WORKER_JSON_PREFIX,
    )

    worker = PersistentBackendWorker.__new__(PersistentBackendWorker)
    worker._lock = threading.Lock()
    worker._log_file = Path("dummy.log")

    class _HungProc:
        def __init__(self) -> None:
            self.stdin = self
            self.stdout = self
            self.closed = False

        def poll(self):
            return None

        def write(self, _s: str) -> None:
            pass

        def flush(self) -> None:
            pass

        def readline(self) -> str:
            import time as _t
            _t.sleep(0.3)
            return ""

        def kill(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            return -9

        def close(self) -> None:
            self.closed = True

    class _HealthyProc:
        def __init__(self) -> None:
            self.stdin = self
            self.stdout = self
            self._sent = False

        def poll(self):
            return None

        def write(self, _s: str) -> None:
            self._sent = True

        def flush(self) -> None:
            pass

        def readline(self) -> str:
            return _WORKER_JSON_PREFIX + json.dumps({"ok": True, "stage": "extract", "items": []}) + "\n"

    spawned: list[bool] = []

    def fake_spawn() -> None:
        spawned.append(True)
        worker._proc = _HealthyProc()

    hung = _HungProc()
    worker._proc = hung
    monkeypatch.setattr(worker, "_spawn_proc", fake_spawn)

    res1 = worker.run_stage("extract", ["a.png"], timeout_sec=0.05)
    assert res1["ok"] is False
    assert hung.closed is True
    assert worker._proc is None

    res2 = worker.run_stage("extract", ["a.png"], timeout_sec=5)
    assert spawned == [True]
    assert res2["ok"] is True


def test_desktop_plugin_safe_float_style_patch_and_refcounted_glossary_sessions() -> None:
    import importlib.util

    plugin_path = Path(__file__).resolve().parents[4] / "local_plugins" / "custom_enhancements.py"
    spec = importlib.util.spec_from_file_location("_test_custom_enhancements", plugin_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Malformed numeric clipboard strings must not crash with ValueError
    patch_dict = mod._build_copied_style_patch(
        None,
        {
            "font_family": "SimHei",
            "font_color": "#ffffff",
            "stroke_color": "#000000",
            "stroke_width": "",
            "line_spacing": "bad",
            "letter_spacing": None,
        },
    )
    assert patch_dict["stroke_width"] == 0.07
    assert patch_dict["line_spacing"] == 1.0
    assert patch_dict["letter_spacing"] == 1.0

    # Overlapping glossary sessions must preserve terms until depth reaches 0
    mod.begin_glossary_session(source_hint="outer", glossary_path_override="")
    try:
        mod.merge_session_glossary_terms([{"category": "Person", "original": "太郎", "translation": "太郎"}])
        mod.begin_glossary_session(source_hint="inner", glossary_path_override="")
        mod.end_glossary_session(source_hint="inner", save_override=False)
        snap = mod.get_session_glossary_snapshot()
        assert len(snap.get("Person") or []) == 1
    finally:
        mod.end_glossary_session(source_hint="outer", save_override=False)
    assert len(mod.get_session_glossary_snapshot().get("Person") or []) == 0


def test_panel_aware_reading_order_and_detection(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.manifest import (
        _sort_panels_reading_order,
        detect_manga_panels,
        order_regions_for_reading,
    )

    # Top full-width panel (P1) + tall right panel (P2) + 2 stacked left panels (P3, P4)
    p1 = (20, 20, 760, 180)
    p2 = (420, 230, 360, 550)
    p3 = (20, 230, 370, 250)
    p4 = (20, 510, 370, 270)
    sorted_panels = _sort_panels_reading_order([p4, p2, p3, p1], right_to_left=True)
    assert sorted_panels == [p1, p2, p3, p4]

    regions = [
        {"text": "left-bottom", "lines": [[[40, 530], [120, 530], [120, 560], [40, 560]]]},
        {"text": "right-tall", "lines": [[[500, 300], [600, 300], [600, 330], [500, 330]]]},
        {"text": "left-top", "lines": [[[40, 250], [120, 250], [120, 280], [40, 280]]]},
        {"text": "top-full", "lines": [[[600, 50], [700, 50], [700, 80], [600, 80]]]},
    ]
    order = order_regions_for_reading(
        regions,
        right_to_left=True,
        panels=[p4, p2, p3, p1],
    )
    assert order == [3, 1, 2, 0]

    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")

    img = np.full((800, 800), 255, dtype=np.uint8)
    for x, y, w, h in (p1, p2, p3, p4):
        cv2.rectangle(img, (x, y), (x + w, y + h), 60, thickness=-1)
    img_path = tmp_path / "panels.png"
    ok, encoded = cv2.imencode(".png", img)
    assert ok
    img_path.write_bytes(encoded.tobytes())

    detected = detect_manga_panels(img_path)
    assert len(detected) >= 4


def test_audit_project_translations(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.manifest import audit_project_translations

    ch_dir = tmp_path / "ch_qa"
    p0 = _write_dummy_image(ch_dir / "1.png")
    j0 = _write_page_json(
        p0,
        [
            {"text": "おはよう", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": "アリス", "translation": "爱丽丝・莉泽", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": "行くぞ！", "translation": "去吧ぞ", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": "！？", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
        ],
    )
    proj = create_project([str(ch_dir)], profile="default")
    proj["pages"][0]["json_path"] = str(j0)

    report = audit_project_translations(proj, target_lang="CHS")
    assert report["ok"] is False
    assert report["empty_count"] == 1
    assert report["residual_kana_count"] == 1
    assert report["total_issues"] == 2
    kinds = {item["kind"] for item in report["issues"]}
    assert kinds == {"empty_translation", "residual_kana"}

    jp_report = audit_project_translations(proj, target_lang="JPN")
    assert jp_report["residual_kana_count"] == 0


def test_cli_text_qa_and_doctor_commands(tmp_path: Path) -> None:
    from click.testing import CliRunner
    from cli_anything.manga_translator.core.doctor import format_doctor_report, run_doctor
    from cli_anything.manga_translator.manga_translator_cli import cli

    ch_dir = tmp_path / "ch_cli_qa"
    p0 = _write_dummy_image(ch_dir / "1.png")
    j0 = _write_page_json(
        p0,
        [
            {"text": "おはよう", "translation": "", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
            {"text": "行くぞ", "translation": "去吧ぞ", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
        ],
    )
    proj = create_project([str(ch_dir)], profile="default")
    proj["pages"][0]["json_path"] = str(j0)
    proj_file = tmp_path / "qa_proj.json"
    save_project(proj, proj_file)

    runner = CliRunner()
    res_qa = runner.invoke(cli, ["--json", "--project", str(proj_file), "text", "qa"])
    assert res_qa.exit_code == 0, res_qa.output
    qa_data = json.loads(res_qa.output)
    assert qa_data["ok"] is False
    assert qa_data["empty_count"] == 1
    assert qa_data["residual_kana_count"] == 1

    res_strict = runner.invoke(cli, ["--json", "--project", str(proj_file), "text", "qa", "--strict"])
    assert res_strict.exit_code == 2

    # Doctor check on isolated fake repo root
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / "manga_translator").mkdir(parents=True)
    (fake_repo / "config").mkdir(parents=True)
    (fake_repo / "agent-harness").mkdir(parents=True)
    (fake_repo / "config" / "cli_config.example.json").write_text(
        json.dumps({"via": "agent", "self_translate": True}), encoding="utf-8"
    )
    doc = run_doctor(repo_root=fake_repo, check_api=False, check_gemlatch=False)
    assert doc["ok"] is True
    assert doc["summary"]["error"] == 0
    rendered = format_doctor_report(doc)
    assert "manga-translator-ui-cli doctor" in rendered
    assert "HEALTHY" in rendered

    res_doc = runner.invoke(cli, ["--json", "doctor", "--no-api", "--no-gemlatch"])
    assert res_doc.exit_code == 0, res_doc.output
    doc_json = json.loads(res_doc.output)
    assert "checks" in doc_json and "summary" in doc_json


def test_round1_audit_regressions(tmp_path: Path) -> None:
    from cli_anything.manga_translator.core.doctor import _check_gemlatch
    from cli_anything.manga_translator.core.manifest import (
        _sort_panels_reading_order,
        audit_project_translations,
        order_regions_for_reading,
    )

    # 1. Touching/slightly-overlapping horizontal gutter (gap <= 0 within tol) still splits cleanly.
    p_top = (0, 0, 1000, 302)
    p_bot_r = (510, 300, 490, 600)
    p_bot_l = (0, 300, 490, 600)
    assert _sort_panels_reading_order([p_bot_l, p_bot_r, p_top], right_to_left=True) == [
        p_top,
        p_bot_r,
        p_bot_l,
    ]

    # 2. High-res 4K page: exterior bubble near tall right panel edge matches right panel, not unmatched.
    panels_4k = [(2000, 100, 1800, 3600), (100, 100, 1800, 3600)]
    regs_4k = [
        {"lines": [[[200, 200], [500, 200], [500, 400], [200, 400]]]},      # inside left panel
        {"lines": [[[2900, 20], [3100, 20], [3100, 80], [2900, 80]]]},      # 20px above tall right panel edge (center is >1800px away)
    ]
    assert order_regions_for_reading(regs_4k, right_to_left=True, panels=panels_4k) == [1, 0]

    # 3. audit_project_translations tracks pages_skipped_missing_json.
    ch_dir = tmp_path / "ch_missing_json"
    _write_dummy_image(ch_dir / "1.png")
    proj = create_project([str(ch_dir)], profile="default")
    rep = audit_project_translations(proj, target_lang="CHS")
    assert rep["pages_checked"] == 0
    assert rep["pages_skipped_missing_json"] == 1

    # 4. _check_gemlatch handles malformed non-numeric port/cdp_port gracefully.
    chk = _check_gemlatch({"via": "agent", "port": "bad", "cdp_port": "oops", "gemlatch_bin": "__nonexistent__"})
    assert chk["status"] == "warn"


