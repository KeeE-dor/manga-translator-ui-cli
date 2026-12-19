# MANGA_TRANSLATOR.md — Software Harness SOP

This document defines the software-specific Standard Operating Procedure for `cli-anything-manga-translator`. It extends the core CLI-Anything methodology specified in `HARNESS.md` (not duplicated here).

## 1. Architecture Analysis

`cli-anything-manga-translator` wraps the existing `manga-translator-ui` codebase without modifying any Git-tracked source files and without reimplementing detection, OCR, inpainting, or typesetting logic.

### Core Engine Workflows (`MangaTranslator`)
- **Extract stage (`template=True, save_text=True, save_mask=True`)**: Runs real detection, OCR, textline merging, and mask refinement via `MangaTranslator.translate_batch(...)`. Persists region geometry, source `text`, and base64-encoded refined mask (`mask_raw`, `mask_is_refined=True`) into `manga_translator_work/json/<stem>_translations.json`, and sets `skip_font_scaling=False` so future rendering executes smart layout.
- **Inpaint stage (`inpaint_only=True, save_text=True`)**:
  - **Fast path**: When `manga_translator_work/json/<stem>_translations.json` already contains `mask_raw`, the backend subprocess decodes the mask and invokes `MangaTranslator._run_inpainting(...)` plus `_save_inpainted_image(...)` directly—skipping detection and OCR—and writes to `manga_translator_work/inpainted/<stem>_inpainted.<ext>`.
  - **Full path**: Images lacking a project JSON or mask fall back to `MangaTranslator.translate_batch(...)` with `inpaint_only=True`.
- **Render stage (`load_text=True, save_text=True`)**: Invokes `MangaTranslator.translate_batch(...)` in `load_text` mode using the real Qt offscreen renderer and `local_plugins/custom_enhancements.py`. Reads updated `regions`, `mask_raw`, style overrides, and overlays directly from `*_translations.json`.
- **Built-in translate stage (`translate_builtin`)**: Runs standard `MangaTranslator.translate_batch(...)` with `save_text=True` for direct API translation inside the engine.

### Project Data Model (`manga_translator_work/json/<stem>_translations.json`)
Each JSON file maps the image key to a dictionary containing:
- `regions`: List of text blocks (`lines`, `text`, `translation`, `font_family`, `font_size`, `font_color`/`fg_colors`, `stroke_color`/`bg_colors`, `stroke_width`, `line_spacing`, `letter_spacing`, `direction`, `alignment`, `angle`, etc.).
- `mask_raw` / `mask_is_refined`: Base64 PNG mask used by inpainting and rendering.
- `paint_overlay` / `stamp_overlay` / `paste_overlay` / `paste_overlays`: Editor canvas layers. All CLI write-backs preserve these fields verbatim.
- `skip_font_scaling` / `skip_text_replacements`: Layout and replacement flags controlled during apply/render.
- `upscale_ratio` / `upscaler` / `colorizer` / `last_export_dir` / `last_output_path`: Metadata preserved across updates.

### Custom Plugin Compatibility (`local_plugins/custom_enhancements.py`)
The backend runner loads `local_plugins.custom_enhancements.install_import_hook()` prior to importing `MangaTranslator`. When `save_to_chinese_dir` is toggled for a single CLI invocation (or disabled implicitly because an explicit `--output-dir` is supplied), the runner restores the previous persisted flag in `config/local_user_enhancements.json` inside a `finally:` block so GUI preferences remain intact.

## 2. GUI Action to CLI Command Mapping

| GUI Action | CLI Command |
| --- | --- |
| Add images / folders & pick profile | `project new -o proj.json --profile default <inputs...>` |
| Open / inspect project status | `project open proj.json` / `project status` / `project info` |
| List OCR / inpainter profiles | `project profiles` |
| Edit runtime config overrides | `config show` / `config set <dot.key> <value>` / `config unset <dot.key>` |
| Export Original Text (detect + OCR + mask) | `extract run` |
| Export compact text for external translation | `text export` |
| Import translated text into project JSON | `text apply <patch.tsv\|patch.json>` |
| Zero-popup external LLM translation via GemLatch | `translate check-gemlatch` / `translate gemlatch` |
| Browse / edit / remove text regions | `region list` / `region set` / `region delete` |
| Manage saved style presets | `style list-presets` / `style apply-preset` |
| Inpaint Only (fast reuse of `mask_raw`) | `render inpaint` |
| Import Translation and Render | `render run --preset chinese_png` |
| End-to-end automated pipeline | `pipeline run --via gemlatch\|cmd\|builtin` |
| Undo / redo project edits | `session undo` / `session redo` / `session history` |
| Interactive terminal shell | `cli-anything-manga-translator` or `repl` |

## 3. Rendering Gap Assessment

- **Zero reimplementation**: Every detection, OCR, mask refinement, inpainting, colorization, upscaling, and rendering operation executes in an isolated backend subprocess importing the real `MangaTranslator` class.
- **Process isolation for VRAM**: Because each stage executes in a dedicated subprocess that exits upon completion, CUDA/ONNX VRAM is released immediately back to the OS between extract, translation, inpaint, and render stages.
- **Zero stdout pollution**: All backend logging and engine stdout/stderr are redirected to `result/cli_backend_<stage>_<timestamp>.log`. Structured results are passed via a temporary JSON file so `--json` mode emits strictly single-line valid JSON.
- **Remaining gap**: Interactive brush/stamp pixel editing and manual polygon dragging remain GUI-only editor workflows; the CLI preserves all `paint_overlay`, `stamp_overlay`, and `paste_overlays` layers verbatim when modifying text or styles.

## 4. Ultra-Low-Token Protocol & `_preprocess_load_text_mode` Guard

### Compact TSV + `#D` Dedup Pool + Punctuation Passthrough
To minimize token overhead during LLM translation:
1. **Payload stripping**: `mask_raw`, `paint_overlay`, `stamp_overlay`, `paste_overlay`, and `paste_overlays` are stripped completely during export.
2. **Punctuation passthrough**: Regions containing only whitespace, digits, symbols, or punctuation (no lexical CJK/Latin/Hangul/Kana letters, e.g., `…`, `！？`, `♡`, `——`, `01`, `♪`) are omitted from the translation prompt and recorded in `project.dedup_state.punct_passthrough` to be copied verbatim on apply.
3. **Cross-page deduplication (`#D`)**: Identical normalized strings occurring 2+ times are hoisted once into the `#D` pool (`D0`, `D1`, ...). Individual `#P<page_idx>` sections emit only unique lines. Multiline strings escape newlines as literal `\\n` and tabs as spaces so each region occupies strictly one line.
4. **GemLatch zero-popup outsourcing**: `core/gemlatch_translator.py` validates `http://127.0.0.1:<port>/health` (bypassing system proxies), slices pages into bounded batches (`--batch-regions`), dispatches `gemlatch delegate --template recon --allow-text-sentinel` (batch 1 with `--new-chat --mention`, subsequent batches and missing-line retries with `--continue`), forbids file writes in Gemini Web, and parses TSV strictly between `<<<TRANSLATIONS_START>>>` and `<<<TRANSLATIONS_END>>>`.

Example Compact TSV payload:
```text
#D
D0	あっ
#P0
0	お兄ちゃん、起きて！
```

### Preventing Stale `*_original.txt` Overwrites (`_preprocess_load_text_mode`)
Before running `load_text` rendering, `MangaTranslator._preprocess_load_text_mode()` searches `manga_translator_work/originals/<stem>_original.txt` and `manga_translator_work/translations/<stem>_translated.txt` (preferring `_original.txt`). If a stale `_original.txt` exported during the extract stage still exists on disk, `safe_update_large_json_from_text()` will overwrite the newly applied translations in `*_translations.json` with the untranslated source text.

Therefore, `text apply` removes `manga_translator_work/originals/<stem>_original.*` automatically after atomically updating each JSON file (unless `--keep-original-txt` is explicitly requested), and sets `skip_font_scaling=False` (unless locked by the manual editor) and `skip_text_replacements=False` prior to rendering.

## 5. Environment Discovery (No Hardcoded Paths)

- `MANGA_TRANSLATOR_HOME`: Explicit override for the repository root (auto-detected by walking upward for `manga_translator/manga_translator.py`).
- `MANGA_TRANSLATOR_PYTHON`: Explicit override for the backend Python executable (auto-detected via `packaging/python`, `.venv`, current `sys.executable`, or Conda `manga-env`).
- `GEMLATCH_BIN`: Explicit override for the `gemlatch` binary (auto-detected via `PATH` and common user bin directories).
