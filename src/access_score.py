"""Access Score rubric (0-100).

Deterministic rule-based scoring over the 12 extracted PA-policy parameters.

Anchors (from problem statement):
    0   = no access
    25  = restricted access against FDA guidelines
    50  = parity with FDA label
    75  = preferred than FDA label
    100 = best possible / no restrictions

We anchor at 50 (FDA parity) and adjust based on how restrictive the policy is.
Rule weights are seeded from the worked Reference example and tunable against
the Additional Extracted Data labeled set.

This module has NO LLM dependency. Pure functions, fully testable.
"""

from __future__ import annotations

import re
from typing import Any

ANCHOR = 50


def _normalize(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _is_na(value: Any) -> bool:
    s = _normalize(value).lower()
    return s in ("", "na", "n/a", "none", "null", "unspecified", "no")


def _parse_int_or_none(value: Any) -> int | None:
    """Pull an int out of strings like '12', '>=18', '>=3', '<=3', '>10'."""
    s = _normalize(value)
    if not s:
        return None
    m = re.search(r"\d+", s)
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def _age_score_delta(age: Any) -> int:
    s = _normalize(age).lower()
    if _is_na(s):
        return 0
    if "fda" in s:
        return 0
    n = _parse_int_or_none(age)
    if n is None:
        return 0
    # Higher minimum age = more restrictive = bigger penalty.
    # Lower minimum age (broader pediatric eligibility) = less restrictive = 0.
    if n >= 18:
        return -5
    return 0


def _steps_brands_delta(value: Any) -> int:
    n = _parse_int_or_none(value)
    if n is None or n <= 0:
        return 0
    return max(-20, -10 * n)


def _steps_generic_delta(value: Any) -> int:
    n = _parse_int_or_none(value)
    if n is None or n <= 0:
        return 0
    return max(-15, -5 * n)


def _yes(value: Any) -> bool:
    return _normalize(value).lower() == "yes"


def _no(value: Any) -> bool:
    return _normalize(value).lower() == "no"


def _phototherapy_delta(value: Any) -> int:
    return -10 if _yes(value) else 0


def _tb_test_delta(value: Any) -> int:
    return -5 if _yes(value) else 0


def _initial_auth_delta(value: Any) -> int:
    """Reward explicit 'Unspecified' (open-ended). Missing data is neutral."""
    s = _normalize(value).lower()
    if not s:
        return 0  # missing key — no signal
    if "unspecified" in s:
        return 5
    if _is_na(s):
        return 0
    n = _parse_int_or_none(value)
    if n is None:
        return 0
    if n < 12:
        return -5
    return 0


def _reauth_duration_delta(value: Any) -> int:
    s = _normalize(value).lower()
    if "unspecified" in s or _is_na(s):
        return 0
    n = _parse_int_or_none(value)
    if n is None:
        return 0
    if n < 12:
        return -5
    return 0


def _specialist_delta(value: Any) -> int:
    s = _normalize(value)
    if _is_na(s):
        return 0
    parts = [p.strip() for p in re.split(r"[;,/]", s) if p.strip()]
    if len(parts) == 1:
        return -5
    return 0


def _quantity_limit_delta(value: Any) -> int:
    s = _normalize(value).lower()
    if _is_na(s):
        return 0
    if "no" == s:
        return 0
    return -5


def _no_steps_bonus(params: dict[str, Any]) -> int:
    """Award the 'no restrictions' bonus only when the policy EXPLICITLY allows it.

    Triggers only when:
      - Brands and Generic step columns are explicitly populated AND mean zero
      - Phototherapy is explicitly 'No'
      - Age is explicitly 'FDA labelled age' or 'NA'
    Missing keys don't count — that's no signal, not approval.
    """
    required_keys = (
        "Number of Steps through Brands",
        "Number of Steps through Generic",
        "Step through-Phototherapy",
        "Age",
    )
    if not all(k in params and _normalize(params.get(k)) for k in required_keys):
        return 0

    brands_s = _normalize(params.get("Number of Steps through Brands")).lower()
    generic_s = _normalize(params.get("Number of Steps through Generic")).lower()
    brands_n = _parse_int_or_none(brands_s)
    generic_n = _parse_int_or_none(generic_s)
    brands_zero = brands_s in ("na", "no") or brands_n == 0
    generic_zero = generic_s in ("na", "no") or generic_n == 0
    photo_no = _no(params.get("Step through-Phototherapy"))
    age_open = "fda" in _normalize(params.get("Age")).lower() or _normalize(
        params.get("Age")
    ).lower() == "na"

    if brands_zero and generic_zero and photo_no and age_open:
        return 20
    return 0


def is_no_policy(params: dict[str, Any]) -> bool:
    """True when the extracted row has no payer policy criteria for the brand.

    Signature: Step Therapy text is NA/empty AND Reauthorization Requirements
    text is NA/empty AND no specialist restriction AND no TB requirement AND
    no quantity limit AND step counts are zero AND reauth-required is No.
    Initial auth being 'Unspecified' or 'NA' is also required (any explicit
    duration means there IS a policy).

    This is the signature of either an excluded brand (e.g. on a non-formulary
    list) or a brand that the PDF doesn't actually cover for PsO. In both
    cases the score rubric would otherwise overshoot to ~75 ("nothing restricts
    access") when the truth is the opposite — no payer access is granted.
    """
    step_text = _normalize(params.get("Step Therapy Requirements Documented in Policy"))
    reauth_text = _normalize(
        params.get("Reauthorization Requirements Documented in Policy")
    )
    specialist = _normalize(params.get("Specialist Types"))
    initial = _normalize(params.get("Initial Authorization Duration(in-months)")).lower()
    tb = _normalize(params.get("TB Test required"))
    quantity = _normalize(params.get("Quantity Limits"))
    reauth_required = _normalize(params.get("Reauthorization Required"))
    brands_n = _parse_int_or_none(params.get("Number of Steps through Brands"))
    generic_n = _parse_int_or_none(params.get("Number of Steps through Generic"))
    photo = _normalize(params.get("Step through-Phototherapy"))

    return (
        _is_na(step_text)
        and _is_na(reauth_text)
        and _is_na(specialist)
        and (initial == "" or "unspecified" in initial or _is_na(initial))
        and (_is_na(tb) or tb.lower() == "no")
        and (_is_na(quantity) or quantity.lower() == "no")
        and (_is_na(reauth_required) or reauth_required.lower() == "no")
        and (brands_n is None or brands_n == 0)
        and (generic_n is None or generic_n == 0)
        and (_is_na(photo) or photo.lower() == "no")
    )


def score(params: dict[str, Any]) -> int:
    """Compute the Access Score (0-100) from a dict of extracted parameters.

    Expected keys (case-sensitive, matching the Submissions tab column names):
        Age
        Step Therapy Requirements Documented in Policy   (informational, not scored directly)
        Number of Steps through Brands
        Number of Steps through Generic
        Step through-Phototherapy
        TB Test required
        Initial Authorization Duration(in-months)
        Reauthorization Duration(in-months)
        Reauthorization Required                          (informational; derived)
        Reauthorization Requirements Documented in Policy (informational)
        Specialist Types
        Quantity Limits

    Missing keys are treated as NA. Returns an integer in [0, 100].

    Special case: if the row has no payer policy criteria at all (excluded
    brand or absent-from-PDF), the score is 0 — "no payer access" rather than
    "no restrictions = great access."
    """
    if is_no_policy(params):
        return 0
    s = ANCHOR
    s += _age_score_delta(params.get("Age"))
    s += _steps_brands_delta(params.get("Number of Steps through Brands"))
    s += _steps_generic_delta(params.get("Number of Steps through Generic"))
    s += _phototherapy_delta(params.get("Step through-Phototherapy"))
    s += _tb_test_delta(params.get("TB Test required"))
    s += _initial_auth_delta(params.get("Initial Authorization Duration(in-months)"))
    s += _reauth_duration_delta(params.get("Reauthorization Duration(in-months)"))
    s += _specialist_delta(params.get("Specialist Types"))
    s += _quantity_limit_delta(params.get("Quantity Limits"))
    s += _no_steps_bonus(params)
    return max(0, min(100, s))


def score_with_breakdown(params: dict[str, Any]) -> dict[str, Any]:
    """Same as score() but returns the per-rule deltas for debugging / audit."""
    no_policy = is_no_policy(params)
    deltas = {
        "anchor": ANCHOR,
        "age": _age_score_delta(params.get("Age")),
        "steps_brands": _steps_brands_delta(
            params.get("Number of Steps through Brands")
        ),
        "steps_generic": _steps_generic_delta(
            params.get("Number of Steps through Generic")
        ),
        "phototherapy": _phototherapy_delta(params.get("Step through-Phototherapy")),
        "tb_test": _tb_test_delta(params.get("TB Test required")),
        "initial_auth": _initial_auth_delta(
            params.get("Initial Authorization Duration(in-months)")
        ),
        "reauth_duration": _reauth_duration_delta(
            params.get("Reauthorization Duration(in-months)")
        ),
        "specialist": _specialist_delta(params.get("Specialist Types")),
        "quantity_limit": _quantity_limit_delta(params.get("Quantity Limits")),
        "no_steps_bonus": _no_steps_bonus(params),
    }
    raw = sum(deltas.values())
    return {
        "score": 0 if no_policy else max(0, min(100, raw)),
        "raw_total": raw,
        "deltas": deltas,
        "no_policy_override": no_policy,
    }
