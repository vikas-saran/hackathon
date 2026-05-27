"""Verify _is_formulary_book + _find_brand_section_window for ENBREL."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from submission import (  # type: ignore
    extract_pdf, _is_formulary_book, _find_brand_section_window,
    build_field_labeled_evidence, normalize_brand,
)

pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / "283789-5060638.pdf")
text = "\n".join(pdf.pages)
print(f"pages={len(pdf.pages)}  total_chars={len(text):,}")
print(f"len(full_text) >= 100K: {len(text) >= 100_000}")
print(f"text.count('Products Affected') = {text.count('Products Affected')}")
print(f"text.count('Coverage Duration')  = {text.count('Coverage Duration')}")
print(f"_is_formulary_book(text) = {_is_formulary_book(text)}")

win = _find_brand_section_window(text, "ENBREL")
print(f"\nBrand window length: {len(win)} chars")
print("--- first 400 chars of brand window ---")
print(repr(win[:400]))
print("--- last 200 chars of brand window ---")
print(repr(win[-200:]))

# Now build the full evidence and look for [Formulary Brand Row] section
ev = build_field_labeled_evidence(pdf.pages, "ENBREL")
brand_row_idx = ev.find("[Formulary Brand Row")
print(f"\n[Formulary Brand Row ...] header found in evidence: {brand_row_idx >= 0}")
print(f"Total evidence length: {len(ev):,} chars")
