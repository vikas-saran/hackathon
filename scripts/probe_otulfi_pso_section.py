"""Find the OTULFI / plaque psoriasis section in 247339-4770410.pdf."""
import sys, re
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import extract_pdf  # type: ignore

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "247339-4770410.pdf")
text = pdf.text

# Find positions of "Plaque Psoriasis" or "PsO" section headers + OTULFI mentions
print("=== OTULFI positions in PDF ===")
for m in re.finditer(r"(?i)\botulfi\b", text):
    s = m.start()
    print(f"\nat {s}: ...{text[max(0,s-200):s+300]!r}...")

print("\n\n=== PsO / Plaque Psoriasis section headers ===")
for m in re.finditer(r"(?i)\b(?:plaque\s+psoriasis|chronic\s+plaque\s+psoriasis)\b", text):
    s = m.start()
    snippet = text[max(0,s-100):s+500].replace("\n", " | ")
    print(f"\n  at {s}: {snippet[:600]!r}...")

print("\n\n=== Brand-specific age carve-out for OTULFI ===")
# The line "For Cimzia, Entyvio, Imuldosa, Otulfi, ... : age ≥ 18 years"
for m in re.finditer(r"(?i)Otulfi", text):
    s = m.start()
    # Show ~400 chars before and 300 after to capture the surrounding age clause
    surround = text[max(0, s-400):s+400]
    if "age" in surround.lower() and "year" in surround.lower():
        print(f"\nAGE context near OTULFI at {s}:")
        print(f"  {surround!r}")
        break
