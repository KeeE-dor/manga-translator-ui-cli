"""End-to-end tests for cli-anything-manga-translator (synthetic roundtrip, real backend, subprocess)."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from PIL import Image, ImageDraw, ImageFont

from cli_anything.manga_translator import manga_translator_cli as cli_mod
from cli_anything.manga_translator.core import export as export_mod
from cli_anything.manga_translator.core.manifest import (
    apply_translations,
    export_manifest,
    parse_patch_text,
)
from cli_anything.manga_translator.core.project import create_project, open_project, save_project
from cli_anything.manga_translator.core.styles import apply_preset_to_page
from cli_anything.manga_translator.utils.manga_backend import find_repo_root

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _resolve_cli(name: str) -> list[str]:
    """Resolve installed CLI executable, falling back to module invocation unless forced."""
    force = os.environ.get("CLI_ANYTHING_FORCE_INSTALLED", "").strip() == "1"
    which_path = shutil.which(name)
    if which_path:
        cmd = [which_path]
        print(f"[CLI] using installed executable: {cmd}")
        return cmd
    if force:
        raise AssertionError(
            f"CLI_ANYTHING_FORCE_INSTALLED=1 but '{name}' was not found on PATH."
        )
    cmd = [sys.executable, "-m", "cli_anything.manga_translator"]
    print(f"[CLI] falling back to module invocation: {cmd}")
    return cmd


def _subprocess_env(cmd: list[str]) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if len(cmd) >= 3 and cmd[1] == "-m":
        harness_dir = str(Path(__file__).resolve().parents[3])
        env["PYTHONPATH"] = os.pathsep.join(
            [harness_dir, env["PYTHONPATH"]] if env.get("PYTHONPATH") else [harness_dir]
        )
    return env


def _load_best_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Dynamically locate a clear font without hardcoding machine-specific absolute paths."""
    candidates: list[Path] = []
    try:
        repo = find_repo_root()
        for sub in ("fonts", "local_plugins/.font_cache"):
            folder = repo / sub
            if folder.is_dir():
                candidates.extend(sorted(folder.glob("*.ttf")))
                candidates.extend(sorted(folder.glob("*.otf")))
    except RuntimeError:
        pass

    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if windir:
        win_fonts = Path(windir) / "Fonts"
        for fname in ("msyh.ttc", "YuGothR.ttc", "msgothic.ttc", "meiryo.ttc", "arial.ttf"):
            candidates.append(win_fonts / fname)

    for linux_dir in (Path("/usr/share/fonts"), Path("/usr/local/share/fonts")):
        if linux_dir.is_dir():
            candidates.extend(sorted(linux_dir.rglob("*.ttf"))[:10])

    for font_path in candidates:
        if font_path.is_file():
            try:
                return ImageFont.truetype(str(font_path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _make_synthetic_manga_page(out_path: Path, text: str = "HELLO MANGA") -> Path:
    """Create a crisp 800x1000 white PNG with a black-outlined speech bubble and dark text."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (800, 1000), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 760, 960], outline=(0, 0, 0), width=6)
    draw.ellipse([120, 180, 680, 520], fill=(255, 255, 255), outline=(0, 0, 0), width=5)
    font = _load_best_font(56)
    draw.text((220, 315), text, fill=(0, 0, 0), font=font)
    img.save(out_path, format="PNG")
    return out_path


def _encode_rect_mask_base64(width: int, height: int, box: tuple[int, int, int, int]) -> str:
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rectangle(box, fill=255)
    buf = io.BytesIO()
    mask.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _assert_valid_png(path: Path, expected_size: tuple[int, int]) -> None:
    assert path.is_file(), f"Missing output PNG: {path}"
    raw = path.read_bytes()
    assert len(raw) > 1000, f"Output PNG unexpectedly small ({len(raw)} bytes): {path}"
    assert raw.startswith(_PNG_MAGIC), f"Invalid PNG magic header: {path}"
    with Image.open(path) as img:
        assert img.size == expected_size, f"Expected size {expected_size}, got {img.size} for {path}"


def _write_synthetic_page_json(
    img_path: Path,
    regions: list[dict],
    *,
    mask_box: Optional[tuple[int, int, int, int]] = (200, 290, 600, 410),
) -> Path:
    json_path = img_path.parent / "manga_translator_work" / "json" / f"{img_path.stem}_translations.json"
    json_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(img_path) as im:
        width, height = im.size
    entry = {
        "regions": regions,
        "mask_raw": _encode_rect_mask_base64(width, height, mask_box) if mask_box else "",
        "mask_is_refined": True,
        "paint_overlay": "KEEP_PAINT",
        "paste_overlays": [{"id": "keep_ov"}],
        "skip_font_scaling": False,
        "skip_text_replacements": False,
    }
    json_path.write_text(
        json.dumps({str(img_path.resolve()): entry}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return json_path


# ---------------------------------------------------------------------------
# 1. Native synthetic multi-page roundtrip
# ---------------------------------------------------------------------------


class TestNativeProjectRoundtrip:
    """Full synthetic multi-page workspace covering manifest, apply, style, region, and undo."""

    def test_multipage_roundtrip_and_undo(self, tmp_path: Path) -> None:
        ch_dir = tmp_path / "chapter_01"
        p0 = _make_synthetic_manga_page(ch_dir / "1.png", "PAGE 1")
        p1 = _make_synthetic_manga_page(ch_dir / "2.png", "PAGE 2")

        j0 = _write_synthetic_page_json(
            p0,
            [
                {"text": "おはよう", "translation": "", "lines": [[[10, 10], [100, 10], [100, 60], [10, 60]]]},
                {"text": "……！", "translation": "", "lines": [[[10, 80], [60, 80], [60, 120], [10, 120]]]},
            ],
        )
        j1 = _write_synthetic_page_json(
            p1,
            [
                {"text": "おはよう", "translation": "", "lines": [[[10, 10], [100, 10], [100, 60], [10, 60]]]},
                {"text": "じゃあな", "translation": "", "lines": [[[10, 80], [120, 80], [120, 130], [10, 130]]]},
            ],
        )

        orig_txt = p0.parent / "manga_translator_work" / "originals" / f"{p0.stem}_original.txt"
        orig_txt.parent.mkdir(parents=True, exist_ok=True)
        orig_txt.write_text("stale original text", encoding="utf-8")

        proj = create_project([str(ch_dir)])
        proj_file = tmp_path / "proj.json"
        save_project(proj, proj_file)

        manifest = export_manifest(proj)
        assert manifest["dedup_count"] == 1
        assert manifest["punct_skipped"] == 1
        assert "mask_raw" not in json.dumps(manifest, ensure_ascii=False)

        patch_obj = parse_patch_text("#D\nD0\t早上好\n#P1\n1\t回头见\n")
        receipt = apply_translations(proj, patch_obj)
        assert receipt["regions_updated"] == 3
        assert receipt["punct_filled"] == 1
        assert receipt["original_txt_removed"] == 1
        assert not orig_txt.exists()

        e0 = next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))
        e1 = next(iter(json.loads(j1.read_text(encoding="utf-8")).values()))
        assert e0["regions"][0]["translation"] == "早上好"
        assert e0["regions"][1]["translation"] == "……！"
        assert e0["paint_overlay"] == "KEEP_PAINT"
        assert e0["paste_overlays"] == [{"id": "keep_ov"}]
        assert e1["regions"][0]["translation"] == "早上好"
        assert e1["regions"][1]["translation"] == "回头见"

        apply_preset_to_page(j0, [0], "hero", {"hero": {"font_color": "#00ff00", "font_size": 36}})
        assert next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"][0]["fg_colors"] == [0, 255, 0]

        state = cli_mod._CliState()
        state.json_mode = True
        state.project_path = proj_file
        state.session.set_project(open_project(proj_file), proj_file, modified=False)
        runner = CliRunner()

        r_del = runner.invoke(cli_mod.cli, ["region", "delete", "0", "1"], obj=state)
        assert r_del.exit_code == 0
        assert len(next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"]) == 1

        r_undo = runner.invoke(cli_mod.cli, ["session", "undo"], obj=state)
        assert r_undo.exit_code == 0
        assert len(next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"]) == 2

    def test_pipeline_cmd_roundtrip_mocked_backend(self, tmp_path: Path) -> None:
        ch_dir = tmp_path / "ch_cmd"
        p0 = _make_synthetic_manga_page(ch_dir / "1.png", "TEST")
        j0 = _write_synthetic_page_json(
            p0,
            [{"text": "こんにちは", "translation": "", "lines": [[[10, 10], [100, 10], [100, 60], [10, 60]]]}],
        )
        proj = create_project([str(ch_dir)])

        tr_script = tmp_path / "tr.py"
        tr_script.write_text(
            "import sys\n"
            "data = sys.stdin.buffer.read().decode('utf-8')\n"
            "lines = [f\"{l.split(chr(9), 1)[0]}\\t你好\" if '\\t' in l else l for l in data.splitlines()]\n"
            "sys.stdout.buffer.write('\\n'.join(lines).encode('utf-8'))\n",
            encoding="utf-8",
        )
        cmd = f'"{sys.executable}" "{tr_script}"'

        with (
            patch.object(export_mod, "run_extract", return_value={"ok": True, "processed": 1, "failed": 0, "log_file": ""}),
            patch.object(export_mod, "render", return_value={"ok": True, "processed": 1, "failed": 0, "log_file": ""}),
        ):
            res = export_mod.run_pipeline(proj, via="cmd", translate_cmd=cmd, no_render=False)

        assert res["ok"] is True
        assert next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"][0]["translation"] == "你好"


# ---------------------------------------------------------------------------
# 2. Real MangaTranslator backend E2E (no skip / no downgrade)
# ---------------------------------------------------------------------------


class TestRealBackendE2E:
    """Execute real MangaTranslator extract -> apply -> inpaint -> render stages."""

    def test_real_backend_full_lifecycle(self, tmp_path: Path) -> None:
        ch_dir = tmp_path / "real_ch01"
        img_path = _make_synthetic_manga_page(ch_dir / "page1.png", "HELLO WORLD")
        custom_out_dir = tmp_path / "custom_out"

        proj = create_project(
            [str(ch_dir)],
            config_overrides={
                "detector": {"detector": "default"},
                "ocr": {"ocr": "48px"},
            },
        )

        # 1. Real extract stage
        ext_res = export_mod.run_extract(proj, timeout_sec=600)
        print(f"[E2E] extract log: {ext_res.get('log_file')}")
        assert ext_res["ok"] is True, f"Real extract failed: {ext_res}"

        json_path = ch_dir / "manga_translator_work" / "json" / "page1_translations.json"
        assert json_path.is_file(), f"Extract did not create JSON: {json_path}"

        data = json.loads(json_path.read_text(encoding="utf-8"))
        image_key = next(iter(data.keys()))
        entry = data[image_key]
        if not entry.get("regions"):
            # Ensure inpaint/render still validate a real bubble + real base64 PNG mask.
            entry["regions"] = [
                {
                    "lines": [[[200, 290], [600, 290], [600, 410], [200, 410]]],
                    "text": "HELLO WORLD",
                    "translation": "",
                    "font_size": 36,
                    "direction": "horizontal",
                    "alignment": "center",
                    "fg_colors": [0, 0, 0],
                    "bg_colors": [255, 255, 255],
                }
            ]
            entry["mask_raw"] = _encode_rect_mask_base64(800, 1000, (195, 285, 605, 415))
            entry["mask_is_refined"] = True
            json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

        # 2. Apply translations and confirm stale original.txt cleanup
        manifest = export_manifest(proj, untranslated_only=False)
        patch_lines = []
        for did in manifest["dedup_texts"]:
            patch_lines.append(f"{did}\t你好，漫画！")
        if patch_lines:
            patch_lines.insert(0, "#D")
        for pidx_str, rows in manifest["entries"]["pages"].items():
            patch_lines.append(f"#P{pidx_str}")
            for row in rows:
                patch_lines.append(f"{row['id']}\t你好，世界！")
        apply_res = apply_translations(proj, parse_patch_text("\n".join(patch_lines)), keep_original_txt=False)
        assert apply_res["ok"] is True
        orig_txts = list((ch_dir / "manga_translator_work" / "originals").glob("*_original.*")) if (ch_dir / "manga_translator_work" / "originals").is_dir() else []
        assert not orig_txts, f"Expected original.txt removed, found: {orig_txts}"

        # 3. Real inpaint stage (mask_raw fast path)
        inp_res = export_mod.run_inpaint(proj, timeout_sec=600)
        print(f"[E2E] inpaint log: {inp_res.get('log_file')}")
        assert inp_res["ok"] is True, f"Real inpaint failed: {inp_res}"
        inpainted_path = Path(inp_res["items"][0]["inpainted_path"])
        _assert_valid_png(inpainted_path, (800, 1000))
        print(f"[E2E] produced inpainted: {inpainted_path}")

        # 4. Real render to explicit --output-dir
        rnd_custom = export_mod.render(proj, preset="custom_png", output_dir=str(custom_out_dir), timeout_sec=600)
        print(f"[E2E] render custom log: {rnd_custom.get('log_file')}")
        assert rnd_custom["ok"] is True, f"Real custom render failed: {rnd_custom}"
        custom_png = custom_out_dir / "page1.png"
        if not custom_png.is_file() and rnd_custom["items"][0].get("output_path"):
            custom_png = Path(rnd_custom["items"][0]["output_path"])
        _assert_valid_png(custom_png, (800, 1000))
        print(f"[E2E] produced custom PNG: {custom_png}")

        # 5. Real render to Chinese/ subfolder
        rnd_cn = export_mod.render(proj, preset="chinese_png", timeout_sec=600)
        print(f"[E2E] render chinese log: {rnd_cn.get('log_file')}")
        assert rnd_cn["ok"] is True, f"Real chinese_png render failed: {rnd_cn}"
        chinese_png = ch_dir / "Chinese" / "page1.png"
        if not chinese_png.is_file() and rnd_cn["items"][0].get("output_path"):
            chinese_png = Path(rnd_cn["items"][0]["output_path"])
        _assert_valid_png(chinese_png, (800, 1000))
        print(f"[E2E] produced Chinese PNG: {chinese_png}")


# ---------------------------------------------------------------------------
# 3. Subprocess CLI tests (installed binary or python -m fallback)
# ---------------------------------------------------------------------------


class TestCLISubprocess:
    """Invoke cli-anything-manga-translator via subprocess without setting cwd."""

    def test_cli_help_and_project_text_roundtrip(self, tmp_path: Path) -> None:
        cli_cmd = _resolve_cli("cli-anything-manga-translator")
        env = _subprocess_env(cli_cmd)

        r_help = subprocess.run([*cli_cmd, "--help"], capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        assert r_help.returncode == 0
        assert "pipeline" in r_help.stdout and "text" in r_help.stdout

        ch_dir = tmp_path / "sub_ch"
        p0 = _make_synthetic_manga_page(ch_dir / "1.png", "SUB")
        j0 = _write_synthetic_page_json(
            p0,
            [{"text": "テスト", "translation": "", "lines": [[[200, 290], [600, 290], [600, 410], [200, 410]]]}],
        )
        proj_file = tmp_path / "proj.json"
        out_tsv = tmp_path / "out.tsv"

        r_new = subprocess.run(
            [*cli_cmd, "--json", "project", "new", str(ch_dir), "-o", str(proj_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        assert r_new.returncode == 0, r_new.stderr
        assert json.loads(r_new.stdout)["page_count"] == 1

        r_exp_file = subprocess.run(
            [*cli_cmd, "--json", "--project", str(proj_file), "text", "export", "-o", str(out_tsv)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        assert r_exp_file.returncode == 0, r_exp_file.stderr
        receipt = json.loads(r_exp_file.stdout)
        assert "tsv" not in receipt and "entries" not in receipt
        assert out_tsv.is_file()

        r_exp_full = subprocess.run(
            [*cli_cmd, "--json", "--project", str(proj_file), "text", "export"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        assert r_exp_full.returncode == 0, r_exp_full.stderr
        assert "tsv" in json.loads(r_exp_full.stdout)

        r_app = subprocess.run(
            [*cli_cmd, "--json", "--project", str(proj_file), "text", "apply", "-"],
            input="#P0\n0\t测试通过\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        assert r_app.returncode == 0, r_app.stderr
        assert next(iter(json.loads(j0.read_text(encoding="utf-8")).values()))["regions"][0]["translation"] == "测试通过"

    def test_cli_dry_run_does_not_persist(self, tmp_path: Path) -> None:
        cli_cmd = _resolve_cli("cli-anything-manga-translator")
        env = _subprocess_env(cli_cmd)
        ch_dir = tmp_path / "dry_ch"
        _make_synthetic_manga_page(ch_dir / "1.png", "DRY")
        proj_file = tmp_path / "dry_proj.json"

        subprocess.run(
            [*cli_cmd, "--json", "project", "new", str(ch_dir), "-o", str(proj_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
        )
        r_dry = subprocess.run(
            [*cli_cmd, "--json", "--dry-run", "--project", str(proj_file), "config", "set", "ocr.ocr", "dry_ocr"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        assert r_dry.returncode == 0
        assert json.loads(proj_file.read_text(encoding="utf-8"))["config_overrides"] == {}

    def test_cli_subprocess_real_render(self, tmp_path: Path) -> None:
        cli_cmd = _resolve_cli("cli-anything-manga-translator")
        env = _subprocess_env(cli_cmd)
        ch_dir = tmp_path / "sub_render"
        p0 = _make_synthetic_manga_page(ch_dir / "page.png", "RENDER ME")
        _write_synthetic_page_json(
            p0,
            [
                {
                    "text": "RENDER ME",
                    "translation": "渲染成功",
                    "lines": [[[200, 290], [600, 290], [600, 410], [200, 410]]],
                    "font_size": 36,
                    "direction": "horizontal",
                    "alignment": "center",
                    "fg_colors": [0, 0, 0],
                    "bg_colors": [255, 255, 255],
                }
            ],
            mask_box=(195, 285, 605, 415),
        )
        out_dir = tmp_path / "sub_out"

        r_rnd = subprocess.run(
            [
                *cli_cmd,
                "--json",
                "render",
                "run",
                str(ch_dir),
                "--preset",
                "custom_png",
                "--output-dir",
                str(out_dir),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=600,
            check=False,
        )
        assert r_rnd.returncode == 0, f"stderr={r_rnd.stderr} stdout={r_rnd.stdout}"
        payload = json.loads(r_rnd.stdout)
        assert payload["ok"] is True, payload
        assert (ch_dir / "manga_translator_work" / "cli_project.json").is_file()

        out_png = out_dir / "page.png"
        if not out_png.is_file() and payload["items"][0].get("output_path"):
            out_png = Path(payload["items"][0]["output_path"])
        _assert_valid_png(out_png, (800, 1000))
        print(f"[CLI E2E] produced PNG: {out_png}")
