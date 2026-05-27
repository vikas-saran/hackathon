"""Calibration utilities backed by the 'Additional Extracted Data' tab.

IMPORTANT FINDING (2026-05-23): the labeled rows in that tab cover 247 OTHER
PDFs that are NOT in our Sample_PsO_ADS_Track directory. So we cannot run a
true per-param accuracy eval against them.

What we CAN do with this data:
    1. value distributions — see what canonical outputs look like per param
       (so we sanity-check that our extractor produces values in the same shape)
    2. few-shot example mining — pick representative (param-value) examples
       per brand to seed the prompt few-shot block
    3. business-rule cross-checks — discover patterns like
       "when Reauthorization Duration is non-NA, Reauthorization Required is always Yes"
"""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import openpyxl

from src.prompts import PARAMS
from src.runtime import business_rules_path


def load_labeled_rows(xlsx_path: Path | None = None) -> tuple[list[str], list[list[Any]]]:
    p = xlsx_path or business_rules_path()
    wb = openpyxl.load_workbook(str(p), data_only=True)
    ws = wb["Additional Extracted Data"]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    if not rows:
        return [], []
    header = [str(c) if c else "" for c in rows[0]]
    data = [r for r in rows[1:] if r and r[0]]
    return header, data


def value_distribution(param_name: str) -> Counter:
    """Return Counter of values for a given param across all labeled rows."""
    spec = PARAMS[param_name]
    if not spec.additional_extracted_col:
        return Counter()
    header, data = load_labeled_rows()
    try:
        col = header.index(spec.additional_extracted_col)
    except ValueError:
        return Counter()
    counts: Counter = Counter()
    for row in data:
        if col >= len(row):
            continue
        v = row[col]
        if v is None:
            counts["<missing>"] += 1
        else:
            counts[str(v).strip()] += 1
    return counts


def print_all_distributions(top_n: int = 8) -> None:
    print(f"\nValue distributions for our 12 params (top {top_n} per param)")
    print("=" * 78)
    for pname in PARAMS.keys():
        spec = PARAMS[pname]
        if not spec.additional_extracted_col:
            continue
        counts = value_distribution(pname)
        if not counts:
            print(f"\n{pname}\n  (no data in labeled tab)")
            continue
        total = sum(counts.values())
        print(f"\n{pname}  (n={total})")
        for val, n in counts.most_common(top_n):
            v = val if len(val) < 60 else val[:57] + "..."
            print(f"  {n:>4d}  {v}")


def distribution_by_brand(param_name: str, brand: str) -> Counter:
    """Filter the distribution to one brand (useful for brand-specific few-shot)."""
    spec = PARAMS[param_name]
    if not spec.additional_extracted_col:
        return Counter()
    header, data = load_labeled_rows()
    try:
        col = header.index(spec.additional_extracted_col)
    except ValueError:
        return Counter()
    counts: Counter = Counter()
    for row in data:
        if len(row) <= max(col, 1):
            continue
        row_brand = str(row[1] or "").strip().lower()
        if row_brand != brand.lower():
            continue
        v = row[col]
        if v is None:
            continue
        counts[str(v).strip()] += 1
    return counts


def consistency_check_reauth_required() -> dict[str, Any]:
    """Verify the business rule: Reauth Required = Yes iff Duration OR Requirements non-NA.

    Returns a report on whether the labeled data follows the rule.
    """
    header, data = load_labeled_rows()
    try:
        req_col = header.index("param_reauthorization_required")
        dur_col = header.index("param_reauthorization_duration")
        reqts_col = header.index(
            "param_reauthorization_requirements_documented_in_policy"
        )
    except ValueError:
        return {"error": "expected columns missing from labeled tab"}

    consistent = 0
    inconsistent = 0
    examples = []
    for row in data:
        if max(req_col, dur_col, reqts_col) >= len(row):
            continue
        req = str(row[req_col] or "").strip().lower()
        dur = str(row[dur_col] or "").strip().lower()
        reqts = str(row[reqts_col] or "").strip().lower()
        derived = "yes" if (dur not in ("", "na") or reqts not in ("", "na")) else "no"
        if req == derived:
            consistent += 1
        else:
            inconsistent += 1
            if len(examples) < 5:
                examples.append(
                    {"labeled": req, "derived": derived, "dur": dur, "reqts": reqts[:60]}
                )
    return {
        "consistent": consistent,
        "inconsistent": inconsistent,
        "total": consistent + inconsistent,
        "examples_of_inconsistency": examples,
    }


if __name__ == "__main__":
    header, data = load_labeled_rows()
    print(f"Labeled tab: {len(data)} rows, {len(header)} columns")
    print(f"Header overlap with our PARAMS:")
    for pname, spec in PARAMS.items():
        match = spec.additional_extracted_col in header
        print(f"  {'OK' if match else '  '}  {pname}")

    print_all_distributions(top_n=6)

    print("\n\nBusiness-rule consistency check:")
    print("  (Reauth Required = Yes iff Duration OR Requirements non-NA)")
    print(consistency_check_reauth_required())
