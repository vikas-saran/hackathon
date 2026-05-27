"""Per-brand FDA-labelled minimum age for plaque psoriasis.

When a PA policy says 'per FDA label' / 'as per prescribing information' or
omits an explicit age threshold, we fall back to this table. Values are the
FDA-approved minimum age for chronic plaque psoriasis indication only
(other indications may approve broader ranges).

Sources: FDA prescribing information for each product, as of 2024-10.
'Adult' = no pediatric PsO approval, conservatively encoded as '>=18'.
Updates: when FDA expands a pediatric indication, update the value here.
"""

from __future__ import annotations


# Canonical brand -> minimum age string. Format mirrors the Submissions schema:
# '>=N' for an explicit threshold, 'FDA approved age' if unknown / variable.
FDA_MIN_AGE: dict[str, str] = {
    "STELARA": ">=6",        # PsO approved 6+
    "COSENTYX": ">=6",       # PsO approved 6+
    "TALTZ": ">=6",          # PsO approved 6+
    "ENBREL": ">=4",         # PsO approved 4+
    "TREMFYA": ">=18",
    "SKYRIZI": ">=18",
    "CIMZIA": ">=18",
    "SILIQ": ">=18",
    "ILUMYA": ">=18",
    "OTEZLA": ">=6",         # PsO expanded to 6+ in 2024
    "HUMIRA": ">=18",        # PsO label is adult; pediatric is for other indications
    "AMJEVITA": ">=18",
    "AVSOLA": ">=18",
    "BIMZELX": ">=18",
    "CYLTEZO": ">=18",
    "HADLIMA": ">=18",
    "HULIO": ">=18",
    "HYRIMOZ": ">=18",
    "IDACIO": ">=18",
    "INFLECTRA": ">=18",
    "REMICADE": ">=18",      # PsO label adult; pediatric Crohn's is separate
    "RENFLEXIS": ">=18",
    "SIMLANDI": ">=18",
    "SOTYKTU": ">=18",
    "VTAMA": ">=2",          # Topical, broad pediatric
    "YUFLYMA": ">=18",
    "YUSIMRY": ">=18",
    "ZORYVE": ">=2",         # Topical
    "WEZLANA": ">=6",        # Ustekinumab biosimilar
    "SELARSDI": ">=6",
    "YESINTEK": ">=6",
    "PSYCHIVA": ">=6",
    "QUALLENT": ">=6",
    "STEQEYMA": ">=6",
    "OTULFI": ">=6",
    # Conventional agents — included for completeness; pipeline normally skips
    # emitting rows for these as PA subjects.
    "ACITRETIN": ">=18",
    "CYCLOSPORINE": ">=18",
    "METHOTREXATE": ">=18",
}


def fda_age_for(brand: str | None) -> str:
    """Look up FDA minimum age for `brand`. Returns 'FDA approved age' if unknown."""
    if not brand:
        return "FDA approved age"
    return FDA_MIN_AGE.get(brand.upper(), "FDA approved age")


_DEFER_TOKENS = (
    "fda approved age",
    "fda labelled age",
    "fda label",
    "per label",
    "as per fda",
    "per prescribing information",
    "per package insert",
)


def is_deferred_to_label(age_value: str | None) -> bool:
    """True when the extracted Age value defers to the FDA label rather than
    naming a numeric threshold. These are the cases where we should substitute
    in the table value."""
    if not age_value:
        return False
    s = str(age_value).strip().lower()
    return any(tok in s for tok in _DEFER_TOKENS)


if __name__ == "__main__":
    for b in sorted(FDA_MIN_AGE):
        print(f"  {b:<14s}  {FDA_MIN_AGE[b]}")
