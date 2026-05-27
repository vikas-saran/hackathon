# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

H1'26 ADS hackathon submission ("Payer Policy Intelligence — PsO ADS Track"). Reads ~70 Prior Authorization policy PDFs and produces `result.csv` with 12 extracted parameters + a bucketed Access Score for each of 79 `(Filename, Brand)` rows in the `Submissions` tab of `PA_Business_Rules.xlsx`. See `PLAN.md` for the design rationale; the 2026-05-25 organizer meeting then re-anchored the spec on (a) Llama 3.1 8B / 3.3 70B as the **only** allowed final LLMs (Gemini's free quota dropped to 20/day), (b) a single `.py` file as the submission deliverable, and (c) discrete Access Score buckets {0, 25, 50, 75, 100}. `submission.py` is the canonical artifact reflecting those rules.

## Commands

All commands are run from the project root (`E:/ADS`). Code targets Python 3.10+. The single-file pipeline depends on `openai>=1.0`, `PyMuPDF`, and `openpyxl`.

- **Run deterministic self-tests (no API calls):** `python submission.py --selftest`
- **Inspect Submissions tab + verify PDFs on disk:** `python submission.py --inspect`
- **Smoke one (file, brand) end-to-end (needs API key):** `python submission.py --smoke <filename.pdf> <BRAND>`
- **Full run, default Groq + Llama 3.3 70B:**
  ```
  export GROQ_API_KEY=...
  python submission.py --pdf-dir ./Sample_PsO_ADS_Track \
                       --xlsx    ./PA_Business_Rules.xlsx \
                       --output  ./result.csv
  ```
- **Switch LLM host (Together AI, Ollama, etc.):** set `LLM_BASE_URL` and `LLM_MODEL` env vars (or pass `--base-url` / `--model`).

The legacy modular `src/` layout (Gemini-based, with `python -m src.tests`, etc.) is still on disk but **deprecated** — the meeting moved the deliverable off Gemini and onto a single file. Treat `submission.py` as the source of truth; only revisit `src/` for historical context.

## Architecture

`submission.py` is sectioned with banner comments. The pipeline is staged so the deterministic parts (scoring, post-processing, runtime paths) work with zero LLM calls.

- **Section 1 — Runtime.** Auto-detects Kaggle / Colab / local and resolves `default_pdf_dir()`, `default_xlsx_path()`, `default_cache_dir()`, `default_results_dir()`, and the API key (env var → Kaggle Secrets → Colab userdata). All paths are CLI-configurable; nothing is hardcoded into the logic. The API key is read from `GROQ_API_KEY` or `LLM_API_KEY` — never embedded in the file.

- **Section 2 — Brand catalog.** `CANONICAL_BRANDS` is the PsO brand vocabulary from the `PsO Brands - For Ground Truth` tab of `PA_Business_Rules.xlsx`. It's the alphabet used to *discover* brands in the PDF, **not** a hardcoded answer key — `discover_brands(pdf_text)` reads the PDF and counts alias hits dynamically. For unseen test PDFs the pipeline still emits any `(Filename, Brand)` row from the Submissions tab; if the brand wasn't found in the PDF, the row is filled with NA defaults via `absent_brand_row`.

- **Section 4 — `PARAMS` registry.** Each entry carries the verbatim business-rule definition, schema hint, and default. **Defaults follow the 2026-05-25 organizer rule:** `"NA"` for "parameter not mentioned" and `"No"` only when the policy explicitly states "no restriction". Quantity Limits in particular defaults to `"NA"` (changed from `"No"` per Siddharth's meeting clarification). `build_bundle_prompt` emits one prompt containing all 12 fields + an embedded `VALUE CONVENTIONS` block stating the NA/No/Yes rule for the model.

- **Section 5 — Access Score.** Pure rule-based, anchored at 50 (FDA parity). Raw 0–100 score is then snapped to `{0, 25, 50, 75, 100}` via `bucket_score`. The CSV carries the bucketed value; the raw score is preserved in `result.diagnostics.json` for the qualitative writeup. `is_no_policy` forces score → 0 for excluded/absent brands so the rubric doesn't overshoot to "no restrictions = great access" when the truth is "no payer access at all".

- **Section 6 — Post-processing.** `apply_all` ordering matters: `fix_initial_auth_duration` → `fix_reauth_required` (derives the field) → `fix_reauth_duration_consistency` (consumes it) → `fix_step_count_consistency` → `fix_age_with_fda_fallback`. `fix_step_count_consistency` now coerces unmentioned step-count fields to `"NA"` (matching the new NA-means-unmentioned convention).

- **Section 7 — Verifier.** `verify_bundle` cross-checks each LLM-returned evidence quote against the PDF text. Failures don't auto-reject the value — they're recorded in diagnostics for review.

- **Section 10 — LLM client.** `LlmClient` is an async OpenAI-compatible client. Default host is Groq (`https://api.groq.com/openai/v1`); default model is `llama-3.3-70b-versatile`. Override via `LLM_BASE_URL` / `LLM_MODEL`. JSON mode (`response_format={"type": "json_object"}`) is requested on every call. Sqlite cache keyed by `(file_id, brand, prompt_hash[:16])` — re-runs cost zero API calls. Errors are NEVER cached; only successful or default-fallback responses are. 429s trigger exponential backoff; daily-quota errors raise `QuotaExhausted` so the pipeline can checkpoint and exit cleanly.

- **Section 11 — Pipeline.** Per-PDF flow: PyMuPDF text extraction → brand discovery → for each required brand, build the bundle prompt → one LLM call → parse `{param: {value, evidence}}` → verify citations → post-process → score → append to CSV. Only the `(Filename, Brand)` combinations listed in the Submissions tab are emitted (per organizer guidance — no extra rows for brands the PDF mentions but the submission doesn't ask about).

- **Section 12 — Self-test.** `--selftest` runs ~50 deterministic checks (bucketing, postprocess, scoring rubric, brand aliases, FDA age table, verifier, prompt shape). Designed to give evaluators quick confidence in the deterministic layer without needing an API key.

## Authoritative constraints (from the 2026-05-25 organizer meeting)

These override anything older in `PLAN.md`:

1. Final LLM must be open-source Llama (3.1 8B or 3.3 70B). Any provider (Groq, Together AI, Ollama, etc.) is fine as long as the model itself is one of those.
2. Submission is a **single `.py` file**. No Jupyter notebooks.
3. API keys are read from env vars; input/output paths are CLI args. Nothing hardcoded.
4. Pipeline must be brand-agnostic — no hardcoded brand list in the *logic* (`CANONICAL_BRANDS` is just the discovery alphabet, not an answer key).
5. Only the `(Filename, Brand)` combinations in the Submissions tab get emitted.
6. Value conventions: `"NA"` = not mentioned, `"No"` = explicit no restriction, `"Yes"` = explicit restriction. Age values must be numerical when the policy defers to FDA label.
7. Access Score: discrete buckets `{0, 25, 50, 75, 100}` recommended; raw score retained in diagnostics for the qualitative review.
