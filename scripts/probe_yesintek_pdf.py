"""Probe what's actually in the Yesintek PDF text + the page-filtered evidence
we send to the LLM. Helps explain why TB/QL/universal-step are still missing."""
import sys, re
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import (  # type: ignore
    extract_pdf, build_field_labeled_evidence, normalize_brand,
)

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "255515-5050321.pdf")
text = pdf.text
print(f"PDF pages: {len(pdf.pages)}  total chars: {len(text):,}")

probes = [
    "Documentation for all indications",
    "unable to take",
    "where indicated, for the given diagnosis",
    "ustekinumab-kfce",
    "Yesintek",
    "negative tuberculosis",
    "tuberculosis",
    "TST",
    "IGRA",
    "interferon-release",
    "QuantiFERON",
    "Quantity Level Limit",
    "Quantity Limit",
    "Initial:",
    "Renewal:",
    "Coverage Duration",
    "Authorization of 12 months",
    "Initial Authorization",
    "6 months",
]
print("\n=== Phrase presence in raw PDF text ===")
for p in probes:
    cnt = text.count(p)
    pos = text.find(p)
    print(f"  {p!r:<45}  count={cnt:>2}  first_at={pos}")

print("\n=== Field-labeled evidence the LLM actually sees ===")
evidence = build_field_labeled_evidence(pdf.pages, normalize_brand("YESINTEK"))
# Print only the sections that matter
for label in ["Step Therapy", "TB Test", "Quantity Limits", "Initial Authorization"]:
    idx = evidence.find(f"[{label}]")
    if idx == -1:
        print(f"\n--- [{label}] NOT FOUND in evidence ---")
        continue
    nxt = evidence.find("\n\n[", idx + 1)
    block = evidence[idx : nxt if nxt > 0 else idx + 2000]
    print(f"\n--- {block[:1500]}{'...' if len(block) > 1500 else ''} ---")
