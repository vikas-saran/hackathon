"""Probe 55182-4590747.pdf to validate SILIQ extraction accuracy."""
import sys, re
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import extract_pdf, _is_formulary_book, _find_brand_section_window  # type: ignore

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "55182-4590747.pdf")
text = pdf.text
print(f"PDF: {len(pdf.pages)} pages, {len(text):,} chars\n")
print(f"Formulary book: {_is_formulary_book(text)}")
print(f"SILIQ mentions: {len(re.findall(r'(?i)siliq', text))}")
print(f"brodalumab mentions: {len(re.findall(r'(?i)brodalumab', text))}")
print()

probes = {
    "Initial Authorization Duration": [
        "Initial:", "Initial Authorization", "Authorization of",
        "approved for", "approval will be for",
        "16 months", "12 months", "6 months", "4 months",
        "for up to",
    ],
    "Reauthorization Duration": [
        "Reauthorization", "renewal", "continuation",
        "Continuation:", "Renewal:", "reapproval",
    ],
    "TB Test": [
        "tuberculosis", "TB test", "PPD", "TST", "IGRA",
        "QuantiFERON", "latent TB", "LTBI",
    ],
    "Quantity Limits": [
        "Quantity Limit", "Quantity limit", "quantity limits",
        "Quantity Level Limit", "QL ", "supply limit",
    ],
    "Step Therapy / Phototherapy": [
        "step therapy", "conventional agent", "phototherapy",
        "PUVA", "UVB", "acitretin", "methotrexate", "cyclosporine",
    ],
    "Age": [
        "18 years", "adult", "pediatric", ">=18",
    ],
    "Specialist": [
        "dermatologist", "rheumatologist", "specialist",
        "board certified", "prescribed by",
    ],
}
for label, ns in probes.items():
    print(f"=== {label} ===")
    for n in ns:
        c = text.count(n)
        if c > 0:
            i = text.find(n)
            ctx = text[max(0, i-60):i+len(n)+150].replace("\n", " | ")
            print(f"  [{c:>2}x] {n!r:<35}  ...{ctx}...")
    print()
