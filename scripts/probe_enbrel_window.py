"""Locate the ENBREL brand row in the formulary book and show the surrounding
text so we know exactly what a brand-scoped window should capture."""
import sys, re
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import extract_pdf  # type: ignore

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "283789-5060638.pdf")
text = pdf.text
print(f"PDF: {len(pdf.pages)} pages, {len(text):,} chars\n")

# Find every ENBREL mention
positions = [m.start() for m in re.finditer(r"\bENBREL\b", text, re.IGNORECASE)]
print(f"ENBREL mentions: {len(positions)} at positions {positions[:8]}...\n")

# Look for the "Enbrel" header row (capitalized as drug section header)
header_matches = list(re.finditer(r"^Enbrel\s*$", text, re.MULTILINE))
print(f"^Enbrel$ section header matches: {len(header_matches)}")
for hm in header_matches:
    print(f"  at position {hm.start()}")

# Take the first header position and show a wide window
if header_matches:
    s = header_matches[0].start()
    window = text[s : s + 4500]
    print(f"\n=== ENBREL section text (first 4500 chars from header) ===\n{window}\n=== end ===")

# Search for "Coverage Duration" + nearest brand context
cov_positions = [m.start() for m in re.finditer(r"Coverage\s+Duration", text)]
print(f"\n'Coverage Duration' mentions: {len(cov_positions)} at first 5: {cov_positions[:5]}")
print("\n=== Find a Coverage Duration near ENBREL ===")
for cp in cov_positions:
    near_enbrel = any(abs(cp - ep) < 2000 for ep in positions)
    if near_enbrel:
        print(f"\n  CD at {cp} (near ENBREL):")
        print("  context:", repr(text[cp:cp+250]))
        print("  follow-up 600 chars:", repr(text[cp+250:cp+800]))
        break

# Look for "For Continuation use" specifically
cont_use_positions = [m.start() for m in re.finditer(r"For Continuation use", text)]
print(f"\n'For Continuation use' mentions: {len(cont_use_positions)}")
for cup in cont_use_positions[:3]:
    print(f"\n  at {cup}: ...{text[cup:cup+400]!r}...")
