# cli-anything-manga-translator

Agent-native CLI harness for `manga-translator-ui` providing GPU-accelerated extraction, ultra-low-token Compact TSV translation manifests, zero-popup GemLatch outsourcing, mask-reuse inpainting for manual typesetting, and final offscreen Qt rendering — without modifying any Git-tracked engine files.

## Key Features

- **Zero reimplementation**: Every detection, OCR, mask refinement, inpainting, and rendering stage runs the real `MangaTranslator` engine in an isolated subprocess that releases CUDA/ONNX VRAM immediately upon exit.
- **Zero stdout pollution**: Backend logs go to `result/cli_backend_<stage>_<timestamp>.log`; `--json` mode emits strictly single-line JSON on stdout.
- **Ultra-low-token Compact TSV**: Strips `mask_raw` and editor overlays (`paint_overlay`, `stamp_overlay`, `paste_overlays`), hoists cross-page duplicate lines into `#D`, skips punctuation-only bubbles via passthrough, and escapes multiline dialogue as literal `\n`.
- **Safe round-trip with Qt Editor**: Automatically removes stale `manga_translator_work/originals/*_original.txt` files after `text apply` so `_preprocess_load_text_mode()` never overwrites applied translations.
- **Single-command auto-project mode**: `extract run`, `render inpaint`, `render run`, and `pipeline run` accept optional input paths and automatically create or load `<dir>/manga_translator_work/cli_project.json` when `--project` is omitted.

## Prerequisites

- Local `manga-translator-ui` repository (with `manga_translator/manga_translator.py`).
- Python `>=3.10` with the local Conda environment `manga-env` (or an equivalent interpreter containing `torch`, `cv2`, `pydantic`, and `manga_translator` dependencies).
- Optional: `gemlatch` CLI and local GemLatch gateway (`http://127.0.0.1:3006/health`) for zero-popup external LLM translation outsourcing.

### Environment Discovery (No Hardcoded Paths)

| Environment Variable | Purpose | Auto-Discovery Fallback |
| --- | --- | --- |
| `MANGA_TRANSLATOR_HOME` | Override repository root | Walks upward from package directory and cwd for `manga_translator/manga_translator.py` |
| `MANGA_TRANSLATOR_PYTHON` | Override backend Python executable | Checks `packaging/python`, `.venv`, active `sys.executable`, then Conda `manga-env` |
| `GEMLATCH_BIN` | Override `gemlatch` executable | Searches `PATH`, `~/.cargo/bin`, `~/.local/bin`, `~/bin`, and cwd |

## Installation

Install in editable mode from the repository root (PEP 420 namespace package — do **not** add `agent-harness/cli_anything/__init__.py`):

```bash
pip install -e agent-harness
```

Verify installation:

```bash
cli-anything-manga-translator --help
```

## Global Options

- `--json`: Emit compact single-line JSON output to stdout (ideal for agents).
- `--project <path.json>`: Load an existing project JSON file.
- `--dry-run`: Preview edits without persisting automatic project or page JSON changes.
- `--version`: Print CLI version.

## Command Groups Reference

| Group | Subcommands | Description |
| --- | --- | --- |
| `project` | `new`, `open`, `save`, `info`, `status`, `profiles` | Scan folders/images with natural sorting (`2.png` < `10.png`), skip `Chinese/` and `manga_translator_work/` (unless directly passed as root), inspect lifecycle statuses, and list OCR/inpainter profiles. |
| `config` | `show`, `set`, `unset` | Read or update dotted `config_overrides` keys (e.g., `ocr.ocr baberu_ocr`) with automatic save and session undo snapshots. |
| `extract` | `run [INPUTS...]` | Run `template+save_text` extraction to produce `manga_translator_work/json/<stem>_translations.json` with `mask_raw`. Auto-creates `cli_project.json` if `--project` is omitted. |
| `translate` | `check-gemlatch`, `gemlatch` | Probe local GemLatch gateway health (bypassing proxies) or run batched delegation with automatic missing-line `--continue` retries. |
| `text` | `export`, `apply <FILE\|->` | Export Compact TSV manifests (or compact receipt when both `-o` and `--json` are set) and apply TSV/JSON patches from a file or stdin (`-`). |
| `region` | `list`, `set`, `delete` | Inspect, edit text/style attributes, or remove individual bubbles (with full `session undo` restoration). |
| `style` | `list-presets`, `apply-preset` | Load `app.saved_style_presets` from `config/config.json` and apply presets to selected or all regions while keeping `font_color`/`fg_colors` and `stroke_color`/`bg_colors` synchronized. |
| `render` | `presets`, `inpaint [INPUTS...]`, `run [INPUTS...]` | List export presets, run fast mask-reuse inpainting into `manga_translator_work/inpainted/`, or render final translated pages to `Chinese/` or `--output-dir`. |
| `pipeline` | `run [INPUTS...]` | End-to-end `extract -> translate -> apply -> [inpaint] -> [render]` supporting `--via gemlatch`, `--via cmd` (with `--translate-cmd`), and `--via builtin`. |
| `session` | `status`, `undo`, `redo`, `history` | Inspect dirty flags and undo/redo stacks; revert project state and page JSON edits (including deleted regions). |
| `repl` | *(default when no subcommand)* | Interactive terminal shell powered by `ReplSkin`. |

## Ultra-Low-Token Compact TSV Protocol

Export strips masks and overlays, skips punctuation-only bubbles (recording them in `project.dedup_state.punct_passthrough`), and hoists duplicate lines across pages into `#D`:

```text
#D
D0	あっ
#P0
0	お兄ちゃん、起きて！
1	次のページへ\n行こう！
```

Return format rules:
- Use tab-separated `<ID>\t<translation>` (optional third column: `<style_preset>`).
- Escape internal newlines as literal `\n`.
- On `text apply`:
  - `#D` entries expand automatically to all mapped `(page_index, region_id)` positions.
  - Punctuation-only regions are filled verbatim without consuming translation tokens.
  - `mask_raw`, `paint_overlay`, `stamp_overlay`, and `paste_overlays` are preserved untouched.
  - `manga_translator_work/originals/<stem>_original.*` files are deleted by default (pass `--keep-original-txt` to retain).
- When running `text export -o out.tsv --json`, stdout returns only a compact receipt (`ok`, `output_file`, `pages`, `total_candidates`, `dedup_count`, `dedup_saved_regions`, `punct_skipped`) so large `tsv`/`entries` payloads never bloat agent context.

## Workflow Examples

### 1. GemLatch Outsourcing — Manual Typesetting Route (Inpaint + Qt Editor)

Run extraction, GemLatch batch translation, apply, and mask-reuse inpainting in a single command (stopping before final text rendering):

```bash
cli-anything-manga-translator --json pipeline run ./ch01 --via gemlatch --inpaint --no-render
```

Then open `./ch01` in the desktop Qt editor to fine-tune fonts, wraps, and brush overlays directly on the cleaned inpainted canvas.

### 2. GemLatch Outsourcing — Automatic Output to `Chinese/`

```bash
cli-anything-manga-translator --json pipeline run ./ch01 --via gemlatch --preset chinese_png
```

Pass `--output-dir ./out --preset custom_png` to write rendered PNGs to a custom directory instead of `Chinese/`.

### 3. External Translator Command (`--via cmd`) via stdin/stdout

```bash
cli-anything-manga-translator --json pipeline run ./ch01 \
  --via cmd \
  --translate-cmd "python my_tsv_translator.py --target zh" \
  --preset chinese_png
```

Or pipe manually using `text export` and `text apply -`:

```bash
cli-anything-manga-translator --project ./ch01/manga_translator_work/cli_project.json text export -o raw.tsv
cat translated.tsv | cli-anything-manga-translator --json --project ./ch01/manga_translator_work/cli_project.json text apply -
```

## GemLatch Exit Codes

| Exit Code | Label | Meaning |
| --- | --- | --- |
| `4` | `needs_human` | Login, CAPTCHA, or manual browser interaction required. |
| `10` | `gateway_unreachable` | Local GemLatch gateway unavailable or delegate disabled; stops immediately without fallback. |
| `12` | `cdp_unavailable` | Chrome DevTools Protocol port unreachable. |
| `13` | `gate_mismatch` | GemLatch gate check mismatch. |
| `15` | `rate_limited` | Upstream web endpoint rate-limited. |

## Running Tests

```bash
PYTHONPATH=agent-harness pytest agent-harness/cli_anything/manga_translator/tests/test_core.py -v --tb=short
```
