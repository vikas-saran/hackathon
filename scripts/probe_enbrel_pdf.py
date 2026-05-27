"""Probe 283789-5060638.pdf to check whether NA values reflect genuine
absence in the policy or missed retrieval."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import extract_pdf  # type: ignore

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "283789-5060638.pdf")
text = pdf.text
print(f"PDF: {len(pdf.pages)} pages, {len(text):,} chars\n")

probes = {
    "TB/tuberculosis indicators": [
        "tuberculosis", "TB test", "PPD", "TST ", "IGRA",
        "QuantiFERON", "latent TB", "LTBI", "interferon-release",
    ],
    "Quantity Limit indicators": [
        "Quantity Limit", "Quantity Level Limit", "quantity limit",
        "QL", "supply limit", "Maximum dose",
    ],
    "Specialist indicators": [
        "dermatologist", "rheumatologist", "specialist",
        "board certified", "prescribed by", "consultation with",
    ],
    "Initial Auth duration": [
        "Initial:", "Initial Authorization", "Authorization of",
        "approved for", "approval will be", "Coverage Duration",
        "12 months", "6 months", "3 months",
    ],
    "Reauthorization": [
        "Reauthorization", "reauthorization", "renewal",
        "Renewal:", "Continuation", "continuation criteria",
        "continued therapy", "reapproval",
    ],
    "Age": [
        "years of age", "years and older", ">=", "age of",
        ">=4", ">=18", "4 years", "FDA approved age", "FDA label",
    ],
}
for label, ns in probes.items():
    print(f"=== {label} ===")
    for n in ns:
        c = text.count(n)
        if c > 0:
            i = text.find(n)
            ctx = text[max(0, i-50):i+len(n)+80].replace("\n", " | ")
            print(f"  [{c}x] {n!r:<28}  ctx: ...{ctx}...")
        else:
            print(f"  [0x] {n!r}")
    print()
