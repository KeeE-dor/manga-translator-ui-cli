# TEST.md — Test Plan for cli-anything-manga-translator

## Test Inventory Plan

| Suite | File | Planned Tests | Scope |
| --- | --- | --- | --- |
| Unit / Synthetic | `tests/test_core.py` | 44 | Pure synthetic tests (no GPU, no network, no external services, `tmp_path` isolation) |
| End-to-End | `tests/test_full_e2e.py` | 6 | Native multi-page roundtrip, real `MangaTranslator` backend (`extract -> apply -> inpaint -> render`), and installed CLI subprocess verification |
| **Total** | | **50** | |

## Unit Test Plan (`test_core.py`)

### `core/project.py` (7 tests)
- `test_project_create_save_open_roundtrip`: Create, persist, reopen, and verify schema version, metadata, and `project_info`.
- `test_project_natural_sort_order`: Confirm `2.png` sorts before `10.png` and case-insensitive natural ordering holds across files.
- `test_project_skips_chinese_and_work_subdirs`: Scanning a parent folder skips `Chinese/`, `chinese/`, `manga_translator_work/`, and `.git/`.
- `test_project_allows_chinese_as_direct_root`: Explicitly passing a `Chinese/` directory scans images inside it.
- `test_project_list_profiles_and_unknown_profile`: Validate profile listing and error on unknown profile names.
- `test_project_parse_pages_spec`: Empty spec, single indices, ranges, reversed ranges, deduplication, and out-of-range error.
- `test_project_refresh_statuses`: Verify lifecycle inference (`pending`, `extracted`, `partial`, `translated`, `rendered`).

### `core/session.py` (4 tests)
- `test_session_snapshot_undo_redo_project_state`: In-memory project snapshot, undo, redo, history, and redo-stack clearing on new edit.
- `test_session_undo_redo_restores_page_json_and_preserves_masks`: Verify region edits undo/redo on disk while keeping `mask_raw`, `paint_overlay`, and `paste_overlays` intact.
- `test_session_undo_restores_deleted_region`: Confirm deleting a region and calling `session.undo()` restores the deleted bubble completely (including coordinates/lines/text/translation) and `redo()` removes it again.
- `test_locked_save_json_atomic_and_concurrent`: Spawn multiple concurrent threads calling `_locked_save_json` on the same file and verify final JSON parses cleanly without corruption.

### `core/manifest.py` (9 tests)
- `test_is_punctuation_only_cases`: `…`, `！？`, `♡`, `01`, `——`, `♪`, `   ` return `True`; Japanese, Chinese, and English text return `False`.
- `test_export_manifest_strips_masks_and_overlays`: Verify exported dict/TSV contain zero `mask_raw` or overlay keys/payloads.
- `test_export_manifest_dedup_pool_and_punct_passthrough`: Cross-page duplicate strings hoist into `#D`; punctuation-only bubbles populate `punct_passthrough`.
- `test_export_manifest_untranslated_only_and_multiline_escape`: Already translated regions excluded by default, included with `untranslated_only=False`; multiline text escaped as literal `\n` and tabs replaced with spaces.
- `test_parse_patch_text_compact_tsv_with_style_column`: Parse `#D`, `#P<n>`, `\n` unescaping, and optional 3rd-column style preset.
- `test_parse_patch_text_json_formats`: Parse structured `dedup`/`pages`, `translations` list, and flat `D*` / `page:region` JSON patch forms.
- `test_apply_translations_expands_dedup_and_punct_preserves_masks`: Expand `#D` across pages, fill punctuation passthrough items, apply style preset, set `skip_font_scaling=False`, and preserve `mask_raw`, `paint_overlay`, and `paste_overlays`.
- `test_apply_translations_removes_original_txt_by_default`: Confirm `manga_translator_work/originals/<stem>_original.txt` is deleted by default.
- `test_apply_translations_keep_original_txt_true`: Confirm `keep_original_txt=True` preserves `_original.txt`.

### `core/styles.py` (4 tests)
- `test_load_style_presets_from_repo_config`: Load `app.saved_style_presets` from a synthetic `config/config.json` in `tmp_path`.
- `test_apply_style_to_region_syncs_hex_and_rgb_colors`: Verify hex-to-RGB and RGB-to-hex sync for `font_color`/`fg_colors` and `stroke_color`/`bg_colors`, plus direction/alignment normalization.
- `test_apply_preset_to_page_selected_and_all`: Apply preset to selected IDs and to all regions while preserving non-style fields.
- `test_apply_preset_missing_raises`: Raise `ValueError` when requesting an unknown preset.

### `core/gemlatch_translator.py` (8 tests)
- `test_slice_manifest_batches_keeps_whole_pages`: Respect `max_regions_per_batch` without unnecessarily splitting whole pages.
- `test_slice_manifest_batches_splits_oversized_page`: Cleanly split a single page exceeding the region limit.
- `test_extract_translation_block_with_and_without_fences`: Extract TSV delimited by `<<<TRANSLATIONS_START>>>...<<<TRANSLATIONS_END>>>` both bare and fenced.
- `test_find_missing_entries_detects_dedup_and_regions`: Detect omitted or blank `D*` and `(page, region)` entries.
- `test_translate_via_gemlatch_batches_and_missing_retry`: Mock health check and `subprocess.run` verifying batch 1 uses `--new-chat --mention`, batch 2 uses `--continue`, and missing lines trigger automatic `--continue` retry.
- `test_translate_via_gemlatch_gateway_unreachable_exit_10`: Unreachable health endpoint raises `GemlatchError(exit_code=10)`.
- `test_translate_via_gemlatch_needs_human_exit_4`: Non-zero exit code `4` propagates `GemlatchError(exit_code=4, error="needs_human")`.
- `test_load_prompt_instructions_yaml_json_txt`: Parse YAML, JSON, and plain text instruction files.

### `utils/manga_backend.py` & `core/export.py` (3 tests)
- `test_backend_runner_checks_translation_error_before_error`: Verify `_RUNNER_SCRIPT` compiles cleanly and prioritizes `ctx.translation_error` before `ctx.error`.
- `test_run_pipeline_cmd_mode_stdin_stdout`: Execute `--via cmd` with a synthetic Python script via `translate_cmd`, verifying TSV piped on stdin and translated TSV applied from stdout.
- `test_run_pipeline_cmd_mode_handoff_without_cmd`: Verify `--via cmd` without `translate_cmd` writes `cli_manifest.tsv` and returns handoff metadata.

### `manga_translator_cli.py` via `CliRunner` (9 tests)
- `test_cli_help_lists_all_command_groups`: Verify `--help` displays every command group.
- `test_cli_project_new_info_status_profiles_json`: Test `--json project new/info/status/profiles`.
- `test_cli_config_set_unset_autosave_and_dry_run`: Test dotted key `set`/`unset`, automatic persistence, and `--dry-run` leaving disk untouched.
- `test_cli_text_export_output_json_compact_receipt`: Verify `-o` + `--json` returns only the compact receipt (no `tsv`/`entries`), while omitting `-o` retains full fields.
- `test_cli_text_export_and_apply_stdin`: Pipe Compact TSV into `text apply -` and verify write-back.
- `test_cli_text_apply_missing_file_errors`: Verify non-existent patch file produces structured JSON error and exit code 1.
- `test_cli_region_set_delete_and_session_undo`: Share session state across `region set`, `region delete`, and `session undo`, confirming full bubble restoration.
- `test_cli_auto_project_creation_on_inputs`: Confirm `extract run`, `render inpaint`, `render run`, and `pipeline run` auto-create/load `manga_translator_work/cli_project.json` when `--project` is omitted.
- `test_cli_pipeline_run_passes_translate_cmd`: Confirm `--translate-cmd` forwards verbatim to `run_pipeline`.

## E2E Test Plan (`test_full_e2e.py`)

### 1. `TestNativeProjectRoundtrip` (2 tests)
- Multi-page synthetic workspace: `extract` artifact layout -> `text export` (Compact TSV dedup + punct passthrough) -> `text apply` (mask preservation + `_original.txt` cleanup) -> `region set`/`delete` -> `style apply-preset` -> `session undo`.
- Full `pipeline run --via cmd --translate-cmd` roundtrip with mocked backend stages verifying stdin/stdout translation application.

### 2. `TestRealBackendE2E` (1 test)
- Generates an 800×1000 crisp white-background manga PNG with a black speech bubble and clear large text using Pillow in `tmp_path` (dynamically discovering available fonts with zero hardcoded machine paths).
- Runs real `run_extract` via `MangaTranslator` subprocess (`ocr=48px`, `detector=default`) and asserts `manga_translator_work/json/<stem>_translations.json` is generated.
- Applies Chinese translations to real detected regions (or adds one valid region + PNG-encoded mask if synthetic font detection yielded zero bubbles) and confirms stale `originals/*_original.txt` is cleaned.
- Runs real `run_inpaint` and validates `manga_translator_work/inpainted/<stem>_inpainted.png`.
- Runs real `render` to both an explicit `--output-dir` (`custom_png`) and `<source_dir>/Chinese/` (`chinese_png`), asserting file existence, size > 1000 bytes, PNG magic header (`\x89PNG\r\n\x1a\n`), and exact 800×1000 resolution. Prints produced artifact paths.

### 3. `TestCLISubprocess` (3 tests)
- Resolves executable using `_resolve_cli("cli-anything-manga-translator")` (honors `CLI_ANYTHING_FORCE_INSTALLED=1`, logs resolved command path, never passes `cwd` to `subprocess.run`).
- Verifies `--help`, `--json project new`, `--json text export` (compact receipt with `-o` and full payload without `-o`), `--json text apply -`, and `--dry-run`.
- Runs real backend `render run` via subprocess on a synthetic `tmp_path` workspace with a real base64 PNG mask and validates PNG magic bytes and dimensions.

## Realistic Workflow Scenarios

1. **Scenario 1 — Manual Typesetting Route (`自己嵌字`)**: User runs `extract run` (or `pipeline run ./ch01 --via gemlatch --inpaint --no-render`), applies translated TSV (preserving `mask_raw` and overlays and clearing `_original.txt`), runs mask-reuse `render inpaint`, and opens the chapter in the desktop Qt editor.
2. **Scenario 2 — Automatic Render Route (`自动出图至 Chinese/`)**: User runs `extract run -> text export -o raw.tsv -> text apply translated.tsv -> render run --preset chinese_png` producing PNG files in `<chapter>/Chinese/` with matching dimensions.
3. **Scenario 3 — GemLatch Batch Outsourcing + Missing-Line Retry**: Large chapter splits across multiple batches (`--new-chat --mention` on batch 1, `--continue` on batch 2), missing `D*` or region entries trigger targeted `--continue` retry batches, and exit codes (`10`, `4`, `12`, `15`) propagate cleanly without fallback.


---

## Part 2: Test Results

Executed with `CLI_ANYTHING_FORCE_INSTALLED=1` and `QT_QPA_PLATFORM=offscreen` against the installed command `D:\Anaconda\Scripts\cli-anything-manga-translator.CMD` and real local `MangaTranslator` backend (`D:\Anaconda\envs\manga-env\python.exe`):

```text
============================= test session starts =============================
platform win32 -- Python 3.12.12, pytest-9.1.1, pluggy-1.6.0 -- D:\Anaconda\envs\manga-env\python.exe
rootdir: D:\manga-translator-gpu-v3.0\manga-translator-ui
configfile: pyproject.toml
plugins: anyio-4.12.1
collecting ... collected 60 items

agent-harness/cli_anything/manga_translator/tests/test_core.py::test_project_create_save_open_roundtrip PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_project_natural_sort_order PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_project_skips_chinese_and_work_subdirs PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_project_allows_chinese_as_direct_root PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_project_list_profiles_and_unknown_profile PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_project_parse_pages_spec PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_project_refresh_statuses PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_session_snapshot_undo_redo_project_state PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_session_undo_redo_restores_page_json_and_preserves_masks PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_session_undo_restores_deleted_region PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_locked_save_json_atomic_and_concurrent PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[\u2026-True] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[\uff01\uff1f-True] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[\u2661-True] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[01-True] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[\u2014\u2014-True] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[\u266a\u2605-True] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[   -True] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[\u304a\u306f\u3088\u3046-False] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[\u4f60\u597d-False] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[Hello!-False] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_is_punctuation_only_cases[01a-False] PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_export_manifest_strips_masks_and_overlays PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_export_manifest_dedup_pool_and_punct_passthrough PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_export_manifest_untranslated_only_and_multiline_escape PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_parse_patch_text_compact_tsv_with_style_column PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_parse_patch_text_json_formats PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_apply_translations_expands_dedup_and_punct_preserves_masks PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_apply_translations_removes_original_txt_by_default PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_apply_translations_keep_original_txt_true PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_load_style_presets_from_repo_config PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_apply_style_to_region_syncs_hex_and_rgb_colors PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_apply_preset_to_page_selected_and_all PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_apply_preset_missing_raises PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_slice_manifest_batches_keeps_whole_pages PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_slice_manifest_batches_splits_oversized_page PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_extract_translation_block_with_and_without_fences PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_find_missing_entries_detects_dedup_and_regions PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_translate_via_gemlatch_batches_and_missing_retry PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_translate_via_gemlatch_gateway_unreachable_exit_10 PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_translate_via_gemlatch_needs_human_exit_4 PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_load_prompt_instructions_yaml_json_txt PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_backend_runner_checks_translation_error_before_error PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_run_pipeline_cmd_mode_stdin_stdout PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_run_pipeline_cmd_mode_handoff_without_cmd PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_help_lists_all_command_groups PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_project_new_info_status_profiles_json PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_config_set_unset_autosave_and_dry_run PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_text_export_output_json_compact_receipt PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_text_export_and_apply_stdin PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_text_apply_missing_file_errors PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_region_set_delete_and_session_undo PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_auto_project_creation_on_inputs PASSED
agent-harness/cli_anything/manga_translator/tests/test_core.py::test_cli_pipeline_run_passes_translate_cmd PASSED
agent-harness/cli_anything/manga_translator/tests/test_full_e2e.py::TestNativeProjectRoundtrip::test_multipage_roundtrip_and_undo PASSED
agent-harness/cli_anything/manga_translator/tests/test_full_e2e.py::TestNativeProjectRoundtrip::test_pipeline_cmd_roundtrip_mocked_backend PASSED
agent-harness/cli_anything/manga_translator/tests/test_full_e2e.py::TestRealBackendE2E::test_real_backend_full_lifecycle PASSED
agent-harness/cli_anything/manga_translator/tests/test_full_e2e.py::TestCLISubprocess::test_cli_help_and_project_text_roundtrip PASSED
agent-harness/cli_anything/manga_translator/tests/test_full_e2e.py::TestCLISubprocess::test_cli_dry_run_does_not_persist PASSED
agent-harness/cli_anything/manga_translator/tests/test_full_e2e.py::TestCLISubprocess::test_cli_subprocess_real_render PASSED

======================= 60 passed in 214.61s (0:03:34) ========================
```

### Summary Statistics
- **Total Tests**: 60 (54 unit + 2 native roundtrip + 1 full real-backend lifecycle + 3 installed CLI subprocess tests)
- **Pass Rate**: 100% (60/60 passed, 0 failed, 0 skipped)
- **Execution Time**: 214.61s (includes real GPU detection/OCR, mask-reuse inpainting, custom-dir rendering, and `<source_dir>/Chinese/` rendering)

### Coverage Notes
- Live Gemini Web browser delegation via `gemlatch.exe delegate` is covered by mocked batching/retry/exit-code unit tests plus live `/health` endpoint verification (`translate check-gemlatch`), avoiding external browser/rate-limit flakiness in automated test runs.
