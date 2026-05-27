"""PARAMS registry + bundled brand-prompt builder.

Each PARAMS entry holds:
    name         : exact submission column name
    definition   : full business-rule definition (verbatim from PA_Business_Rules.xlsx)
    schema_hint  : human-readable allowed-value description
    default      : fallback value when extraction fails twice
    examples     : (text_excerpt, expected_value) pairs for few-shot
    additional_extracted_col : the corresponding column name in the 'Additional Extracted Data' tab
                               (used for calibration; None if no overlap)
    build_prompt : callable(brand, pdf_text) -> prompt string (legacy per-param flow)

The new `build_bundle_prompt(brand, pdf_text, brand_context, ...)` packs all 12
params into one Gemini call and asks for a verbatim `evidence` quote per field,
which the verifier cross-checks against the source text. This is the path the
pipeline now uses (cuts call budget ~12x and improves cross-param consistency).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


def _trim_pdf(text: str, max_chars: int = 120_000) -> str:
    """Cap PDF text so we don't blow Flash's input cap on the 713KB outlier."""
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return text[:half] + "\n\n[... truncated ...]\n\n" + text[-half:]


def _build_prompt(
    *,
    brand: str,
    pdf_text: str,
    param_name: str,
    definition: str,
    schema_hint: str,
    examples: list[tuple[str, Any]],
) -> str:
    parts = [
        "You are extracting a structured value from a U.S. payer Prior Authorization policy.",
        "",
        f"BRAND OF INTEREST: {brand}",
        "",
        f"PARAMETER TO EXTRACT: {param_name}",
        "",
        "BUSINESS-RULE DEFINITION:",
        definition.strip(),
        "",
        f"ALLOWED VALUES: {schema_hint}",
        "",
    ]
    if examples:
        parts.append("FEW-SHOT EXAMPLES:")
        for excerpt, expected in examples[:3]:
            parts.append(f"  Excerpt: {excerpt}")
            parts.append(f"  Value:   {expected!r}")
        parts.append("")
    parts.extend(
        [
            "POLICY DOCUMENT TEXT:",
            "<<<POLICY",
            _trim_pdf(pdf_text),
            "POLICY>>>",
            "",
            "Return ONLY this JSON object, nothing else:",
            '{"value": <your extracted value>}',
            "",
            "Rules:",
            f"- The value must conform to ALLOWED VALUES exactly.",
            f"- Focus on policy language that applies to {brand} for plaque psoriasis (PsO).",
            "- If the policy does not specify, use the appropriate NA/Unspecified/No value per the definition.",
            "- Do NOT invent values. If unsure, use the most conservative NA-equivalent.",
        ]
    )
    return "\n".join(parts)


@dataclass
class ParamSpec:
    name: str
    definition: str
    schema_hint: str
    default: Any
    additional_extracted_col: str | None
    examples: list[tuple[str, Any]] = field(default_factory=list)

    def build_prompt(self, brand: str, pdf_text: str) -> str:
        return _build_prompt(
            brand=brand,
            pdf_text=pdf_text,
            param_name=self.name,
            definition=self.definition,
            schema_hint=self.schema_hint,
            examples=self.examples,
        )


# ----- Definitions (verbatim from PA_Business_Rules.xlsx) -----------------------------

_AGE_DEF = """Indicates whether the policy includes age-based eligibility criteria for the therapy.
This could include minimum or maximum age thresholds (e.g., 'must be >=18 years')
or age-specific subpopulations for which the drug is approved or restricted.

If the policy aligns to FDA-labelled age (i.e., does not specify a numerical threshold),
output 'FDA labelled age' instead of e.g. '>=18'.

If the policy lists requirements for two age groups, the parameter should capture the
youngest one."""

_STEP_THERAPY_DOC_DEF = """All step therapy language from the policy is extracted and included here, covering both
indication/brand-specific steps and any universal criteria (criteria that apply across
all indications mentioned in the policy). Phototherapy language is INCLUDED here if it
appears within step statements, but phototherapy steps are NOT counted toward branded
or generic step totals — they are captured separately. If the policy distinguishes
between moderate-to-severe and severe PsO, only moderate-to-severe criteria are captured."""

_STEPS_BRANDS_DEF = """Count of branded/biologic steps required before the target drug can be approved.
A preferred ustekinumab or adalimumab product counts as a branded step. If a policy
references a drug class (e.g., CAM antagonists) and the target drug belongs to that
class, the class-level step counts as a branded step for that drug.

Final count = union of universal criteria step statements and indication/brand-specific
step statements (joined by AND). From the combined required steps, identify the LEAST
RESTRICTIVE path (if steps appear in an OR statement, take the path with FEWER steps)
and count only the branded/biologic steps along that path. Phototherapy steps are
excluded. If the policy lists separate criteria for moderate-to-severe and severe PsO,
only moderate-to-severe criteria are used. Output 'NA' if no branded steps are required."""

_STEPS_GENERIC_DEF = """Count of non-biologic steps required before the target drug can be approved.
Topical agents count as generic steps. If a parent indication requires a step but does
not name any brand or biologic, it defaults to a generic step. If preferred and
non-preferred products are listed and the selected drug is non-preferred, any universal
criteria requiring steps through preferred alternatives also count — steps that
explicitly mention biologics/targeted drugs count as branded, while steps with no such
specification count as generic. These universal steps are treated as AND statements
with indication/brand-specific steps.

Final count = union of universal criteria step statements and indication/brand-specific
step statements (joined by AND). From the combined required steps, identify the LEAST
RESTRICTIVE path and count only the generic/non-biologic steps. Phototherapy steps
excluded. Moderate-to-severe criteria only. Output 'NA' if no generic steps required."""

_PHOTOTHERAPY_DEF = """Indicates whether the policy requires stepping through phototherapy (including PUVA -
psoralen combined with UVA light exposure) before the target drug can be approved.
Apply the same union logic — combine universal criteria phototherapy language with
indication/brand-specific phototherapy language (joined by AND), then assess:

- 'Yes' = phototherapy is a MANDATORY required step in the combined criteria and is
  NOT in an OR statement
- 'No' = policy does not mention phototherapy as a required step
- 'NA' = policy lists no criteria at all"""

_TB_TEST_DEF = """Indicates whether the policy requires a TB test for the approval of the concerned
product. Output 'Yes' if TB test required, 'No' otherwise."""

_INITIAL_AUTH_DEF = """The time period for which coverage is initially granted upon PA approval. Typically
expressed in months (e.g., 6 or 12). Shorter durations may require more frequent
reauthorization and indicate tighter utilization management.

If PA indication for PsO is 'Yes', initial authorization MUST be either the
authorization duration (e.g., '6', '12') or 'Unspecified'."""

_REAUTH_DURATION_DEF = """The length of time for which reauthorization is granted once the initial approval
period ends. Often expressed in 6- or 12-month intervals; may depend on response to
therapy or updated clinical documentation.

If 'Reauthorization Required' is 'Yes' then this field MUST be either the duration
(e.g., '6', '12') or 'Unspecified'. If reauth is not required, output 'NA'."""

_REAUTH_REQUIRED_DEF = """Indicates whether reassessment and renewed approval is needed after the initial
coverage period expires. If required, physicians must submit updated documentation
to justify continued treatment.

If either Reauthorization Duration OR Reauthorization Requirements Documented in
Policy is non-NA, this column MUST read 'Yes'."""

_REAUTH_REQUIREMENTS_DEF = """Captures whether the policy specifies explicit criteria that must be met for
reauthorization, such as continued clinical benefit, lack of disease progression,
or specific lab values. Output the verbatim policy text describing reauthorization /
continuation criteria. If no such criteria are documented, output 'NA'."""

_SPECIALIST_TYPES_DEF = """Identifies the specific medical specialties that are acceptable for initiating or
managing treatment. For example, some policies restrict use to gastroenterologists,
while others may include rheumatologists, dermatologists, etc.

Output a semicolon-separated list of specialist types (e.g., 'Dermatologist;
Rheumatologist'). If no restriction, output 'NA'."""

_QUANTITY_LIMITS_DEF = """Quantity limits column should ONLY reference what is explicitly stated as a
'quantity limit' in the policy. Do NOT capture if explicitly stated as 'dosage' or
'dosing limit'. Output the verbatim quantity limit text or 'No' if none."""


# ----- The PARAMS registry ------------------------------------------------------------

PARAMS: dict[str, ParamSpec] = {
    "Age": ParamSpec(
        name="Age",
        definition=_AGE_DEF,
        schema_hint=(
            "One of: 'No' (no age restriction documented), "
            "'FDA approved age' (policy defers to FDA label), "
            "or a string like '>=18', '>=6', '>=4'"
        ),
        default="No",
        additional_extracted_col="param_age",
    ),
    "Step Therapy Requirements Documented in Policy": ParamSpec(
        name="Step Therapy Requirements Documented in Policy",
        definition=_STEP_THERAPY_DOC_DEF,
        schema_hint="A string containing the verbatim step-therapy language, or 'NA' if none",
        default="NA",
        additional_extracted_col="param_step_therapy_requirements_documented_in_policy",
    ),
    "Number of Steps through Brands": ParamSpec(
        name="Number of Steps through Brands",
        definition=_STEPS_BRANDS_DEF,
        schema_hint="An integer count as a string ('1', '2', '3', '4', '5') or 'No' if none required",
        default="No",
        additional_extracted_col="param_number_of_steps_through_brands",
    ),
    "Number of Steps through Generic": ParamSpec(
        name="Number of Steps through Generic",
        definition=_STEPS_GENERIC_DEF,
        schema_hint="An integer count as a string ('1', '2', '3', '4') or 'No' if none required",
        default="No",
        additional_extracted_col="param_number_of_steps_through_generic",
    ),
    "Step through-Phototherapy": ParamSpec(
        name="Step through-Phototherapy",
        definition=_PHOTOTHERAPY_DEF,
        schema_hint="One of: 'Yes', 'No'",
        default="No",
        additional_extracted_col="param_step_through_phototherapy",
    ),
    "TB Test required": ParamSpec(
        name="TB Test required",
        definition=_TB_TEST_DEF,
        schema_hint="One of: 'Yes', 'No'",
        default="No",
        additional_extracted_col="param_tb_test_required",
    ),
    "Quantity Limits": ParamSpec(
        name="Quantity Limits",
        definition=_QUANTITY_LIMITS_DEF,
        schema_hint="The verbatim quantity-limit text, or 'No' if no quantity limit, or 'unspecified'",
        default="No",
        additional_extracted_col="param_quantity_limits",
    ),
    "Specialist Types": ParamSpec(
        name="Specialist Types",
        definition=_SPECIALIST_TYPES_DEF,
        schema_hint=(
            "Semicolon-separated specialist names (e.g., 'Dermatologist' or "
            "'Dermatologist; Rheumatologist'), or 'NA' if no restriction"
        ),
        default="NA",
        additional_extracted_col="param_specialist_types",
    ),
    "Initial Authorization Duration(in-months)": ParamSpec(
        name="Initial Authorization Duration(in-months)",
        definition=_INITIAL_AUTH_DEF,
        schema_hint="An integer month count as a string ('3', '6', '12'), or 'Unspecified', or 'NA'",
        default="Unspecified",
        additional_extracted_col="param_initial_authorization_duration",
    ),
    "Reauthorization Duration(in-months)": ParamSpec(
        name="Reauthorization Duration(in-months)",
        definition=_REAUTH_DURATION_DEF,
        schema_hint="An integer month count as a string ('6', '12'), or 'Unspecified', or 'NA'",
        default="NA",
        additional_extracted_col="param_reauthorization_duration",
    ),
    "Reauthorization Required": ParamSpec(
        name="Reauthorization Required",
        definition=_REAUTH_REQUIRED_DEF,
        schema_hint="One of: 'Yes', 'No'",
        default="No",
        additional_extracted_col="param_reauthorization_required",
    ),
    "Reauthorization Requirements Documented in Policy": ParamSpec(
        name="Reauthorization Requirements Documented in Policy",
        definition=_REAUTH_REQUIREMENTS_DEF,
        schema_hint="A verbatim reauthorization-criteria string, or 'NA'",
        default="NA",
        additional_extracted_col="param_reauthorization_requirements_documented_in_policy",
    ),
}


SUBMISSION_COLUMNS = [
    "Filename",
    "Brand",
    "Age",
    "Step Therapy Requirements Documented in Policy",
    "Number of Steps through Brands",
    "Number of Steps through Generic",
    "Step through-Phototherapy",
    "TB Test required",
    "Quantity Limits",
    "Specialist Types",
    "Initial Authorization Duration(in-months)",
    "Reauthorization Duration(in-months)",
    "Reauthorization Required",
    "Reauthorization Requirements Documented in Policy",
    "Access Score",
]


# ----- Bundled brand prompt (current pipeline path) -----------------------------------

# The keys are the exact submission column names so the LLM-returned dict can
# be passed straight through after JSON parse.
BUNDLE_PARAM_ORDER: tuple[str, ...] = (
    "Age",
    "Step Therapy Requirements Documented in Policy",
    "Number of Steps through Brands",
    "Number of Steps through Generic",
    "Step through-Phototherapy",
    "TB Test required",
    "Quantity Limits",
    "Specialist Types",
    "Initial Authorization Duration(in-months)",
    "Reauthorization Duration(in-months)",
    "Reauthorization Required",
    "Reauthorization Requirements Documented in Policy",
)


_CARVE_OUT_NOTES = """
CRITICAL — POLICY VERSIONING (read this first):
- Many policies include a 'POLICY HISTORY' or 'CHANGE LOG' section listing dated
  amendments (e.g. "01/01/2025: Removed Avsola as a covered agent and added Inflectra").
- These history entries describe PAST states. The LATEST dated entry supersedes earlier
  ones. NEVER quote a historical entry as current policy.
- To determine CURRENT coverage, look at: (a) the CURRENT 'Preferred/Non-Preferred'
  table at the top, (b) the CURRENT 'Medical Covered Agents' table, (c) the CURRENT
  'not covered on any [...] Formulary' list, and (d) the LATEST history entry that
  mentions BRAND_OF_INTEREST.
- If a brand appears in both a current coverage table AND in an older history entry
  saying it was 'not medically necessary', the current table wins — the brand IS covered.
- Only mark a brand as not-covered if it appears in the CURRENT non-covered/non-formulary
  list, NOT just in a superseded history note.

CRITICAL — BRAND-SPECIFIC REASONING:
- This policy may cover MULTIPLE products with UNIVERSAL criteria plus per-brand carve-outs.
- For each field, reason: 'what does the policy say for BRAND_OF_INTEREST specifically?'
- If a brand-specific exception exists (e.g. "individual is 6 years of age or older AND
  the request is for Cosentyx, Stelara, or Taltz"), apply it for that brand only.
- For step counts: count steps that apply to BRAND_OF_INTEREST after applying the
  preferred/non-preferred tier rules. Preferred products typically need 0 brand steps;
  Step-2 non-preferred typically need 2; Step-3 typically need 3.
- Class-level step references (e.g. "trial of a TNF inhibitor") count as ONE brand step.
- Phototherapy steps are EXCLUDED from Brands/Generic counts and reported only under
  'Step through-Phototherapy'. Phototherapy in an OR statement is NOT mandatory.
- If BRAND_OF_INTEREST is listed in the CURRENT 'not covered' / 'not medically necessary' /
  'non-formulary' section: output 'NA' for verbatim-text fields, 'No' for count/binary
  fields, and 'NA' for durations. Cite the CURRENT exclusion language as evidence —
  NOT a historical entry. (See POLICY VERSIONING rules above.)
- Each value must be supported by a verbatim 'evidence' quote (8-300 chars) copied
  from the policy text. If you cannot quote support, return the default value and
  set evidence to "" (empty string).
""".strip()


_FIELD_SPEC_LINES: list[str] = []
for _pname in BUNDLE_PARAM_ORDER:
    _spec = PARAMS[_pname]
    _FIELD_SPEC_LINES.append(
        f"- {_pname!r}\n"
        f"    definition: {_spec.definition.strip()[:400]}\n"
        f"    allowed values: {_spec.schema_hint}\n"
        f"    default (use if unspecified): {_spec.default!r}"
    )
_FIELD_SPEC_BLOCK = "\n\n".join(_FIELD_SPEC_LINES)


def _trim_for_bundle(text: str, max_chars: int = 90_000) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return text[:half] + "\n\n[... truncated middle ...]\n\n" + text[-half:]


def build_bundle_prompt(
    *,
    brand: str,
    pdf_text: str,
    brand_context: str = "",
    fda_label_age: str = "FDA approved age",
    excluded_hint: bool = False,
) -> str:
    """Bundle all 12 params into one prompt. Returns a string for Gemini.

    `brand_context` is an optional pre-extracted snippet bundle of sentences
    that mention `brand` (see brand_aliases.brand_context_block) — placed BEFORE
    the full policy as a focusing hint.
    `fda_label_age` is the brand's FDA-labelled minimum age — used as a fallback
    that the model may cite when the policy defers to the label.
    `excluded_hint` is True when the discovery heuristic flagged this brand as
    excluded/not-covered; surfaced to the prompt so the model prefers NA outputs.
    """
    sections: list[str] = [
        "You are extracting structured Prior Authorization parameters from a U.S. payer policy.",
        "Return ONE JSON object with the schema specified below. No prose, no markdown fences.",
        "",
        f"BRAND_OF_INTEREST: {brand}",
        f"FDA_LABEL_AGE (fallback for this brand): {fda_label_age}",
    ]
    if excluded_hint:
        sections.append(
            "DISCOVERY_HINT: this brand appears near 'not covered' / 'non-formulary' / "
            "'not medically necessary' language — verify before populating non-NA values."
        )
    sections.extend(
        [
            "",
            _CARVE_OUT_NOTES,
            "",
            "FIELDS TO EXTRACT (one entry per field in the output JSON):",
            _FIELD_SPEC_BLOCK,
            "",
            "OUTPUT JSON SCHEMA:",
            '{"params": {',
            '  "Age": {"value": "<...>", "evidence": "<verbatim quote from policy>"},',
            '  "Step Therapy Requirements Documented in Policy": {"value": "...", "evidence": "..."},',
            "  ... (one entry per field above, same names) ...",
            "}}",
            "",
            "RULES:",
            "- Use the exact field names listed above as JSON keys.",
            "- 'value' MUST conform to 'allowed values' for that field.",
            "- 'evidence' MUST be a verbatim substring of the policy text (no paraphrasing).",
            "- If you cannot find direct evidence, use the field's default value and set evidence to \"\".",
            "- Focus on chronic plaque psoriasis (PsO) language for BRAND_OF_INTEREST only.",
            "",
        ]
    )

    if brand_context:
        sections.extend(
            [
                f"BRAND-FOCUSED EXCERPTS for {brand} (snippets from the policy that mention this brand):",
                "<<<EXCERPTS",
                _trim_for_bundle(brand_context, max_chars=20_000),
                "EXCERPTS>>>",
                "",
            ]
        )

    sections.extend(
        [
            "FULL POLICY TEXT:",
            "<<<POLICY",
            _trim_for_bundle(pdf_text),
            "POLICY>>>",
        ]
    )
    return "\n".join(sections)


def empty_bundle_defaults() -> dict[str, dict[str, str]]:
    """Used when the prompt double-fails: returns the per-field default packaged
    as the bundle response shape, with empty evidence."""
    return {
        name: {"value": str(PARAMS[name].default), "evidence": ""}
        for name in BUNDLE_PARAM_ORDER
    }


if __name__ == "__main__":
    import sys
    print(f"PARAMS registry: {len(PARAMS)} entries")
    print(f"BUNDLE_PARAM_ORDER: {len(BUNDLE_PARAM_ORDER)} fields")
    print(f"SUBMISSION_COLUMNS: {len(SUBMISSION_COLUMNS)} columns")
    if len(sys.argv) > 1 and sys.argv[1] == "--preview":
        sample = build_bundle_prompt(
            brand="COSENTYX",
            pdf_text="(policy text would be here)",
            brand_context="(brand excerpts here)",
            fda_label_age=">=6",
        )
        print("\n--- SAMPLE BUNDLE PROMPT ---")
        print(sample)
