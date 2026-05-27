# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

H1'26 ADS hackathon submission ("Payer Policy Intelligence — PsO ADS Track"). Reads ~70 Prior Authorization policy PDFs and produces `result.csv` with 12 extracted parameters + a bucketed Access Score for each of 79 `(Filename, Brand)` rows in the `Submissions` tab of `PA_Business_Rules.xlsx`. The 2026-05-25 organizer meeting anchored the spec on (a) Llama 3.1 8B / 3.3 70B as the **only** allowed final LLMs, (b) a single `.py` file as the submission deliverable, and (c) discrete Access Score buckets {0, 25, 50, 75, 100}. `main.py` is the canonical artifact.

## Layout

The project is intentionally minimal (single-file deliverable rule):

- `main.py` — submission deliverable (4,500+ lines, sectioned with banner comments)
- `PA_Business_Rules.xlsx` — submission spec + brand vocabulary (input)
- `Sample_PsO_ADS_Track/` — input PDFs
- `result.csv` + `result.diagnostics.json` — current pipeline output
- `result.master_70b_partial.csv` + `.diagnostics.json` — locked snapshot of best Llama 3.3 70B run so far (52/79 rows have real LLM extractions; 25 quota-stranded; 2 truly absent)
- `ground_truth_last3.csv` — hand-curated golden rows for spot-checking extraction quality
- `cache/submission.sqlite` — sqlite LLM-response cache (`(file_id, brand, prompt_hash[:16])` → JSON). Makes re-runs idempotent and cheap; holds 50+ already-extracted 70B rows.

## Commands

All commands are run from the project root (`E:/ADS`). Code targets Python 3.10+. The single-file pipeline depends on `openai>=1.0`, `PyMuPDF`, and `openpyxl`.

- **Run deterministic self-tests (no API calls):** `python main.py --selftest`
- **Inspect Submissions tab + verify PDFs on disk:** `python main.py --inspect`
- **Smoke one (file, brand) end-to-end (needs API key):** `python main.py --smoke <filename.pdf> <BRAND>`
- **Re-apply post-processing + scoring to an existing CSV (zero LLM calls):** `python main.py --rescore ./result.csv`
- **Full run, default Groq + Llama 3.3 70B:**
  ```
  export GROQ_API_KEY=...
  python main.py --pdf-dir ./Sample_PsO_ADS_Track \
                 --xlsx    ./PA_Business_Rules.xlsx \
                 --output  ./result.csv
  ```
- **Run on Llama 3.1 8B (compact prompt auto-engages):** add `--model llama-3.1-8b-instant`
- **Switch LLM host (Together AI, Ollama, etc.):** set `LLM_BASE_URL` and `LLM_MODEL` env vars (or pass `--base-url` / `--model`).
- **Multi-key rotation:** set `GROQ_API_KEY`, `GROQ_API_KEY_2`, `GROQ_API_KEY_3`, ... up to `_10`. Pipeline auto-rotates on 429 / daily-quota errors.

## Architecture

`main.py` is sectioned with banner comments. The pipeline is staged so the deterministic parts (scoring, post-processing, runtime paths, template classification) work with zero LLM calls.

- **Section 1 — Runtime.** Auto-detects Kaggle / Colab / local and resolves `default_pdf_dir()`, `default_xlsx_path()`, `default_cache_dir()`, `default_results_dir()`, and the API key list (`get_api_keys()` — env vars → Kaggle Secrets → Colab userdata). All paths are CLI-configurable; nothing is hardcoded into the logic.

- **Section 2 — Brand catalog.** `CANONICAL_BRANDS` is the PsO brand vocabulary from the `PsO Brands - For Ground Truth` tab of `PA_Business_Rules.xlsx`. It's the alphabet used to *discover* brands in the PDF, **not** a hardcoded answer key — `discover_brands(pdf_text)` reads the PDF and counts alias hits dynamically. For unseen test PDFs the pipeline still emits any `(Filename, Brand)` row from the Submissions tab; if the brand wasn't found in the PDF, the row is filled with NA defaults via `absent_brand_row`.

- **Section 4 — `PARAMS` registry.** Each entry carries the verbatim business-rule definition, schema hint, and default. Defaults follow the 2026-05-25 organizer rule: `"NA"` for "parameter not mentioned" and `"No"` only when the policy explicitly states "no restriction". `build_bundle_prompt` (full, ~5,800 tok) and `build_compact_bundle_prompt` (~1,500 tok) emit one prompt covering all 12 fields plus a `VALUE CONVENTIONS` block. Compact prompt auto-selects when `--model` contains `8b`.

- **Section 5 — Access Score.** Pure rule-based, anchored at 50 (FDA parity). Raw 0–100 score is then snapped to `{0, 25, 50, 75, 100}` via `bucket_score`. The CSV carries the bucketed value; the raw score is preserved in `result.diagnostics.json`. `is_no_policy` forces score → 0 for excluded/absent brands.

- **Section 6 — Post-processing.** `apply_all` ordering matters: `fix_deferred_brand_clause` (NEW — detects Cigna PSM-template deferral and overrides off-brand evidence) → `fix_initial_auth_duration` → `fix_reauth_required` → `fix_reauth_duration_consistency` → `fix_step_count_consistency` → `fix_age_with_fda_fallback`. The deferred-PA fix also seeds Age from the FDA table when the clause leaves it unstated.

- **Section 7 — Verifier.** `verify_bundle` cross-checks each LLM-returned evidence quote against the PDF text. Failures are recorded in diagnostics for review, not auto-rejected.

- **Section 8 / 8b — Retrieval.** Template-aware section finders: `_is_formulary_book` + `_find_brand_section_window`, `_is_multi_indication_clinical_policy` + `_find_pso_indication_section` + `_find_continued_therapy_section` + `_find_prescriber_specialties_section`, plus `_find_quantity_limits_section` and `_find_age_section`. `build_field_labeled_evidence` dispatches by template, prepending QL/Age section text to the per-field evidence blocks where it helps.

- **Section 10 — LLM client.** `LlmClient` is an async OpenAI-compatible client. Default host is Groq (`https://api.groq.com/openai/v1`); default model is `llama-3.3-70b-versatile`. JSON mode (`response_format={"type": "json_object"}`) is requested on every call. Sqlite cache keyed by `(file_id, brand, prompt_hash[:16])` — re-runs cost zero API calls. Errors are NEVER cached. 429s trigger exponential backoff + key rotation; daily-quota errors raise `QuotaExhausted` so the pipeline checkpoints and exits cleanly.

- **Section 11 — Pipeline.** Per-PDF flow: PyMuPDF text extraction → brand discovery → `_classify_template` → for each required brand, either short-circuit (deferred-pa template = deterministic, no LLM call) or build the bundle prompt → one LLM call → parse `{param: {value, evidence}}` → verify citations → `apply_all(values, brand, pdf_text)` → score → append to CSV. Only the `(Filename, Brand)` combinations listed in the Submissions tab are emitted.

- **Section 12 — Self-test.** `--selftest` runs ~130+ deterministic checks (template classifier matrix, bucketing, postprocess, scoring rubric, brand aliases, FDA age table, verifier, prompt shape, section finders against real PDFs). Designed to give evaluators quick confidence without needing an API key.

## Authoritative constraints (from the 2026-05-25 organizer meeting)

1. Final LLM must be open-source Llama (3.1 8B or 3.3 70B). Any provider (Groq, Together AI, Ollama, etc.) is fine as long as the model itself is one of those.
2. Submission is a **single `.py` file** (`main.py`). No Jupyter notebooks.
3. API keys are read from env vars; input/output paths are CLI args. Nothing hardcoded.
4. Pipeline must be brand-agnostic — no hardcoded brand list in the *logic* (`CANONICAL_BRANDS` is just the discovery alphabet, not an answer key).
5. Only the `(Filename, Brand)` combinations in the Submissions tab get emitted.
6. Value conventions: `"NA"` = not mentioned, `"No"` = explicit no restriction, `"Yes"` = explicit restriction. Age values must be numerical when the policy defers to FDA label.
7. Access Score: discrete buckets `{0, 25, 50, 75, 100}` recommended; raw score retained in diagnostics for the qualitative review.
