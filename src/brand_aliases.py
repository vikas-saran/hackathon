"""Canonical PsO brand list + alias map + per-PDF brand discovery.

Canonical names come from the 'PsO Brands- For Ground Truth' tab of
PA_Business_Rules.xlsx. Aliases cover generic names (ustekinumab -> STELARA)
and common abbreviations seen in payer policy text (UST -> STELARA).

Each canonical brand has an entry in ALIASES that includes the brand name itself
(lowercased) so a single dict lookup works for both forms.
"""

from __future__ import annotations

import re
from typing import Iterable


# 36-brand canonical list. Uppercase matches the Submissions tab convention.
# (Psychiva / Quallent is a single row in the xlsx but split into two distinct
#  canonical entries here since they're separately distributed products.)
CANONICAL_BRANDS: tuple[str, ...] = (
    "ACITRETIN",
    "AMJEVITA",
    "AVSOLA",
    "BIMZELX",
    "CIMZIA",
    "COSENTYX",
    "CYCLOSPORINE",
    "CYLTEZO",
    "ENBREL",
    "HUMIRA",
    "HYRIMOZ",
    "IDACIO",
    "ILUMYA",
    "INFLECTRA",
    "HULIO",
    "METHOTREXATE",
    "OTEZLA",
    "REMICADE",
    "RENFLEXIS",
    "SILIQ",
    "SKYRIZI",
    "SOTYKTU",
    "STELARA",
    "TALTZ",
    "TREMFYA",
    "VTAMA",
    "YUFLYMA",
    "YUSIMRY",
    "ZORYVE",
    "WEZLANA",
    "SELARSDI",
    "YESINTEK",
    "PSYCHIVA",
    "QUALLENT",
    "STEQEYMA",
    "OTULFI",
)


# Generic / INN names and short forms. Each maps to the canonical brand name.
# Where multiple branded products share a generic (e.g. infliximab), the alias
# resolves to the originator product unless the PDF context disambiguates.
_GENERIC_ALIASES: dict[str, str] = {
    # --- Legacy systemic agents (generic == canonical) ---
    "acitretin": "ACITRETIN",
    "cyclosporine": "CYCLOSPORINE",
    "methotrexate": "METHOTREXATE",

    # --- Ustekinumab (originator + biosimilars) ---
    "ustekinumab": "STELARA",
    "ust": "STELARA",
    "ustekinumab-auub": "WEZLANA",
    "ustekinumab-aysz": "SELARSDI",
    "ustekinumab-vkce": "STEQEYMA",
    "ustekinumab-aoxm": "OTULFI",
    "ustekinumab-fxfm": "PSYCHIVA",

    # --- Adalimumab (originator + biosimilars) ---
    "adalimumab": "HUMIRA",
    "adalimumab-atto": "AMJEVITA",
    "adalimumab-adbm": "CYLTEZO",
    "adalimumab-fkjp": "HULIO",
    "adalimumab-adaz": "HYRIMOZ",
    "adalimumab-aacf": "IDACIO",
    "adalimumab-aaty": "YUFLYMA",
    "adalimumab-aqvh": "YUSIMRY",
    "adalimumab-ryvk": "YESINTEK",
    "adalimumab-quallent": "QUALLENT",

    # --- Infliximab (originator + biosimilars) ---
    "infliximab": "REMICADE",
    "infliximab-dyyb": "INFLECTRA",
    "infliximab-abda": "RENFLEXIS",
    "infliximab-axxq": "AVSOLA",
    "infliximab-qbtx": "AVSOLA",

    # --- Other biologics & small molecules ---
    "secukinumab": "COSENTYX",
    "ixekizumab": "TALTZ",
    "risankizumab": "SKYRIZI",
    "risankizumab-rzaa": "SKYRIZI",
    "guselkumab": "TREMFYA",
    "tildrakizumab": "ILUMYA",
    "tildrakizumab-asmn": "ILUMYA",
    "brodalumab": "SILIQ",
    "etanercept": "ENBREL",
    "certolizumab": "CIMZIA",
    "certolizumab pegol": "CIMZIA",
    "apremilast": "OTEZLA",
    "deucravacitinib": "SOTYKTU",
    "tapinarof": "VTAMA",
    "bimekizumab": "BIMZELX",
    "bimekizumab-bkzx": "BIMZELX",
    "roflumilast": "ZORYVE",
}


# Brand-name aliases (lowercased) for the lookup table. Adds every canonical
# brand to its own key so the same dict serves both forms.
ALIASES: dict[str, str] = {b.lower(): b for b in CANONICAL_BRANDS}
ALIASES.update(_GENERIC_ALIASES)


# Conventional / generic agents that almost never appear as a PA SUBJECT but
# routinely appear as PREREQUISITE step-therapy entries. Discovery should
# detect them, but pipeline callers can choose to skip emitting rows.
CONVENTIONAL_AGENTS: frozenset[str] = frozenset(
    {"ACITRETIN", "CYCLOSPORINE", "METHOTREXATE"}
)


def normalize_brand(s: str | None) -> str | None:
    """Map a brand-ish string to its canonical form, or None if unknown."""
    if not s:
        return None
    key = re.sub(r"[®™\s]+", " ", str(s).strip().lower()).strip()
    if not key:
        return None
    if key in ALIASES:
        return ALIASES[key]
    # Try the first word — handles 'Stelara SC', 'Cimzia 200', 'Humira (adalimumab)'.
    first = key.split()[0]
    return ALIASES.get(first)


# Precompiled patterns: word-boundary match for each alias. Sorted longest-first
# so 'adalimumab-atto' wins over 'adalimumab' for the same span.
_DISCOVERY_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(rf"(?i)(?<![a-z0-9-]){re.escape(alias)}(?![a-z0-9-])"), canonical)
    for alias, canonical in sorted(
        ALIASES.items(), key=lambda kv: -len(kv[0])
    )
]


def discover_brands(
    pdf_text: str,
    *,
    include_conventional: bool = False,
    min_mentions: int = 1,
) -> list[str]:
    """Return canonical brands mentioned in the PDF text, sorted alphabetically.

    A brand counts as 'mentioned' if any alias appears as a whole word (or
    hyphenated token) at least `min_mentions` times. Conventional agents
    (methotrexate, etc.) are excluded by default — they typically appear only
    as step-therapy prerequisites, not as PA subjects.
    """
    counts: dict[str, int] = {}
    for pattern, canonical in _DISCOVERY_PATTERNS:
        n = len(pattern.findall(pdf_text))
        if n:
            counts[canonical] = counts.get(canonical, 0) + n
    kept = [b for b, n in counts.items() if n >= min_mentions]
    if not include_conventional:
        kept = [b for b in kept if b not in CONVENTIONAL_AGENTS]
    return sorted(kept)


def brand_mention_counts(pdf_text: str) -> dict[str, int]:
    """Per-brand alias hit counts — useful for debugging discovery output."""
    counts: dict[str, int] = {}
    for pattern, canonical in _DISCOVERY_PATTERNS:
        n = len(pattern.findall(pdf_text))
        if n:
            counts[canonical] = counts.get(canonical, 0) + n
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


_NEG_PHRASES = (
    "not covered on any",
    "not covered on the",
    "not on formulary",
    "non-formulary",
    "not medically necessary",
    "not preferred",
    "excluded from coverage",
    "is not approvable",
)


def is_excluded_from_formulary(pdf_text: str, brand: str) -> bool:
    """Heuristic: does the policy list the brand as not-covered / not-MN?

    Looks for the brand name within ~80 chars of a negative-coverage phrase.
    False positives are OK — used as a hint to lower the prompt's brand
    confidence, not as a hard exclusion.
    """
    canonical = normalize_brand(brand) or brand.upper()
    aliases = [a for a, c in ALIASES.items() if c == canonical]
    text_lc = pdf_text.lower()
    for alias in aliases:
        for m in re.finditer(rf"(?<![a-z0-9-]){re.escape(alias)}(?![a-z0-9-])", text_lc):
            window = text_lc[max(0, m.start() - 80): m.end() + 80]
            if any(neg in window for neg in _NEG_PHRASES):
                return True
    return False


def brand_context_block(pdf_text: str, brand: str, *, window_chars: int = 600) -> str:
    """Concatenate snippets of pdf_text mentioning `brand` (any alias).

    Returns a brand-focused 'context hint' the prompt can prepend before the
    full policy. Each hit contributes ~window_chars of surrounding text;
    overlapping hits are merged.
    """
    canonical = normalize_brand(brand) or brand.upper()
    aliases = [a for a, c in ALIASES.items() if c == canonical]
    text_lc = pdf_text.lower()
    spans: list[tuple[int, int]] = []
    for alias in aliases:
        for m in re.finditer(rf"(?<![a-z0-9-]){re.escape(alias)}(?![a-z0-9-])", text_lc):
            start = max(0, m.start() - window_chars // 2)
            end = min(len(pdf_text), m.end() + window_chars // 2)
            spans.append((start, end))
    if not spans:
        return ""
    # Merge overlapping spans
    spans.sort()
    merged: list[list[int]] = [list(spans[0])]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return "\n\n[...]\n\n".join(pdf_text[s:e] for s, e in merged)


if __name__ == "__main__":
    import sys
    from pathlib import Path
    import fitz  # type: ignore

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        "Sample_PsO_ADS_Track/8898-4735285.pdf"
    )
    doc = fitz.open(str(target))
    text = "\n".join(p.get_text("text") or "" for p in doc)
    doc.close()
    print(f"PDF: {target}  ({len(text):,} chars)")
    print(f"Brand mentions (all aliases):")
    for brand, n in brand_mention_counts(text).items():
        excluded = "  EXCLUDED" if is_excluded_from_formulary(text, brand) else ""
        print(f"  {n:4d}  {brand}{excluded}")
    print()
    print("discover_brands() result:")
    for b in discover_brands(text):
        print(f"  - {b}")
