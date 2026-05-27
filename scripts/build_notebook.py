"""Generate notebooks/main.ipynb from cell definitions in this script.

Keeping the notebook content in Python means we get diff-friendly source control
and consistent formatting. Run: python scripts/build_notebook.py
"""

from __future__ import annotations

import json
from pathlib import Path


def md(text: str) -> dict:
    return {
        "cell_type": "markdown",
        "metadata": {},
        "source": text.splitlines(keepends=True),
    }


def code(text: str) -> dict:
    return {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": text.splitlines(keepends=True),
    }


CELLS = [
    md(
        """# PA Policy Intelligence — Extraction + Access Score

**H1'26 ADS Hackathon submission.**

This notebook reads ~70 Prior Authorization policy PDFs and produces `result.csv`
with 12 extracted parameters + an Access Score per (Filename, Brand) row.

Pipeline:
1. PyMuPDF text extraction (with Gemini PDF-upload fallback for image-only PDFs)
2. Per-parameter Gemini 2.5 Flash calls (async, bounded concurrency)
3. sqlite cache keyed by `(file, brand, param, prompt_hash)` so re-runs cost zero API calls
4. Deterministic post-processing for cross-parameter business rules
5. Pure rule-based Access Score (0–100)

All source code lives in `src/`. This notebook is the orchestrator.
"""
    ),
    md(
        """## 1. Install dependencies

If running on Kaggle or Colab, this installs everything required.
"""
    ),
    code(
        """%pip install --quiet google-genai==1.59.0 PyMuPDF==1.26.7 openpyxl==3.1.5"""
    ),
    md(
        """## 2. Make `src/` importable

On Kaggle, the source files should be uploaded as a dataset and added to the kernel.
On Colab, clone or upload them into `/content/`. On local, run from the project root.
"""
    ),
    code(
        """import sys
from pathlib import Path

# Recursively find src/runtime.py, regardless of Kaggle's dataset-slug nesting
src_parent = None
kaggle_root = Path("/kaggle/input")
if kaggle_root.exists():
    for hit in kaggle_root.rglob("src/runtime.py"):
        src_parent = hit.parent.parent
        break

# Local / Colab fallbacks
if src_parent is None:
    for c in (Path.cwd(), Path.cwd() / "ADS", Path("/content/ADS"), Path("/content")):
        if (c / "src" / "runtime.py").exists():
            src_parent = c
            break

if src_parent is None:
    raise RuntimeError("Could not locate src/runtime.py - check that pso-ads-src is attached as input.")

if str(src_parent) not in sys.path:
    sys.path.insert(0, str(src_parent))
print(f"src/ found at: {src_parent}")
"""
    ),
    md(
        """## 3. Runtime sanity check

Confirm we found the PDFs and the business rules workbook.
"""
    ),
    code(
        """from src.runtime import runtime_info
import json
print(json.dumps(runtime_info(), indent=2))
"""
    ),
    md(
        """## 4. Set the Gemini API key

The key is read from Kaggle Secrets / Colab userdata / env var. If running locally,
set `GEMINI_API_KEY` in your environment first.
"""
    ),
    code(
        """import os
from src.runtime import get_api_key

# This raises if no key is configured anywhere reachable.
key = get_api_key()
print(f"API key configured ({'env' if os.environ.get('GEMINI_API_KEY') else 'secret'}), length={len(key)}")
"""
    ),
    md(
        """## 5. Unit tests for the deterministic modules

The rubric and post-processor are testable without any LLM. Run these first —
if anything is broken here, the full pipeline can't work.
"""
    ),
    code(
        """from src.tests import run_all
failures = run_all()
assert failures == 0, f"{failures} tests failed"
"""
    ),
    md(
        """## 6. Calibration: value distributions from `Additional Extracted Data`

Sanity check what canonical outputs look like for each parameter. The labeled
rows cover different PDFs than ours, so we can't run a direct accuracy eval —
but we can verify our schema hints match the actual label vocabulary.
"""
    ),
    code(
        """from src.calibrate import print_all_distributions, consistency_check_reauth_required
print_all_distributions(top_n=6)
print("\\nReauth Required business rule (labels):")
print(consistency_check_reauth_required())
"""
    ),
    md(
        """## 7. Smoke test on one PDF

Before running the full 79-row pipeline, verify end-to-end on a single (file, brand)
row. This validates the Gemini call, JSON parsing, postprocess, and scoring.
"""
    ),
    code(
        """import asyncio
from src.pipeline import load_submission_rows, run_pipeline

rows = load_submission_rows()
print(f"Loaded {len(rows)} submission rows")

# Pick one single-brand PDF for the smoke test.
smoke_row = next(r for r in rows if r.brand in ("STELARA", "TREMFYA"))
print(f"Smoke: {smoke_row.filename} / {smoke_row.brand}")

await run_pipeline([smoke_row], output_path=Path("smoke_result.csv"))
"""
    ),
    code(
        """import pandas as pd
smoke_df = pd.read_csv("smoke_result.csv")
smoke_df.T  # transpose for readability
"""
    ),
    md(
        """## 8. Full run — 79 rows

This is the real submission. Expected cost: 948 Gemini calls on the first run,
~0 on re-runs (sqlite cache). Expected wall time: ~5-10 minutes with concurrency 10.

The cache is persistent across kernel restarts as long as `cache/gemini.sqlite` is
preserved. To force a fresh extraction for a specific row, delete its cache rows.
"""
    ),
    code(
        """from src.pipeline import run_pipeline, load_submission_rows
from src.runtime import results_dir

rows = load_submission_rows()
await run_pipeline(rows, output_path=results_dir() / "result.csv")
"""
    ),
    md(
        """## 9. Validate result.csv

Schema checks before submitting.
"""
    ),
    code(
        """import pandas as pd
from src.prompts import SUBMISSION_COLUMNS
from src.runtime import results_dir

result_path = results_dir() / "result.csv"
df = pd.read_csv(result_path)

print(f"Rows: {len(df)}  (expected 79)")
print(f"Columns: {list(df.columns)}")
assert list(df.columns) == SUBMISSION_COLUMNS, "Column schema mismatch"
assert len(df) == 79, f"Expected 79 rows, got {len(df)}"

# Value sanity: no NaN in any column
nulls = df.isnull().sum()
print("\\nNull counts per column:")
print(nulls)

# Access Score must be in [0, 100]
assert df["Access Score"].between(0, 100).all(), "Access Score out of range"
print(f"\\nAccess Score stats: min={df['Access Score'].min()} median={df['Access Score'].median()} max={df['Access Score'].max()}")

df.head(10)
"""
    ),
    md(
        """## 10. Per-param value sanity vs labeled distribution

Compare our output distribution to what the labeled data shows. Large divergence
on a categorical field is a red flag.
"""
    ),
    code(
        """from collections import Counter
from src.calibrate import value_distribution
from src.prompts import PARAMS

for pname in PARAMS.keys():
    ours = Counter(df[pname].astype(str).str.strip())
    theirs = value_distribution(pname)
    print(f"\\n--- {pname} ---")
    print(f"  ours (n={sum(ours.values())}):   {dict(ours.most_common(5))}")
    if theirs:
        print(f"  labels (n={sum(theirs.values())}): {dict(theirs.most_common(5))}")
"""
    ),
    md(
        """## 11. Package the submission ZIP

Bundle result.csv + the notebook + a README into a single archive ready to upload.
"""
    ),
    code(
        """import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from src.runtime import results_dir, project_root

out_dir = results_dir()
zip_path = out_dir / f"submission_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"

readme = '''# Submission — PA Policy Intelligence (PsO ADS Track)

## Contents
- result.csv : 79 rows, 15 columns (Filename, Brand, 12 params, Access Score)
- main.ipynb : the notebook used to generate result.csv
- src/        : source modules
- README.md   : this file

## Reproducibility
Run main.ipynb on Kaggle or Colab free tier with a Gemini API key in
Kaggle Secrets / Colab userdata as GEMINI_API_KEY. The sqlite cache
in cache/gemini.sqlite means re-runs cost zero API calls.

## Approach
Per-parameter Gemini 2.5 Flash calls against PyMuPDF-extracted policy text,
deterministic post-processing for business-rule consistency, and a pure
rule-based Access Score (0–100). See PLAN.md for full design.
'''
(out_dir / "SUBMISSION_README.md").write_text(readme, encoding="utf-8")

src_root = project_root() / "src"
nb_path = project_root() / "notebooks" / "main.ipynb"
result_path = out_dir / "result.csv"
readme_path = out_dir / "SUBMISSION_README.md"

with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
    if result_path.exists():
        z.write(result_path, arcname="result.csv")
    if nb_path.exists():
        z.write(nb_path, arcname="main.ipynb")
    if readme_path.exists():
        z.write(readme_path, arcname="README.md")
    if src_root.exists():
        for f in src_root.rglob("*.py"):
            z.write(f, arcname=str(Path("src") / f.relative_to(src_root)))

print(f"Wrote submission ZIP: {zip_path}")
print(f"  size: {zip_path.stat().st_size / 1024:.1f} KB")
"""
    ),
]


def main() -> None:
    notebook = {
        "cells": CELLS,
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3",
                "language": "python",
                "name": "python3",
            },
            "language_info": {
                "name": "python",
                "version": "3.10",
            },
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    out = Path(__file__).resolve().parent.parent / "notebooks" / "main.ipynb"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(notebook, indent=1), encoding="utf-8")
    print(f"Wrote {out}  ({len(CELLS)} cells)")


if __name__ == "__main__":
    main()
