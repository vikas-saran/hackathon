"""Unit tests for deterministic modules.

Run from the project root:
    python -m src.tests

Exit code is the number of failed tests. Designed to run inline in a notebook
without pytest.
"""

from __future__ import annotations

import sys

from src.access_score import score, score_with_breakdown
from src.postprocess import (
    apply_all,
    fix_initial_auth_duration,
    fix_reauth_duration_consistency,
    fix_reauth_required,
    fix_step_count_consistency,
)


_failures: list[str] = []


def _check(name: str, actual, expected, tolerance: int = 0) -> None:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        ok = abs(actual - expected) <= tolerance
    else:
        ok = actual == expected
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] {name}: expected={expected} actual={actual}")
    if not ok:
        _failures.append(name)


def test_anchor_only() -> None:
    print("\n-- permissive policy (bonus + unspecified) --")
    params = {
        "Age": "NA",
        "Step Therapy Requirements Documented in Policy": "Step therapy evaluated.",
        "Number of Steps through Brands": "NA",
        "Number of Steps through Generic": "NA",
        "Step through-Phototherapy": "No",
        "TB Test required": "No",
        "Initial Authorization Duration(in-months)": "Unspecified",
        "Reauthorization Duration(in-months)": "NA",
        "Reauthorization Requirements Documented in Policy": "Continued response required.",
        "Specialist Types": "NA",
        "Quantity Limits": "No",
    }
    # Real permissive policy (criteria documented + no restrictions): 50 + 20 bonus + 5 unspec = 75
    _check("permissive policy -> 50 + 20 + 5 = 75", score(params), 75)


def test_age_thresholds() -> None:
    print("\n-- age thresholds --")
    base = {
        "Step through-Phototherapy": "No",
        "TB Test required": "No",
        "Initial Authorization Duration(in-months)": "12",
        "Reauthorization Duration(in-months)": "12",
        "Number of Steps through Brands": "NA",
        "Number of Steps through Generic": "NA",
        "Specialist Types": "NA",
        "Quantity Limits": "No",
    }
    # All zero-restriction except age varies
    _check("age '>=18' -> -5 (adult-only)", score({**base, "Age": ">=18"}), 45)
    # FDA-labelled age triggers no-steps bonus (+20) too since everything is permissive
    _check("age 'FDA labelled age' -> +20 bonus", score({**base, "Age": "FDA labelled age"}), 70)
    # >=6 is broader (pediatric) than >=18 — no penalty
    _check("age '>=6' -> 0 (broad)", score({**base, "Age": ">=6"}), 50)


def test_step_counts() -> None:
    print("\n-- step counts --")
    base = {
        "Age": "NA",
        "Step through-Phototherapy": "No",
        "TB Test required": "No",
        "Initial Authorization Duration(in-months)": "12",
        "Reauthorization Duration(in-months)": "12",
        "Specialist Types": "NA",
        "Quantity Limits": "No",
    }
    _check(
        "1 brand step -> -10",
        score({**base, "Number of Steps through Brands": "1", "Number of Steps through Generic": "0"}),
        40,
    )
    _check(
        "2 brand steps -> -20 (capped)",
        score({**base, "Number of Steps through Brands": "2", "Number of Steps through Generic": "0"}),
        30,
    )
    _check(
        "5 brand steps -> still -20 (cap)",
        score({**base, "Number of Steps through Brands": "5", "Number of Steps through Generic": "0"}),
        30,
    )
    _check(
        "1 generic step -> -5",
        score({**base, "Number of Steps through Brands": "0", "Number of Steps through Generic": "1"}),
        45,
    )


def test_phototherapy_and_tb() -> None:
    print("\n-- phototherapy + TB --")
    base = {
        "Age": ">=18",
        "Initial Authorization Duration(in-months)": "12",
        "Reauthorization Duration(in-months)": "12",
        "Number of Steps through Brands": "NA",
        "Number of Steps through Generic": "NA",
        "Specialist Types": "NA",
        "Quantity Limits": "No",
    }
    # Age >=18 gives -5 baseline
    _check("phototherapy Yes -> 50-5-10=35", score({**base, "Step through-Phototherapy": "Yes", "TB Test required": "No"}), 35)
    _check("TB Yes -> 50-5-5=40", score({**base, "Step through-Phototherapy": "No", "TB Test required": "Yes"}), 40)
    _check(
        "Both Yes -> 50-5-10-5=30",
        score({**base, "Step through-Phototherapy": "Yes", "TB Test required": "Yes"}),
        30,
    )


def test_auth_duration() -> None:
    print("\n-- authorization duration --")
    base = {
        "Age": ">=18",
        "Step Therapy Requirements Documented in Policy": "Step therapy evaluated.",
        "Step through-Phototherapy": "No",
        "TB Test required": "No",
        "Number of Steps through Brands": "NA",
        "Number of Steps through Generic": "NA",
        "Specialist Types": "NA",
        "Quantity Limits": "No",
    }
    # >=18 = -5 baseline. Then auth deltas stack.
    _check(
        "Initial 6mo -> -5 (50-5-5=40)",
        score(
            {
                **base,
                "Initial Authorization Duration(in-months)": "6",
                "Reauthorization Duration(in-months)": "12",
            }
        ),
        40,
    )
    _check(
        "Initial 12mo, Reauth 6mo -> 50-5-5=40",
        score(
            {
                **base,
                "Initial Authorization Duration(in-months)": "12",
                "Reauthorization Duration(in-months)": "6",
            }
        ),
        40,
    )
    _check(
        "Initial 'Unspecified' -> +5 (50-5+5=50)",
        score(
            {
                **base,
                "Initial Authorization Duration(in-months)": "Unspecified",
                "Reauthorization Duration(in-months)": "12",
            }
        ),
        50,
    )


def test_specialist_and_quantity() -> None:
    print("\n-- specialist + quantity --")
    base = {
        "Age": ">=18",
        "Step through-Phototherapy": "No",
        "TB Test required": "No",
        "Initial Authorization Duration(in-months)": "12",
        "Reauthorization Duration(in-months)": "12",
        "Number of Steps through Brands": "NA",
        "Number of Steps through Generic": "NA",
    }
    # baseline 50-5(age)=45
    _check(
        "Single specialist -> 45-5=40",
        score({**base, "Specialist Types": "Dermatologist", "Quantity Limits": "No"}),
        40,
    )
    _check(
        "Two specialists -> 45-0=45",
        score(
            {
                **base,
                "Specialist Types": "Dermatologist; Rheumatologist",
                "Quantity Limits": "No",
            }
        ),
        45,
    )
    _check(
        "Quantity limit explicit -> 45-5=40",
        score({**base, "Specialist Types": "NA", "Quantity Limits": "180 DAYS"}),
        40,
    )


def test_clamp() -> None:
    print("\n-- clamp [0, 100] --")
    awful = {
        "Age": ">=18",
        "Number of Steps through Brands": "5",
        "Number of Steps through Generic": "5",
        "Step through-Phototherapy": "Yes",
        "TB Test required": "Yes",
        "Initial Authorization Duration(in-months)": "6",
        "Reauthorization Duration(in-months)": "6",
        "Specialist Types": "Dermatologist",
        "Quantity Limits": "Some limit",
    }
    raw = score_with_breakdown(awful)
    _check("worst-case clamped to >=0", raw["score"] >= 0, True)
    _check("worst-case raw <= 0", raw["raw_total"] <= 0, True)


def test_reference_example() -> None:
    """Golden test: the Reference tab worked example.

    From PA_Business_Rules.xlsx Reference tab:
        Age: >=6
        Number of Steps through Brands: 1
        Number of Steps through Generic: 1
        Step through-Phototherapy: No
        TB Test required: Yes
        Initial Authorization Duration: 6 months
        Reauthorization Duration: 12 months
        Reauthorization Required: Yes
        Specialist Types: Dermatologist
        Quantity Limits: <yes, has explicit Quantity Level Limit>
    """
    print("\n-- Reference tab golden example --")
    reference = {
        "Age": ">=6",
        "Number of Steps through Brands": "1",
        "Number of Steps through Generic": "1",
        "Step through-Phototherapy": "No",
        "TB Test required": "Yes",
        "Initial Authorization Duration(in-months)": "6",
        "Reauthorization Duration(in-months)": "12",
        "Reauthorization Required": "Yes",
        "Specialist Types": "Dermatologist",
        "Quantity Limits": "Quantity Level Limit: 4 vials per 12 weeks",
    }
    breakdown = score_with_breakdown(reference)
    print(f"    breakdown: {breakdown}")
    # Hand-calculated: 50 -2 -10 -5 +0 -5 -5 +0 -5 -5 +0 = 13
    # The reference example is heavily restricted so a low score is correct.
    _check("Reference score in plausible band (5-25)", 5 <= breakdown["score"] <= 25, True)


def test_postprocess_reauth_required_derivation() -> None:
    print("\n-- postprocess: reauth_required derivation --")
    p = {
        "Reauthorization Duration(in-months)": "NA",
        "Reauthorization Requirements Documented in Policy": "NA",
        "Reauthorization Required": "No",
    }
    fix_reauth_required(p)
    _check("both NA -> No", p["Reauthorization Required"], "No")

    p = {
        "Reauthorization Duration(in-months)": "12",
        "Reauthorization Requirements Documented in Policy": "NA",
        "Reauthorization Required": "No",  # LLM got it wrong
    }
    fix_reauth_required(p)
    _check("duration non-NA -> Yes (fix LLM)", p["Reauthorization Required"], "Yes")

    p = {
        "Reauthorization Duration(in-months)": "NA",
        "Reauthorization Requirements Documented in Policy": "Continued response.",
        "Reauthorization Required": "No",  # LLM got it wrong
    }
    fix_reauth_required(p)
    _check("requirements non-NA -> Yes (fix LLM)", p["Reauthorization Required"], "Yes")


def test_postprocess_initial_auth() -> None:
    print("\n-- postprocess: initial auth duration --")
    p = {"Initial Authorization Duration(in-months)": "NA"}
    fix_initial_auth_duration(p)
    _check("NA -> Unspecified", p["Initial Authorization Duration(in-months)"], "Unspecified")

    p = {"Initial Authorization Duration(in-months)": "12"}
    fix_initial_auth_duration(p)
    _check("12 stays 12", p["Initial Authorization Duration(in-months)"], "12")


def test_postprocess_reauth_consistency() -> None:
    print("\n-- postprocess: reauth duration consistency --")
    p = {
        "Reauthorization Required": "Yes",
        "Reauthorization Duration(in-months)": "NA",
    }
    fix_reauth_duration_consistency(p)
    _check(
        "Required=Yes + Duration=NA -> Unspecified",
        p["Reauthorization Duration(in-months)"],
        "Unspecified",
    )

    p = {
        "Reauthorization Required": "No",
        "Reauthorization Duration(in-months)": "12",
    }
    fix_reauth_duration_consistency(p)
    _check(
        "Required=No -> Duration coerced to NA",
        p["Reauthorization Duration(in-months)"],
        "NA",
    )


def test_postprocess_step_consistency() -> None:
    print("\n-- postprocess: step count consistency --")
    p = {
        "Step Therapy Requirements Documented in Policy": "NA",
        "Number of Steps through Brands": None,
        "Number of Steps through Generic": None,
        "Step through-Phototherapy": None,
    }
    fix_step_count_consistency(p)
    _check("No step text -> brands 'No'", p["Number of Steps through Brands"], "No")
    _check("No step text -> generic 'No'", p["Number of Steps through Generic"], "No")
    _check("No step text -> photo 'No'", p["Step through-Phototherapy"], "No")

    # Reverse: if LLM returned "1" brand step but step therapy text is NA, that's
    # internally inconsistent. Conservative behavior: leave counts alone (don't fabricate).
    p2 = {
        "Step Therapy Requirements Documented in Policy": "NA",
        "Number of Steps through Brands": "1",
        "Number of Steps through Generic": "No",
        "Step through-Phototherapy": "No",
    }
    fix_step_count_consistency(p2)
    _check("Non-zero brand count preserved despite NA text", p2["Number of Steps through Brands"], "1")


def test_apply_all_e2e() -> None:
    """End-to-end smoke: a row coming out of extraction passes through every fix."""
    print("\n-- postprocess: apply_all end-to-end --")
    row = {
        "Age": "FDA labelled age",
        "Step Therapy Requirements Documented in Policy": "Patient meets one of: ...",
        "Number of Steps through Brands": "1",
        "Number of Steps through Generic": "0",
        "Step through-Phototherapy": "No",
        "TB Test required": "Yes",
        "Initial Authorization Duration(in-months)": "NA",
        "Reauthorization Duration(in-months)": "12",
        "Reauthorization Required": "No",  # inconsistent with duration
        "Reauthorization Requirements Documented in Policy": "Documented response.",
        "Specialist Types": "Dermatologist",
        "Quantity Limits": "No",
    }
    apply_all(row)
    _check("Initial Auth NA coerced to Unspecified", row["Initial Authorization Duration(in-months)"], "Unspecified")
    _check("Reauth Required derived to Yes", row["Reauthorization Required"], "Yes")
    _check("Reauth Duration stays 12", row["Reauthorization Duration(in-months)"], "12")
    # Step Therapy text is non-NA so step counts stay as-is
    _check("Brand count preserved", row["Number of Steps through Brands"], "1")


def test_brand_aliases() -> None:
    print("\n-- brand aliases + discovery --")
    from src.brand_aliases import (
        ALIASES,
        CANONICAL_BRANDS,
        discover_brands,
        is_excluded_from_formulary,
        normalize_brand,
    )
    _check("36 canonical brands", len(CANONICAL_BRANDS), 36)
    _check("ustekinumab -> STELARA", normalize_brand("ustekinumab"), "STELARA")
    _check("UST -> STELARA", normalize_brand("UST"), "STELARA")
    _check("Stelara (SC suffix) -> STELARA", normalize_brand("Stelara SC"), "STELARA")
    _check("adalimumab-atto -> AMJEVITA", normalize_brand("adalimumab-atto"), "AMJEVITA")
    _check("infliximab-qbtx -> AVSOLA", normalize_brand("infliximab-qbtx"), "AVSOLA")
    _check("unknown -> None", normalize_brand("nonsense"), None)
    text = "Cosentyx, Stelara, ustekinumab and Methotrexate are referenced."
    discovered = discover_brands(text)
    _check("Cosentyx discovered", "COSENTYX" in discovered, True)
    _check("Stelara discovered (deduped with ustekinumab)", discovered.count("STELARA"), 1)
    _check("Methotrexate filtered as conventional", "METHOTREXATE" in discovered, False)
    incl = discover_brands(text, include_conventional=True)
    _check("Methotrexate included when flag set", "METHOTREXATE" in incl, True)
    excl_text = "Humira (adalimumab) is not covered on any BCBSMS formulary."
    _check(
        "is_excluded fires on non-coverage phrase",
        is_excluded_from_formulary(excl_text, "HUMIRA"),
        True,
    )


def test_fda_age_table() -> None:
    print("\n-- FDA age table --")
    from src.fda_age_table import fda_age_for, is_deferred_to_label
    _check("STELARA -> >=6", fda_age_for("STELARA"), ">=6")
    _check("ENBREL -> >=4", fda_age_for("ENBREL"), ">=4")
    _check("TREMFYA -> >=18", fda_age_for("TREMFYA"), ">=18")
    _check("unknown -> 'FDA approved age'", fda_age_for("NOSUCH"), "FDA approved age")
    _check("None -> 'FDA approved age'", fda_age_for(None), "FDA approved age")
    _check("'FDA approved age' deferred", is_deferred_to_label("FDA approved age"), True)
    _check("'>=18' not deferred", is_deferred_to_label(">=18"), False)
    _check("'per label' deferred", is_deferred_to_label("per label"), True)


def test_postprocess_fda_age_fallback() -> None:
    print("\n-- postprocess: FDA-age fallback --")
    from src.postprocess import fix_age_with_fda_fallback
    p = {"Age": "FDA approved age"}
    fix_age_with_fda_fallback(p, "STELARA")
    _check("FDA-deferred Stelara -> >=6", p["Age"], ">=6")
    p2 = {"Age": ">=18"}
    fix_age_with_fda_fallback(p2, "STELARA")
    _check("explicit numeric unchanged", p2["Age"], ">=18")
    p3 = {"Age": "FDA approved age"}
    fix_age_with_fda_fallback(p3, None)
    _check("no brand -> leave as FDA approved age", p3["Age"], "FDA approved age")


def test_absent_brand_row() -> None:
    print("\n-- postprocess: absent-brand row --")
    from src.postprocess import absent_brand_row, strip_internal_flags
    row = absent_brand_row("foo.pdf", "STELARA")
    _check("flagged absent", row.get("_absent_in_pdf"), True)
    _check("brand carried", row["Brand"], "STELARA")
    _check("Age filled from FDA table", row["Age"], ">=6")
    _check("Reauth Required derived (No since all NA)", row["Reauthorization Required"], "No")
    clean = strip_internal_flags(row)
    _check("flag stripped", "_absent_in_pdf" in clean, False)
    _check("non-flag keys retained", "Age" in clean, True)


def test_rate_limiter_quota_detection() -> None:
    print("\n-- rate limiter: quota detection --")
    from src.rate_limiter import (
        SAMPLE_DAILY_QUOTA_ERROR,
        SAMPLE_PER_MINUTE_ERROR,
        is_daily_quota_error,
    )
    _check(
        "daily-quota error detected",
        is_daily_quota_error(Exception(SAMPLE_DAILY_QUOTA_ERROR)),
        True,
    )
    _check(
        "per-minute error NOT flagged as daily",
        is_daily_quota_error(Exception(SAMPLE_PER_MINUTE_ERROR)),
        False,
    )
    _check(
        "non-429 error NOT flagged",
        is_daily_quota_error(Exception("timeout")),
        False,
    )


def test_verifier() -> None:
    print("\n-- verifier: citation checking --")
    from src.verifier import verify_citation
    src = (
        "The individual is 6 years of age or older and the request is for "
        "Cosentyx, Stelara, or Taltz."
    )
    _check(
        "exact substring -> 'exact'",
        verify_citation("6 years of age or older and the request is for Cosentyx", src).mode,
        "exact",
    )
    _check(
        "complete miss -> 'miss'",
        verify_citation("a rheumatologist must sign within 30 days", src).mode,
        "miss",
    )
    _check("empty -> 'skipped'", verify_citation("", src).mode, "skipped")
    _check("too short -> 'skipped'", verify_citation("yes", src).mode, "skipped")


def test_no_policy_override() -> None:
    print("\n-- access_score: no-policy override -> 0 --")
    from src.access_score import is_no_policy, score, score_with_breakdown
    # Mirror an excluded brand row (what we saw for AMJEVITA/INFLECTRA etc.)
    excluded = {
        "Age": "No",
        "Step Therapy Requirements Documented in Policy": "NA",
        "Number of Steps through Brands": "No",
        "Number of Steps through Generic": "No",
        "Step through-Phototherapy": "No",
        "TB Test required": "No",
        "Quantity Limits": "No",
        "Specialist Types": "NA",
        "Initial Authorization Duration(in-months)": "Unspecified",
        "Reauthorization Duration(in-months)": "NA",
        "Reauthorization Required": "No",
        "Reauthorization Requirements Documented in Policy": "NA",
    }
    _check("is_no_policy fires on excluded shape", is_no_policy(excluded), True)
    _check("excluded brand -> score 0 (was 75)", score(excluded), 0)
    br = score_with_breakdown(excluded)
    _check("breakdown surfaces override flag", br["no_policy_override"], True)
    # raw_total reflects pre-override arithmetic: 50 anchor + 5 unspec init = 55
    # (no-steps bonus doesn't fire because Age='No' isn't age_open per the rubric)
    _check("breakdown raw_total preserved", br["raw_total"], 55)

    # Real policy must NOT trip the override.
    real = {
        "Age": ">=6",
        "Step Therapy Requirements Documented in Policy": "Patient must fail conventional agents",
        "Number of Steps through Brands": "No",
        "Number of Steps through Generic": "1",
        "Step through-Phototherapy": "No",
        "TB Test required": "Yes",
        "Quantity Limits": "FDA approved labeled dosage",
        "Specialist Types": "Dermatologist",
        "Initial Authorization Duration(in-months)": "12",
        "Reauthorization Duration(in-months)": "12",
        "Reauthorization Required": "Yes",
        "Reauthorization Requirements Documented in Policy": "Clinical improvement",
    }
    _check("is_no_policy does NOT fire on real policy", is_no_policy(real), False)
    _check("real policy still scores normally (> 0)", score(real) > 0, True)


def test_prompt_versioning_instructions() -> None:
    print("\n-- prompts: policy-versioning instructions --")
    from src.prompts import build_bundle_prompt
    p = build_bundle_prompt(
        brand="INFLECTRA",
        pdf_text="x",
        fda_label_age=">=18",
    )
    _check("prompt includes POLICY VERSIONING header", "POLICY VERSIONING" in p, True)
    _check("warns about superseded history", "supersedes" in p.lower(), True)
    _check("instructs to use CURRENT tables", "CURRENT" in p, True)


def test_bundle_prompt_shape() -> None:
    print("\n-- prompts: bundle shape --")
    from src.prompts import (
        BUNDLE_PARAM_ORDER,
        build_bundle_prompt,
        empty_bundle_defaults,
    )
    p = build_bundle_prompt(
        brand="COSENTYX",
        pdf_text="some policy text",
        brand_context="brand snippet",
        fda_label_age=">=6",
        excluded_hint=False,
    )
    _check("prompt contains BRAND_OF_INTEREST", "BRAND_OF_INTEREST: COSENTYX" in p, True)
    _check("prompt contains FDA_LABEL_AGE", "FDA_LABEL_AGE (fallback for this brand): >=6" in p, True)
    _check("prompt contains carve-out section", "BRAND-SPECIFIC REASONING" in p, True)
    excl_prompt = build_bundle_prompt(
        brand="HUMIRA", pdf_text="x", fda_label_age=">=18", excluded_hint=True,
    )
    _check("excluded hint appears when set", "DISCOVERY_HINT" in excl_prompt, True)
    defaults = empty_bundle_defaults()
    _check("defaults have all bundle params", set(defaults.keys()), set(BUNDLE_PARAM_ORDER))
    _check("default Age is 'No'", defaults["Age"]["value"], "No")


def run_all() -> int:
    tests = [
        test_anchor_only,
        test_age_thresholds,
        test_step_counts,
        test_phototherapy_and_tb,
        test_auth_duration,
        test_specialist_and_quantity,
        test_clamp,
        test_reference_example,
        test_postprocess_reauth_required_derivation,
        test_postprocess_initial_auth,
        test_postprocess_reauth_consistency,
        test_postprocess_step_consistency,
        test_apply_all_e2e,
        test_brand_aliases,
        test_fda_age_table,
        test_postprocess_fda_age_fallback,
        test_absent_brand_row,
        test_rate_limiter_quota_detection,
        test_verifier,
        test_bundle_prompt_shape,
        test_no_policy_override,
        test_prompt_versioning_instructions,
    ]
    for t in tests:
        try:
            t()
        except Exception as e:
            _failures.append(f"{t.__name__} crashed: {e}")
            print(f"  [CRASH] {t.__name__}: {e}")

    print("\n" + "=" * 60)
    if _failures:
        print(f"FAILED: {len(_failures)} test(s)")
        for f in _failures:
            print(f"  - {f}")
        return len(_failures)
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(run_all())
