"""Side-by-side compare 70B smoke vs 8B baseline for the same 10 (Filename, Brand) pairs."""
import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
P70 = ROOT / "smoke_70b_10.csv"
P8B = ROOT / "result_8b.csv"


def load(path):
    with open(path, newline="", encoding="utf-8") as f:
        return {(r["Filename"], r["Brand"]): r for r in csv.DictReader(f)}


FIELDS = [
    "Age",
    "Step Therapy Requirements Documented in Policy",
    "Number of Steps through Brands",
    "Number of Steps through Generic",
    "Step through-Phototherapy",
    "TB Test required",
    "Quantity Limits",
    "Specialist Types",
    "Initial Authorization Duration(in-months)",
    "Reauthorization Duration(in-months)",
    "Reauthorization Required",
    "Reauthorization Requirements Documented in Policy",
    "Access Score",
]

SHORT = {
    "Step Therapy Requirements Documented in Policy": "StepTxt",
    "Number of Steps through Brands": "#Brand",
    "Number of Steps through Generic": "#Gen",
    "Step through-Phototherapy": "Photo",
    "TB Test required": "TB",
    "Quantity Limits": "QL",
    "Specialist Types": "Spec",
    "Initial Authorization Duration(in-months)": "InitDur",
    "Reauthorization Duration(in-months)": "ReDur",
    "Reauthorization Required": "ReReq",
    "Reauthorization Requirements Documented in Policy": "ReTxt",
    "Access Score": "Score",
}


def trunc(s, n=60):
    s = (s or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "..."


def main():
    rows70 = load(P70)
    rows8 = load(P8B)

    diffs_per_field = {f: 0 for f in FIELDS}
    score_pairs = []
    print(f"{'#':>2}  {'Filename':<22}  {'Brand':<10}  70B Score | 8B Score")
    print("-" * 70)
    for i, key in enumerate(rows70.keys(), 1):
        r70 = rows70[key]
        r8 = rows8.get(key)
        if r8 is None:
            print(f"{i:>2}  {key[0]:<22}  {key[1]:<10}  (8B missing)")
            continue
        score_pairs.append((key, r70["Access Score"], r8["Access Score"]))
        print(f"{i:>2}  {key[0]:<22}  {key[1]:<10}  {r70['Access Score']:>9} | {r8['Access Score']:>8}")
        for f in FIELDS:
            if (r70.get(f) or "") != (r8.get(f) or ""):
                diffs_per_field[f] += 1
    print()
    print("=== Per-field disagreement count (out of 10) ===")
    for f in FIELDS:
        bar = "#" * diffs_per_field[f]
        print(f"  {SHORT.get(f, f):<8}  {diffs_per_field[f]:>2}  {bar}")
    print()
    total_cells = len(FIELDS) * len(rows70)
    total_diffs = sum(diffs_per_field.values())
    print(f"Overall: {total_diffs}/{total_cells} cells disagree ({100*total_diffs/total_cells:.1f}%)")
    print()
    print("=== Notable per-row deltas ===")
    for i, key in enumerate(rows70.keys(), 1):
        r70 = rows70[key]
        r8 = rows8.get(key)
        if r8 is None:
            continue
        print(f"\n[{i}] {key[0]} / {key[1]}")
        for f in FIELDS:
            v70 = (r70.get(f) or "").strip()
            v8 = (r8.get(f) or "").strip()
            if v70 != v8:
                print(f"    {SHORT.get(f, f):<8}  70B={trunc(v70)!r}")
                print(f"    {'':<8}  8B ={trunc(v8)!r}")


if __name__ == "__main__":
    main()
