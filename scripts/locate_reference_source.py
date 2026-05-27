"""Find which PDF actually contains the Reference-tab screenshot phrases.
The Reference tab in PA_Business_Rules.xlsx illustrates a Yesintek-style rubric
example; this script finds the source policy by searching for verbatim hits."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import extract_pdf  # type: ignore

needles = [
    "Documentation for all indications",
    "unable to take Yesintek",
    "where indicated, for the given diagnosis",
    "tuberculosis skin test",
    "interferon-release assay",
    "Quantity Level Limit",
    "Coverage Duration",
    "Authorization of 12 months may be granted",
    "Inadequate response or intolerance to phototherapy",
    "Initial: 6 months",
]
pdfs = sorted((ROOT / "Sample_PsO_ADS_Track").glob("*.pdf"))
print(f"Scanning {len(pdfs)} PDFs...\n")
hit_counts: dict[str, int] = {}
detail: dict[str, list[str]] = {}
for p in pdfs:
    try:
        text = extract_pdf(p).text
    except Exception as e:
        continue
    hits = [n for n in needles if n in text]
    if hits:
        hit_counts[p.name] = len(hits)
        detail[p.name] = hits

ranked = sorted(hit_counts.items(), key=lambda kv: -kv[1])
print(f"{'#':>2}  {'Filename':<28}  hits/{len(needles)}  matched phrases")
print("-" * 100)
for i, (name, n) in enumerate(ranked[:15], 1):
    print(f"{i:>2}  {name:<28}  {n:>2}/{len(needles)}    {detail[name][:4]}")
