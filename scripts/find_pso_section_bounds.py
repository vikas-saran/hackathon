"""Probe where the PsO section starts and ends in the OTULFI clinical policy
so we can write a robust _find_pso_section() helper."""
import sys, re
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import extract_pdf  # type: ignore

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "247339-4770410.pdf")
text = pdf.text

# Look for the actual PsO header (not the ToC entry)
print("=== Plaque Psoriasis header candidates ===")
patterns = [
    r"(?m)^\s*[A-Z]\.\s+Plaque\s+Psoriasis\s*\(must\s+meet\s+all\)",
    r"(?m)^\s*[A-Z]\.\s+Plaque\s+Psoriasis\s*\(",
    r"(?m)^\s*Plaque\s+Psoriasis\s*\(must\s+meet\s+all\)",
    r"(?m)^\s*[A-Z]\.\s+Plaque\s+Psoriasis\b",
    r"(?m)^\s*N\.\s+Plaque\s+Psoriasis",
]
for p in patterns:
    matches = list(re.finditer(p, text))
    print(f"\n  pattern {p!r}  -> {len(matches)} hits")
    for m in matches[:3]:
        s = m.start()
        print(f"    at {s}: {text[s:s+200]!r}")

# Find the next top-level section after PsO
print("\n=== Next top-level letter section after PsO start (pos 30108) ===")
after = text[30108:]
for p in [
    r"(?m)^\s*[A-Z]\.\s+(?:Polyarticular|Polymyalgia|Psoriatic|Rheumatoid|Systemic|Ulcerative|Uveitis|Coronavirus|Multiple|Alopecia)",
    r"\nII\.\s+Continued\s+Therapy",
    r"(?m)^\s*II\.\s",
]:
    matches = list(re.finditer(p, after))
    print(f"\n  pattern {p!r}  -> {len(matches)} hits")
    for m in matches[:2]:
        s = m.start() + 30108
        print(f"    at {s}: {text[s:s+200]!r}")

# Show the section content
print("\n=== PsO section content (30108 -> 38000) ===")
print(text[30108:38000])
