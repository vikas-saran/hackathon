"""Run smoke on all 3 audited (file, brand) pairs with fresh caches, then
score each against ground_truth_last3.csv."""
import asyncio
import json
import sys
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from submission import (  # type: ignore
    extract_pdf, extract_one_brand, LlmClient, open_cache, get_api_keys,
    DEFAULT_BASE_URL, DEFAULT_MODEL,
)
from score_against_truth import load_truth_csv, score_row, report, ALL_FIELDS

PAIRS = [
    ("330107-4979411.pdf", "YESINTEK"),
    ("283789-5060638.pdf", "ENBREL"),
    ("55182-4590747.pdf", "SILIQ"),
]


async def run_one(filename: str, brand: str, cache_db: Path):
    pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / filename)
    keys = get_api_keys()
    conn = open_cache(cache_db)
    client = LlmClient(api_keys=keys, conn=conn, base_url=DEFAULT_BASE_URL, model=DEFAULT_MODEL)
    try:
        row = await extract_one_brand(client, pdf, brand)
    finally:
        conn.close()
    return row


async def main():
    truth = load_truth_csv(ROOT / "ground_truth_last3.csv")
    total_ok, total = 0, 0
    summary = []
    for filename, brand in PAIRS:
        cache_db = ROOT / "cache" / f"final_{filename.replace('.pdf','')}_{brand}.sqlite"
        if cache_db.exists():
            cache_db.unlink()
        row = await run_one(filename, brand, cache_db)
        scored = score_row(
            truth[(filename, brand)],
            row.values,
            str(row.access_score),
        )
        n_ok = report(f"{filename}  /  {brand}  -> score={row.access_score}", scored)
        total_ok += n_ok
        total += len(ALL_FIELDS)
        summary.append((filename, brand, n_ok, len(ALL_FIELDS)))

    print(f"\n{'#'*78}\nOVERALL\n{'#'*78}")
    for filename, brand, n_ok, n_total in summary:
        pct = 100 * n_ok / n_total
        mark = "✅" if n_ok == n_total else ("⚠️ " if n_ok >= n_total - 1 else "❌")
        print(f"  {mark} {filename:<28} {brand:<10}  {n_ok}/{n_total}  ({pct:.1f}%)")
    pct = 100 * total_ok / total
    print(f"\n  TOTAL: {total_ok}/{total}  ({pct:.1f}%)")


if __name__ == "__main__":
    asyncio.run(main())
