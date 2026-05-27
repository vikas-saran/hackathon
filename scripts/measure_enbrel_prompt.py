"""Measure exactly what we send today for (283789-5060638.pdf, ENBREL):
section sizes in chars + estimated tokens, so we know where the budget goes."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import (  # type: ignore
    extract_pdf, build_field_labeled_evidence, build_bundle_prompt,
    normalize_brand, is_excluded_from_formulary, fda_age_for,
    _is_formulary_book, _find_brand_section_window,
)

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "283789-5060638.pdf")
brand = normalize_brand("ENBREL")
full = "\n".join(pdf.pages)

print(f"PDF: {len(pdf.pages)} pages, {len(full):,} chars total")
print(f"Formulary book detected: {_is_formulary_book(full)}")
brand_window = _find_brand_section_window(full, brand)
print(f"Brand window: {len(brand_window):,} chars\n")

# Current evidence
ev = build_field_labeled_evidence(pdf.pages, brand)
print(f"=== Current evidence (all field groups) ===")
print(f"Total evidence: {len(ev):,} chars  (~{len(ev)//4:,} tokens)")
# Per-section breakdown
import re
section_headers = list(re.finditer(r"\n?\[([^\]]+)\]\n", ev))
section_headers_full = [(m.group(1), m.start()) for m in section_headers]
for i, (label, start) in enumerate(section_headers_full):
    end = section_headers_full[i+1][1] if i+1 < len(section_headers_full) else len(ev)
    body_len = end - start
    print(f"  [{label}]  {body_len:,} chars  (~{body_len//4:,} tok)")

# Total prompt
prompt = build_bundle_prompt(
    brand=brand, pdf_text="", brand_context="",
    fda_label_age=fda_age_for(brand),
    excluded_hint=is_excluded_from_formulary(pdf.text, brand),
    max_policy_chars=22_000, max_context_chars=8_000,
    field_labeled_evidence=ev,
)
print(f"\n=== Full prompt ===")
print(f"  Total: {len(prompt):,} chars  (~{len(prompt)//4:,} tokens)")
print(f"  Static scaffold: {len(prompt) - len(ev):,} chars  (~{(len(prompt) - len(ev))//4:,} tokens)")
print(f"  Evidence:        {len(ev):,} chars  (~{len(ev)//4:,} tokens)")
