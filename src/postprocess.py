"""Deterministic post-processing — enforce cross-parameter business rules.

These rules are stated in the Business Rules tab and apply regardless of what
the LLM extracted. They correct internally inconsistent extractions.
"""

from __future__ import annotations

from typing import Any

from src.fda_age_table import fda_age_for, is_deferred_to_label
from src.prompts import PARAMS, SUBMISSION_COLUMNS


def _is_na(value: Any) -> bool:
    """Strict NA check — does NOT treat 'No' as NA. Use _is_zero for that."""
    if value is None:
        return True
    s = str(value).strip().lower()
    return s in ("", "na", "n/a", "none", "null", "nan")


def _is_zero(value: Any) -> bool:
    """For numeric/count fields, 'No' is the canonical zero value (per labeled data)."""
    if _is_na(value):
        return True
    s = str(value).strip().lower()
    return s == "no"


def _yes(value: Any) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() == "yes"


def fix_reauth_required(params: dict[str, Any]) -> dict[str, Any]:
    """Business rule: Reauthorization Required = 'Yes' iff Duration OR Requirements is non-NA."""
    duration = params.get("Reauthorization Duration(in-months)")
    requirements = params.get("Reauthorization Requirements Documented in Policy")
    derived = "Yes" if (not _is_na(duration)) or (not _is_na(requirements)) else "No"
    params["Reauthorization Required"] = derived
    return params


def fix_initial_auth_duration(params: dict[str, Any]) -> dict[str, Any]:
    """Business rule: if PA indication for PsO is Yes, Initial Auth Duration must be
    {duration | 'Unspecified'}.

    The submission template doesn't carry a PA-indication column, so for every
    output row we assume PsO is in scope (problem statement scopes the hackathon
    to PsO). If the extractor returned NA, coerce to 'Unspecified'.
    """
    val = params.get("Initial Authorization Duration(in-months)")
    if _is_na(val):
        params["Initial Authorization Duration(in-months)"] = "Unspecified"
    return params


def fix_reauth_duration_consistency(params: dict[str, Any]) -> dict[str, Any]:
    """Business rule: if Reauthorization Required is 'Yes' and Duration is NA,
    coerce duration to 'Unspecified'. Conversely, if Reauth Required is 'No',
    Duration should be 'NA'."""
    required = _yes(params.get("Reauthorization Required"))
    duration = params.get("Reauthorization Duration(in-months)")
    if required and _is_na(duration):
        params["Reauthorization Duration(in-months)"] = "Unspecified"
    elif not required:
        params["Reauthorization Duration(in-months)"] = "NA"
    return params


def fix_step_count_consistency(params: dict[str, Any]) -> dict[str, Any]:
    """If Step Therapy Requirements is 'NA' (no steps documented), step counts
    should be 'No' (the canonical zero per labeled-data schema). We only coerce
    in the safe direction; we never fabricate non-zero counts.
    """
    if _is_na(params.get("Step Therapy Requirements Documented in Policy")):
        if _is_zero(params.get("Number of Steps through Brands")):
            params["Number of Steps through Brands"] = "No"
        if _is_zero(params.get("Number of Steps through Generic")):
            params["Number of Steps through Generic"] = "No"
        if _is_na(params.get("Step through-Phototherapy")):
            params["Step through-Phototherapy"] = "No"
    return params


def fix_age_with_fda_fallback(params: dict[str, Any], brand: str | None) -> dict[str, Any]:
    """If Age defers to FDA label (e.g. 'FDA approved age') and we know the
    brand's FDA-labelled minimum age, substitute it. Leaves explicit numeric
    thresholds (>=6, >=18) unchanged.
    """
    val = params.get("Age")
    if is_deferred_to_label(val):
        params["Age"] = fda_age_for(brand)
    return params


def apply_all(params: dict[str, Any], *, brand: str | None = None) -> dict[str, Any]:
    """Apply every business-rule fix. Order matters: reauth-required is derived
    BEFORE we use it to coerce reauth-duration.

    Pass `brand` to enable the FDA-age fallback substitution.
    """
    fix_initial_auth_duration(params)
    fix_reauth_required(params)
    fix_reauth_duration_consistency(params)
    fix_step_count_consistency(params)
    if brand:
        fix_age_with_fda_fallback(params, brand)
    return params


def absent_brand_row(filename: str, brand: str) -> dict[str, Any]:
    """Build an all-default row for a brand that the Submissions tab requests
    but discovery did not find in the PDF. The row is internally flagged via
    '_absent_in_pdf' (caller can strip before writing CSV).

    Age is initialized from the FDA-label table (not the generic 'No' default),
    since absent-in-PDF means we have no payer-specific info and the FDA label
    is the most informative neutral fallback.
    """
    row: dict[str, Any] = {"Filename": filename, "Brand": brand}
    for name, spec in PARAMS.items():
        row[name] = spec.default
    row["Age"] = fda_age_for(brand)
    fix_reauth_required(row)
    row["_absent_in_pdf"] = True
    return row


def strip_internal_flags(row: dict[str, Any]) -> dict[str, Any]:
    """Drop keys not in the submission schema (anything starting with '_')."""
    return {k: v for k, v in row.items() if not k.startswith("_")}
