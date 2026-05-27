"""Score model output against ground_truth_last3.csv.

For categorical / numeric fields (Age, counts, durations, Yes/No fields):
  strict equality on whitespace-normalized values.
For verbatim-text fields (Step Therapy, QL, Reauth Reqs):
  case-insensitive substring containment - pass if ground truth is a
  substring of model output OR vice versa OR the longer of the two contains
  >= 60 chars of the shorter (handles partial captures).
"""
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CATEGORICAL_FIELDS = {
    "Age", "Number of Steps through Brands", "Number of Steps through Generic",
    "Step through-Phototherapy", "TB Test required", "Specialist Types",
    "Initial Authorization Duration(in-months)",
    "Reauthorization Duration(in-months)", "Reauthorization Required",
    "Access Score",
}
TEXT_FIELDS = {
    "Step Therapy Requirements Documented in Policy",
    "Quantity Limits",
    "Reauthorization Requirements Documented in Policy",
}
ALL_FIELDS = sorted(CATEGORICAL_FIELDS | TEXT_FIELDS)


def norm(s: str) -> str:
    return " ".join((s or "").split()).lower()


def text_match(expected: str, actual: str, min_overlap: int = 60) -> tuple[bool, str]:
    e, a = norm(expected), norm(actual)
    if e == a:
        return True, "exact"
    if e and e in a:
        return True, "expected ⊂ actual"
    if a and a in e:
        return True, "actual ⊂ expected"
    # Loose: longest common substring length
    for k in range(min(len(e), len(a)), min_overlap - 1, -1):
        for i in range(len(e) - k + 1):
            if e[i:i+k] in a:
                return True, f"shared {k}-char fragment"
    return False, "no substantial overlap"


def cat_match(expected: str, actual: str) -> tuple[bool, str]:
    return (norm(expected) == norm(actual), "exact" if norm(expected) == norm(actual) else "diff")


def score_row(truth: dict, model_values: dict, model_score: str) -> dict:
    res = {}
    full = {**model_values, "Access Score": model_score}
    for f in ALL_FIELDS:
        e = truth.get(f, "")
        a = full.get(f, "")
        if f in TEXT_FIELDS:
            ok, why = text_match(e, a)
        else:
            ok, why = cat_match(e, a)
        res[f] = (ok, why, e, a)
    return res


def trunc(s: str, n: int = 70) -> str:
    s = (s or "").replace("\n", " ")
    return s if len(s) <= n else s[:n-1] + "…"


def report(label: str, scored: dict) -> int:
    print(f"\n{'='*78}\n{label}\n{'='*78}")
    n_ok = 0
    for f in ALL_FIELDS:
        ok, why, e, a = scored[f]
        mark = "✅" if ok else "❌"
        if ok:
            n_ok += 1
        print(f"  {mark} {f:<52}  [{why}]")
        if not ok:
            print(f"      expected: {trunc(e, 200)!r}")
            print(f"      actual  : {trunc(a, 200)!r}")
    print(f"\n  Score: {n_ok}/{len(ALL_FIELDS)} = {100*n_ok/len(ALL_FIELDS):.1f}%")
    return n_ok


def load_truth_csv(p: Path) -> dict:
    with open(p, newline="", encoding="utf-8") as f:
        return {(r["Filename"], r["Brand"]): r for r in csv.DictReader(f)}


if __name__ == "__main__":
    truth = load_truth_csv(ROOT / "ground_truth_last3.csv")
    print(f"Loaded {len(truth)} ground-truth rows from ground_truth_last3.csv")
    print(f"  Pairs: {list(truth.keys())}")
