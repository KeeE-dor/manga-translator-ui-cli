---
name: "manga-translator-ui-cli"
description: "Agent-native CLI harness for manga-translator-ui supporting GPU detection/OCR extraction, ultra-low-token Compact TSV manifests, zero-popup GemLatch translation outsourcing (1-page incremental batching, periodic prompt refresh, semantic [BR] line-breaks, optional multimodal image context, moderation retry/skip), automatic post-translation cleanup, mask-reuse inpainting, and final rendering."
---

# manga-translator-ui-cli

Agent-native CLI harness wrapping the local `manga-translator-ui` engine (`MangaTranslator`). Each GPU stage runs in an isolated subprocess (freeing VRAM on exit), inherits the repository's `config/config.json` and `local_plugins/custom_enhancements.py`, redirects engine logs to `result/cli_backend_<stage>_<timestamp>.log`, and outputs clean single-line JSON in `--json` mode.

## Lowest-Token One-Command Outsourcing (Recommended, < 150 Agent Tokens)

When the user asks to translate a manga folder or book via GemLatch without bloating the main agent context:

```bash
# Recommended full route (concurrent by default): page-level Extract <-> GemLatch Translate <-> Inpaint & Render into <dir>/Chinese/
manga-translator-ui-cli --json pipeline run "<dir>" --via gemlatch --inpaint --preset chinese_png

# Same route with multimodal visual context (attaches resized <=1280px page JPEG per page; OFF by default)
manga-translator-ui-cli --json pipeline run "<dir>" --via gemlatch --inpaint --preset chinese_png --multimodal

# Force legacy sequential batch mode (full-book extract -> full-book translate -> full-book render)
manga-translator-ui-cli --json pipeline run "<dir>" --via gemlatch --no-concurrent --batch-regions 1 --inpaint --preset chinese_png

# Manual typesetting only (stop after inpaint; user opens <dir> in desktop Qt editor)
manga-translator-ui-cli --json pipeline run "<dir>" --via gemlatch --inpaint --no-render
```

Key built-in GemLatch behaviors:
- **Page-level concurrent pipeline (`--concurrent / --no-concurrent`, default ON for `--via gemlatch`)**: Uses a persistent single-process GPU worker (loads Detector/OCR/LaMa once, zero VRAM contention) in parallel with a GemLatch translation thread. Extracts pages continuously while waiting on Gemini Web, renders each completed page into `<dir>/Chinese/` as soon as its translation arrives, reuses an incremental translation cache for repeated source lines, and supports automatic resume.
- **Customizable multi-page batching with single-page fallback (`--batch-pages`, default `5`)**: Groups up to 5 pages per GemLatch request by default. If a multi-page batch fails, misses lines, or hits content moderation/policy refusal, any completed pages are saved and rendered immediately while remaining pages automatically fall back to **1 page at a time**, each getting up to `--max-retries` (default `3`) independent retries.
- **Moderation retry with fresh chat, full prompt & auto-cleanup (`--max-retries`, default `3`; `--delete-old-chat`, default ON)**: Every retry opens a fresh Gemini Web chat (`--new-chat --mention Gemlatch`), re-sends the full guidelines, default prompt (`dict/system_prompt_hq.yaml`), `[BR]` rules, and glossary, and automatically deletes the previous GemLatch-created conversation from the Gemini sidebar and closes stale Gemini tabs via CDP. If a page still fails after all retries, it is recorded in `skipped_pages` (and skipped from rendering) so the rest of the book finishes cleanly.
- **Decoupled standalone glossary & ephemeral auto-extraction (`--glossary`, `--extract-glossary`, `--save-glossary`)**: Prompt files are strictly read-only (`system_prompt` only). Starting a translation defaults to an empty session glossary unless `--glossary <name_or_path>` (from `dict/glossaries/`) is specified. When `--extract-glossary` is enabled, newly extracted proper nouns/names (`<<<NEW_TERMS_START>>> ... <<<NEW_TERMS_END>>>`) are kept in memory for subsequent batches to preserve consistency and **discarded automatically when translation finishes** unless `--save-glossary` is enabled (which saves to `dict/glossaries/<name>.yaml`).
- **Persistent JSONL progress logs**: Every `pipeline run` and `translate gemlatch` writes real-time structured logs to `result/cli_pipeline_<timestamp>.jsonl` / `result/cli_gemlatch_<timestamp>.jsonl` (plus GPU logs in `result/cli_worker_<timestamp>.log`).
- **Periodic prompt refresh (`--prompt-refresh-every`, default `30`)**: Full guidelines/prompt/glossary are sent on batch 1 and refreshed every 30 batches (`1, 31, 61, ...`); intermediate `--continue` batches stay compact. Pass `0` for batch 1 only.
- **Semantic `[BR]` line-breaks (`--semantic-linebreak / --no-semantic-linebreak`)**: Auto-follows `render.semantic_linebreak` in `config/config.json`, loads `dict/system_prompt_line_break.yaml`, and attaches `L<n>` (`original_region_count`) to source TSV rows so the renderer breaks lines at natural semantic boundaries.
- **Multimodal visual context (`--multimodal / --no-multimodal`, default OFF)**: When enabled, resizes the batch's page image(s) to ≤1280px JPEG and attaches them via `gemlatch delegate --attach ... --attach-any`.
- **Pure-text dialogue coherence (all modes)**: Defaults to `dict/system_prompt_hq.yaml`, dynamically reorders exported bubbles into true right-to-left manga horizontal bands (preserving original region IDs on write-back), injects `--context-size` (default from `config.json`, fallback 3) previous translated pages as multi-turn history (`--via api`) or read-only context (`--via gemlatch` fresh chats / `--via agent`), enforces cross-bubble split-sentence continuity, and disables static translation cache reuse so every line is translated in full page context.
- **Automatic post-translation cleanup**: On `text apply` / `translate gemlatch`, automatically applies `convert_to_simplified` / `convert_to_traditional` (OpenCC) and `remove_trailing_period` from `config/config.json`.
- **Large prompt/glossary files**: Before passing huge JSON prompt files (e.g., 180KB+ with hundreds of glossary entries) via `--prompt-file`, extract `system_prompt` + only glossary entries matching the current manga's `extract_manifest.tsv` to avoid wasting web context.

Notes:
- Passing `<dir>` or `<image>` without `--project` automatically creates or loads `<dir>/manga_translator_work/cli_project.json`.
- For `--via cmd`, pass `--translate-cmd "<command>"` (receives Compact TSV on stdin, outputs translated TSV on stdout).
- Do not dump large TSV manifests directly into agent stdout when writing to disk: use `text export -o manifest.tsv --json` to get only a short summary receipt (`ok`, `output_file`, `pages`, `total_candidates`, `dedup_count`, `dedup_saved_regions`, `punct_skipped`).

## Agent Self-Translation Mode (3-Way Concurrent by Default, No GemLatch Required — Mutually Exclusive with GemLatch)

When GemLatch is unavailable or the user explicitly asks the Agent itself to translate directly:

```bash
# 1. Start concurrent 3-way session (launches detached local GPU daemon, extracts ONLY batch 1 and returns immediately while prefetching remaining pages in background)
manga-translator-ui-cli --json pipeline run "<dir>" --self-translate --batch-pages 5 --inpaint --preset chinese_png
# (Equivalent to: --via agent; strictly mutually exclusive with --via gemlatch and GemLatch-only flags; pass --no-concurrent for legacy sync mode or --daemon-idle-timeout <sec> to tune GPU auto-release, default 600s)

# 2. Translate source_tsv_file, then submit -> applies translations, enqueues non-blocking render to GPU daemon, and immediately returns next prefetched batch (final batch drains all renders & shuts down daemon)
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" translate agent-submit "<translated_batch.tsv>"

# Inspect live 3-way daemon status, resume, or abort (abort also stops GPU daemon)
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" translate agent-status
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" translate agent-next
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" translate agent-abort
```

Global CLI preferences live in `config/cli_config.json` (falling back to `config/cli_config.example.json`):
- `manga-translator-ui-cli --json config cli-show`
- `manga-translator-ui-cli --json config cli-set via agent` (or `gemlatch` / `api`)

## Direct API Mode (`--via api`, Reuses Desktop MTU `.env` & `config/config.json`)

When the user wants to translate via their desktop-configured API (OpenAI / OpenAI-compatible proxy / Gemini / Sakura with multi-key rotation & custom API params) while keeping the 3-way concurrent pipeline, Compact TSV, batch fallback, and decoupled glossary:

```bash
# 1. Inspect resolved desktop API settings (sanitized, never prints keys)
manga-translator-ui-cli --json translate check-api

# 2. Run full 3-way concurrent pipeline via desktop API config
manga-translator-ui-cli --json pipeline run "<dir>" --via api --inpaint --preset chinese_png
# Optional overrides: --api-provider openai|gemini|sakura --api-model <model> --api-base <url> --multimodal
```

## Resumable Step-by-Step Workflow (Recommended for Long Books 30+ Pages)

```bash
# 1. Create project & run GPU detection + OCR + mask refinement once
manga-translator-ui-cli --json project new "<dir>" -o "<dir>/manga_translator_work/cli_project.json"
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" extract run

# 2. Outsource translation via GemLatch (1 page/batch, saves each page immediately, retries moderation 3x then skips)
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" translate gemlatch \
  --batch-regions 1 --prompt-refresh-every 30 --max-retries 3 --prompt-file "<slim_prompt_path>"

# 3. Verify 0 untranslated regions remain (or inspect skipped pages)
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" text export

# 4. Fast mask-reuse inpainting + final rendering to <dir>/Chinese/
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" render inpaint
manga-translator-ui-cli --json --project "<dir>/manga_translator_work/cli_project.json" render run --preset chinese_png
```

## Manual / Direct Agent Translation Workflow

```bash
manga-translator-ui-cli --json --project ./ch01/manga_translator_work/cli_project.json extract run
manga-translator-ui-cli --json --project ./ch01/manga_translator_work/cli_project.json text export -o ./ch01/manga_translator_work/raw.tsv
# Translate raw.tsv into translated.tsv using Compact TSV:
#   #D
#   D0<TAB>translated duplicate line
#   #P0
#   0<TAB>first line[BR]second line
manga-translator-ui-cli --json --project ./ch01/manga_translator_work/cli_project.json text apply ./translated.tsv
manga-translator-ui-cli --json --project ./ch01/manga_translator_work/cli_project.json render run --preset chinese_png
```

## `--json` Output & GemLatch Exit Codes

Always pass `--json` for machine-readable single-line JSON output. On failure, the CLI emits `{"ok":false,"error":"...","message":"...","exit_code":...}` and exits with the matching code:

- `10` (`gateway_unreachable`): Local GemLatch gateway (`http://127.0.0.1:3006/health`) is not running or delegate is disabled. **Stop immediately — never silently fall back to burning main-agent quota.**
- `4` (`needs_human`): Login, CAPTCHA, or manual browser verification is required. Ask the user to complete verification and rerun.
- `12` (`cdp_unavailable`): Browser CDP port (default `9333`) is unreachable.
- `15` (`rate_limited`): Upstream web model rate limit triggered; wait before retrying.
- `13` (`gate_mismatch`): GemLatch gate check mismatch.

Check gateway readiness beforehand with:

```bash
manga-translator-ui-cli --json translate check-gemlatch --port 3006
```

## Command Groups Cheat Sheet

| Group | Key Commands | Purpose |
| --- | --- | --- |
| `project` | `new`, `open`, `save`, `info`, `status`, `profiles` | Manage project files (natural sort, auto-skips `Chinese/` & `manga_translator_work/`) |
| `config` | `show`, `set <dot.key> <val>`, `unset <dot.key>`, `cli-show`, `cli-set <k> <v>`, `cli-reset` | Edit project `config_overrides` or global `config/cli_config.json` defaults |
| `extract` | `run [INPUTS...]` | Run real detection, OCR, and mask extraction |
| `text` | `export [-o FILE] [--all] [--no-dedup] [--no-skip-punct]`, `apply <FILE\|-> [--keep-original-txt]` | Low-token Compact TSV export/apply with `#D` dedup, punctuation passthrough, and auto post-cleanup |
| `glossary` | `list`, `show <name>`, `delete <name>` | Manage standalone glossary YAML files under `dict/glossaries/` |
| `translate` | `check-gemlatch [--port]`, `gemlatch [...]`, `agent-submit <FILE\|-> [--skip-missing]`, `agent-next`, `agent-abort` | GemLatch outsourcing OR stateful Agent self-translation (mutually exclusive) |
| `region` | `list <page>`, `set <page> <id> [options]`, `delete <page> <id>` | Inspect, edit, or delete individual regions (undoable via `session undo`) |
| `style` | `list-presets`, `apply-preset <page> <name> (--regions ... \| --all)` | Apply `app.saved_style_presets` keeping hex/RGB color pairs in sync |
| `render` | `presets`, `inpaint [INPUTS...]`, `run [INPUTS...] [--preset] [--output-dir]` | Mask-reuse inpainting and final offscreen rendering |
| `pipeline` | `run [INPUTS...] --via gemlatch\|agent\|cmd\|builtin [--self-translate/--no-self-translate] [--concurrent/--no-concurrent] [--batch-pages 5] [--max-retries 3] [--glossary] [--extract-glossary/--no-extract-glossary] [--save-glossary/--no-save-glossary] [--save-glossary-name] [--prompt-refresh-every 30] [--semantic-linebreak/--no-semantic-linebreak] [--multimodal/--no-multimodal] [--delete-old-chat/--no-delete-old-chat] [--translate-cmd] [--inpaint] [--no-render]` | Single-command end-to-end automation (supports GemLatch outsourcing or mutually exclusive Agent self-translation) |
| `session` | `status`, `undo`, `redo`, `history` | Undo/redo project state and page JSON edits (including deleted regions) |
| `text` | `export [--format tsv\|json]`, `apply <patch>`, `qa [--target-lang CHS] [--pages] [--strict]` | Export panel-aware Compact TSV, apply patches, or audit empty translations & residual Japanese kana |
| `doctor` | `doctor [--no-api] [--no-gemlatch]` | Check Python/CUDA, packages, configs, models, API, and GemLatch health |
| `repl` | `repl` (or no arguments) | Interactive terminal shell |

## Environment Discovery

- `MANGA_TRANSLATOR_HOME`: Repository root override (auto-detected via `manga_translator/manga_translator.py`).
- `MANGA_TRANSLATOR_PYTHON`: Backend Python override (auto-detected via `packaging/python`, `.venv`, active interpreter, or Conda `manga-env`).
- `GEMLATCH_BIN`: `gemlatch` binary override (auto-configured in the global `manga-translator-ui-cli.cmd` shim on Windows and auto-detected via `PATH`).

## Safety Rules

- Never create `agent-harness/cli_anything/__init__.py` (PEP 420 namespace package).
- Do not pass `--keep-original-txt` before rendering unless debugging; stale `originals/*_original.*` can overwrite applied JSON translations inside `_preprocess_load_text_mode()`.
- Pass `--dry-run` when validating `config set`, `text apply`, or `style apply-preset` without touching disk.
