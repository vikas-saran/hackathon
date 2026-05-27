# Plan: Payer Policy PA Extraction + Access Score

**Hackathon:** H1'26 — Payer Policy Intelligence (PsO ADS Track)
**Date:** 2026-05-23 (initial), revised 2026-05-25 after organizer meeting.

> **2026-05-25 organizer-meeting overrides (Siddharth & Kunal).** These supersede the constraints below:
> - Final pipeline must run on an open-source Llama model (3.1 8B or 3.3 70B). Gemini's free quota dropped to 20/day and is no longer usable. Default provider is Groq (`llama-3.3-70b-versatile`); any OpenAI-compatible host works.
> - Deliverable is a **single `.py` file** (`submission.py`). Notebooks are not accepted.
> - API keys are read from env vars (`GROQ_API_KEY` / `LLM_API_KEY`). Paths are CLI args. Nothing hardcoded.
> - No hardcoded brand list in pipeline logic. Only `(Filename, Brand)` rows present in the Submissions tab are emitted.
> - Value conventions: `"NA"` = not mentioned; `"No"` = explicit "no restriction"; `"Yes"` = explicit restriction. Age must be numerical when the policy defers to the FDA label.
> - Access Score is reported in discrete buckets `{0, 25, 50, 75, 100}` (raw 0–100 retained in diagnostics).
>
> The sections below describe the original plan; treat `submission.py` and `CLAUDE.md` as the current source of truth.

**Original constraints (2026-05-23, now superseded):** Gemini 2.5 free API (1,500 calls/day), Kaggle or Colab free tier, no paid APIs, no local GPU, fully reproducible.

---

## 1. Problem (one paragraph)

Read 70 Prior Authorization policy PDFs. For each (Filename, Brand) row in the submission template (79 rows total, covering ~15 brands but heavily weighted to STELARA + TREMFYA), extract 12 structured parameters and compute one Access Score (0–100). Output `result.csv` matching the submission tab format. Evaluation = parameter accuracy + Access Score accuracy vs hidden ground truth.

## 2. What's actually here

- `Data_PsO_ADS_Track/Sample_PsO_ADS_Track/` — 70 PDFs (sizes 109KB–3.8MB).
- `PA_Business_Rules.xlsx`:
  - `Business Rules` tab — 12 param definitions, sometimes subtle (union logic, OR/AND, "least restrictive path", phototherapy carve-out).
  - `Submissions` tab — 79 target rows (Filename, Brand) + 12 params + Access Score column.
  - `Additional Extracted Data` tab — 440 rows with 35 params per row. **Labeled sample / sanity check resource.** Not the eval set, but invaluable for prompt calibration.
  - `Reference` tab — one fully worked example.
  - `PsO Brands- For Ground Truth` tab — 30 brand canonical list.
- **No code yet.** Nothing to refactor — greenfield.

## 3. Premise Challenge

| Question | Answer |
|----------|--------|
| Is "extract 12 params + score" the right framing? | Yes — submission format is fixed. |
| Could a different framing yield a simpler solution? | No — the eval target is the CSV. Anything else is decoration. |
| Could we skip the LLM? | Rule-based regex would fail on the policy language variety. LLM is necessary. |
| Do we need 12 separate calls per row? | Open question — see Approach A vs B below. |
| What if we did nothing? | We don't submit. Real cost = the prize and the learning. |

## 4. Existing code leverage

There is no prior code. **But `Additional Extracted Data` tab is a goldmine** — 440 rows of (file, brand) with 35 params each. Many params overlap with the 12 we need. Use this as:
- A free dev set for prompt calibration (no Gemini calls burned).
- A regression baseline before each prompt change.
- A source of canonical value distributions ("Unspecified", "NA", numeric thresholds, etc.).

## 5. Dream state delta

```
CURRENT                            THIS PLAN                       12-MONTH IDEAL
no pipeline       --->    one-shot extraction + scoring   --->     general payer-policy intelligence
manual reads              prompt-per-param, JSON out                platform: multi-indication, multi-brand,
                          deterministic Access Score                 versioned scoring rubric, RAG over 1000s of policies,
                                                                     UI for analysts, drift monitoring per payer
```

## 6. Implementation alternatives

### APPROACH A — One Big Prompt
Per (file, brand): one Gemini call with full PDF text + all 12 param definitions + brand context. Returns one JSON blob.
- **Calls:** ~79 (well under 1,500/day budget).
- **Effort (CC+gstack):** S, ~30 min to first run.
- **Risk:** Med. Long context = the model can drop attention on subtle params. Single JSON parse failure loses the whole row. Hardest to iterate on individual params.
- **Reuses:** Gemini 2.5 long context natively handles most PDFs.
- **Lake score:** 6/10 — skips per-param calibration.

### APPROACH B — Parameter-Specific Prompts (RECOMMENDED)
Per (file, brand): 12 focused calls, each prompt scoped to one parameter's definition + worked example + brand context. Plus 1 call for Access Score reasoning (optional).
- **Calls:** 79 × 12 = 948 per full run (within 1,500/day budget — leaves headroom for retries).
- **Effort (CC+gstack):** M, ~60 min to first run, then per-param iteration is cheap.
- **Risk:** Low for accuracy, Med for orchestration (rate limiting, retries, partial-row recovery).
- **Reuses:** Each parameter can borrow the worked example from the `Reference` tab and few-shot examples mined from `Additional Extracted Data`.
- **Lake score:** 9/10 — every parameter gets focused treatment, including the AND/OR step-counting subtlety.

### APPROACH C — Two-stage RAG
First pass: chunk each PDF, embed, store. Second pass: per (file, brand, param), retrieve top-k chunks and answer.
- **Calls:** Embedding budget + ~948 generation calls.
- **Effort (CC+gstack):** L, ~3 hours. Embedding API quotas under free tier are unclear.
- **Risk:** High — over-engineered for 70 PDFs that mostly fit in 2.5 Pro's long context window directly.
- **Lake score:** 5/10 — solves a scale problem we don't have.

**RECOMMENDATION:** Approach B. Best accuracy ceiling at hackathon time scale, well within rate limits, easiest to debug per-parameter regressions. Approach A as fallback if B's call budget gets tight on the hidden eval set.

## 7. Mode (to be confirmed)

Default for a greenfield feature with a fixed evaluation harness: **SELECTIVE EXPANSION**. Hold the core scope (12 params + Access Score + CSV), but stay open to specific accuracy-lifting moves (few-shot calibration from `Additional Extracted Data`, deterministic rule overlays on top of LLM output, OCR fallback for image-heavy PDFs).

## 8. Pipeline (revised per eng review)

```
PDFs (70)
   │
   ▼
[1] PDF → text  (PyMuPDF)
   │    └─ shadow: image-only PDFs → Gemini PDF upload fallback
   ▼
[2] Per-PDF Gemini context cache
   │    One cached context per (PDF text), reused for all 12 param calls per brand.
   │    Cuts duplicated input tokens by ~12x.
   ▼
[3] For each (file, brand) row in Submissions:
   │     For each of 12 params (async, bounded concurrency):
   │        - build short query: "BRAND_OF_INTEREST=<brand>. Extract <param def>. Return JSON."
   │        - call Gemini 2.5 Flash against the cached PDF context
   │        - parse JSON, validate against per-param schema
   │        - on failure: 1 retry with stricter "return ONLY JSON" reminder
   │        - on second failure: write per-param default (see §17 defaults table)
   │        - on 429: exponential backoff, retry
   ▼
[4] Deterministic post-processing
   │    - Reauthorization Required = "Yes" if duration OR requirements != NA  (business rule)
   │    - Initial Auth Duration must be {duration | "Unspecified"} if PA indication is Yes
   │    - Cross-param consistency checks
   ▼
[5] Access Score (0–100) — pure rule-based rubric (no LLM call)
   │    Anchor: 50 = parity with FDA label
   │    Adjustments per §9. Deterministic and reproducible.
   ▼
[6] result.csv (79 rows × 14 cols: Filename + Brand + 12 params + Access Score)
```

**Call budget revised:** 79 rows × 12 params = **948 calls/full run** (LLM Access Score dropped). With context caching, input tokens per call drop ~12x.

## 9. Access Score rubric (draft, to be validated against `Additional Extracted Data`)

```
Start: 50  (parity with FDA label)

ADJUSTMENTS:
  Age == "FDA labelled age"           : +0
  Age == ">=18" or stricter           : -5
  Step Through Brands > 0             : -10 per step (cap -20)
  Step Through Generic > 0            : -5  per step (cap -15)
  Step through-Phototherapy == "Yes"  : -10
  TB Test Required == "Yes"           : -5
  Initial Auth Duration < 12 months   : -5
  Reauth Duration < 12 months         : -5
  Specialist Types restricted to 1    : -5
  Quantity Limits explicit            : -5

BONUSES:
  No steps required AND age FDA-labelled : +20
  Initial Auth Duration == "Unspecified" : +5 (no time pressure)

CLAMP: [0, 100]
```

Calibrate weights by fitting against `Additional Extracted Data` brand-level distributions and the worked Reference example. Must be deterministic and reproducible — no LLM for the score itself.

## 10. Risk register

| Risk | Likelihood | Impact | Mitigation |
|------|------------|--------|------------|
| Gemini rate limit (1,500/day) | Med | High | Cache all calls to disk (sqlite, keyed by file+brand+param hash). One bad day ≠ start over. |
| JSON parse failure | High | Med | Strict schema validation + one retry with "return strictly JSON" reminder. |
| Multi-brand PDF brand-leakage | Med | High | Split PDF context by brand sections before prompting. |
| Image-only PDFs | Low | High | Detect zero text extracted → OCR fallback. |
| Step-counting AND/OR logic | High | High | Treat as its own mini-prompt with worked Reference example as one-shot. |
| Access Score overfit to dev set | Med | Med | Use `Additional Extracted Data` as held-out cal set, not training. |
| Colab session timeout | Med | Med | Checkpoint every N rows to disk (json or sqlite). |

## 11. Deliverables (per problem statement)

1. `result.csv` — 79 rows, 13 cols, exact submission tab schema.
2. Notebook(s) — clean, commented, reproducible end-to-end on Colab free tier.
3. (Optional) Dashboard — defer unless time permits.
4. ZIP archive — package all the above.

## 12. NOT in scope (this hackathon)

- Multi-indication beyond PsO.
- Fine-tuning or distillation.
- A web UI / dashboard (optional, last priority).
- Production observability (logs, metrics, alerts) — overkill for a notebook submission.
- The full 35-param extraction from `Additional Extracted Data`. We only output 12 + Score.

## 13. Locked decisions (2026-05-23)

1. ✅ **Approach: B** — parameter-specific prompts. 12 calls per (file, brand).
2. ✅ **Host: both Kaggle and Colab** — write the notebook to run on either; gate filesystem paths behind a `runtime.py` helper.
3. ✅ **Access Score: LLM-assisted + rule-based backstop** — Gemini scores from extracted params (1 call/row = +79 calls), then clamp via the rubric in §9. If Gemini's score is more than 20 points off the rubric, use the rubric value. Log both for audit.
4. ✅ **Cache: sqlite** — keyed by `(file, brand, param, prompt_hash)`. Re-runs are free until a prompt changes.

**Call budget per full run:** 79 × 12 (params) + 79 (score) = **1,027 calls** — fits in the 1,500/day Gemini Flash 2.5 free tier with ~30% headroom for retries.

## 14. Locked decisions (continued)

5. ✅ **PDF ingestion: hybrid** — PyMuPDF text by default; fall back to Gemini PDF upload only when text extraction returns ~empty (image-only PDFs). Keeps token cost low on the common path.
6. ✅ **Model: Gemini 2.5 Flash** — matches the 1,500/day free-tier quota cited in the problem statement.

## 15. Build order (revised — eng review)

1. `runtime.py` — Kaggle/Colab path detection, API key from secrets, sqlite cache init (WAL mode).
2. `access_score.py` — pure rule-based rubric + unit tests. Build this early; it's deterministic and unblocks downstream calibration.
3. `pdf_ingest.py` — PyMuPDF text extraction; Gemini PDF upload only as fallback when text is empty.
4. `gemini_client.py` — async client: Semaphore(10), exponential backoff on 429, sqlite cache keyed by `(file, brand, param, prompt_hash)`, context-cache wrapper for per-PDF context reuse.
5. `prompts.py` — `PARAMS` registry. Each entry: definition text, few-shot examples mined from `Additional Extracted Data`, JSON schema, validator function, default value.
6. `postprocess.py` — business-rule consistency fixes (Reauthorization Required derivation, Initial Auth Duration constraint).
7. `tests.py` — rubric unit tests, post-processing tests, end-to-end smoke test.
8. `notebooks/main.ipynb` — sections: setup → 1-PDF smoke → calibrate against `Additional Extracted Data` → full run → write `result.csv` → ZIP packaging.

## 16. Project layout (revised — eng review)

```
ADS/
├── PLAN.md                          (this file)
├── PA_Business_Rules.xlsx           (given)
├── Data_PsO_ADS_Track/               (given)
├── src/
│   ├── runtime.py                   (env detection, paths, secrets, sqlite init)
│   ├── pdf_ingest.py                (PyMuPDF + Gemini-upload fallback)
│   ├── gemini_client.py             (async + Semaphore + retry + sqlite cache + context-cache wrapper)
│   ├── prompts.py                   (PARAMS registry: 12 entries, each with def + few-shot + schema + validator + default)
│   ├── postprocess.py               (business-rule consistency fixes)
│   ├── access_score.py              (pure rule-based rubric — no LLM)
│   └── tests.py                     (rubric unit tests + smoke run)
├── notebooks/
│   └── main.ipynb                   (calibration + full run + ZIP packaging, sections)
├── cache/
│   └── gemini.sqlite                (committed for free re-runs)
└── result.csv                       (the deliverable)
```

File count down from 22 → 9. Cleaner.

## 17. Per-param defaults (used when Gemini double-fails)

| Param | Default | Rationale |
|---|---|---|
| Age | `"NA"` | Most common when policy omits |
| Step Therapy Requirements Documented in Policy | `"NA"` | Empty string also acceptable |
| Number of Steps through Brands | `"NA"` | Means none required |
| Number of Steps through Generic | `"NA"` | Means none required |
| Step through-Phototherapy | `"No"` | Default per business rule |
| TB Test required | `"No"` | Default if not stated |
| Initial Authorization Duration (in-months) | `"Unspecified"` | Aligns with business rule |
| Reauthorization Duration (in-months) | `"NA"` | Means none documented |
| Reauthorization Required | `"No"` | Derived; recomputed in post-processing |
| Reauthorization Requirements Documented in Policy | `"NA"` | Empty string also acceptable |
| Specialist Types | `"NA"` | Means no restriction |
| Quantity Limits | `"No"` | Means none stated |

Post-processing fixes Reauthorization Required regardless, so even a wrong default gets corrected.

## 18. Rate-limit + retry policy

- Bounded concurrency: `asyncio.Semaphore(10)` (tunable, capped by observed RPM).
- 429 retry: exponential backoff (1s, 2s, 4s, 8s, give up after 4 tries).
- JSON parse failure: 1 retry with `"Return ONLY valid JSON. No prose."` appended.
- All retries logged to sqlite alongside the response.
- Errors NEVER cached. Only successful (or default-fallback) responses are cached.

## 19. Eng review changes (2026-05-23)

| Change | Why |
|---|---|
| ✅ Single `src/prompts.py` registry (was 12 files) | 12 files share identical structure. Ceremony, not clarity. |
| ✅ Gemini context caching | Eliminates 12x input-token duplication per row. Likely binding constraint on free tier. |
| ✅ Multi-brand splitter removed | Heuristic was fragile. Model handles "BRAND_OF_INTEREST=X" cleanly with full context. |
| ✅ Access Score LLM call dropped | Rubric is canonical. LLM adds noise + reproducibility risk. Saves 79 calls/run. |
| ✅ Async + Semaphore + backoff | Sequential = 30-60 min/run. Bounded async = 5-10 min. |
| ✅ Per-param defaults table | Defines fallback on double JSON failure. No more silent row corruption. |
| ✅ Inline test cells (src/tests.py + notebook section) | Notebook hackathon = no pytest infra. Rubric is deterministic and MUST have unit tests. |

## 19.5 Calibration findings (2026-05-23, from `Additional Extracted Data`)

Discovered while building `src/calibrate.py`:

1. **No file overlap.** The 439 labeled rows cover 247 *different* PDFs, zero of which are in our 70-file sample. A direct accuracy eval against our sample is not possible. The labeled data is useful for value-distribution sanity and few-shot vocabulary, not per-PDF ground truth.
2. **Schema is mixed-vocab.** Counts and binary-ish fields use `"No"` for the canonical zero. Verbatim-text fields use `"NA"` for missing. Updated `src/prompts.py` schema hints and defaults accordingly:
   - Age: `"No"` (not `"NA"`), `"FDA approved age"` (not `"FDA labelled age"`), or `">=N"` strings.
   - Steps brands/generic: `"No"` (not `"NA"`), or `"1"`..`"5"`.
   - Quantity Limits: `"No"` (not `"NA"`), or verbatim text.
   - Specialist Types: `"NA"` is fine here (matches labels).
3. **Business rule validated by labels.** Reauthorization Required ↔ (Duration OR Requirements non-NA) is 100% consistent in 439/439 labeled rows. Our `fix_reauth_required` post-processor is on solid ground.
4. **Value distributions** (top values across 439 labeled rows):
   - Initial Auth Duration: `"12"` (184), `"Unspecified"` (177), `"6"` (68), `"3"` (7), `"1"` (2), `"24"` (1)
   - Reauth Duration: `"NA"` (217), `"12"` (142), `"Unspecified"` (74), `"6"` (3)
   - Specialist Types: `"NA"` (261), `"Dermatologist"` (129), `"Dermatologist; Rheumatologist"` (25)
   - Phototherapy: `"No"` (433), `"Yes"` (6) — overwhelmingly No
   - TB Test required: `"Yes"` (266), `"No"` (173)

## 20. Test plan

**Rubric unit tests (deterministic, required):**
- Each adjustment branch fires correctly given a synthetic param dict.
- Clamp to [0, 100].
- Golden test: the `Reference` tab worked example scores within ±5 of the implied score (derive from its values).

**Per-param accuracy eval (vs `Additional Extracted Data`):**
- For each of the 12 params, find overlapping column names in the 440-row labeled set.
- Run extraction on the labeled (file, brand) rows.
- Compute exact-match accuracy per param.
- Target: ≥85% per param. Iterate prompt + few-shot examples on misses.

**End-to-end smoke (required before full run):**
- Pick one single-brand PDF (e.g., `148593-4960549.pdf` STELARA).
- Run the full pipeline.
- Validate: 1 row written, 14 columns, all values pass schema, Access Score in [0, 100].

**Regression test on consistency rules:**
- Synthetic input: `(reauth_duration="12", reauth_requirements="NA", reauth_required="No")` → post-processing must flip `reauth_required` to `"Yes"`.
- Other business-rule edges tested explicitly.
