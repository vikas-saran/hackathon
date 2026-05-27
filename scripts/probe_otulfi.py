"""Probe 247339-4770410.pdf to validate OTULFI extraction accuracy."""
import sys, re
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import extract_pdf, _is_formulary_book, _find_brand_section_window  # type: ignore

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "247339-4770410.pdf")
text = pdf.text
print(f"PDF: {len(pdf.pages)} pages, {len(text):,} chars\n")
print(f"Formulary book: {_is_formulary_book(text)}")
print(f"OTULFI mentions: {len(re.findall(r'(?i)otulfi', text))}")
print(f"ustekinumab-aauz mentions: {len(re.findall(r'(?i)ustekinumab-aauz', text))}")
print()

probes = {
    "Initial Auth Duration": [
        "Initial:", "Initial Authorization", "Authorization of",
        "approved for", "approval will be", "Length of Approval",
        "12 months", "6 months", "16 weeks", "Coverage Duration",
    ],
    "Reauthorization": [
        "Reauthorization", "renewal", "continuation",
        "Continuation:", "Renewal:", "For renewal", "Continued therapy",
        "reapproval", "redetermination",
    ],
    "Step Therapy text": [
        "immunomodulator", "Failure of", "tried and had", "ONE conventional",
        "ONE immunomodulator", "trial of at least", "consecutive month",
        "phototherapy", "methotrexate", "cyclosporine", "acitretin",
    ],
    "TB Test": [
        "tuberculosis", "TB test", "PPD", "TST", "IGRA",
        "QuantiFERON", "latent TB", "LTBI",
    ],
    "Quantity Limits": [
        "Quantity Limit", "Quantity limit", "Quantity Level Limit",
        "QL ", "supply limit",
    ],
    "Specialist": [
        "dermatologist", "rheumatologist", "specialist",
        "board certified", "prescribed by", "Dermatologist",
    ],
    "Age": [
        "years of age", "6 years", "18 years", "FDA approved age",
    ],
}
for label, ns in probes.items():
    print(f"=== {label} ===")
    for n in ns:
        c = text.count(n)
        if c > 0:
            i = text.find(n)
            ctx = text[max(0, i-80):i+len(n)+200].replace("\n", " | ")
            print(f"  [{c:>2}x] {n!r:<28}  ...{ctx}...")
    print()
