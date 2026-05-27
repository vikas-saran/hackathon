"""Dump the exact prompt the pipeline sends for one (Filename, Brand) row,
and make one live Groq call to read real prompt/completion token usage.

Usage:
    python scripts/show_prompt_and_tokens.py 148593-4960549.pdf STELARA
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from submission import (  # type: ignore
    extract_pdf, build_field_labeled_evidence, build_bundle_prompt,
    build_focused_policy_excerpt, normalize_brand, is_excluded_from_formulary,
    fda_age_for, get_api_keys,
)


def build_prompt_for(filename: str, brand: str) -> tuple[str, int]:
    pdf = extract_pdf(ROOT / "Sample_PsO_ADS_Track" / filename)
    canonical = normalize_brand(brand) or brand.upper()
    excluded = is_excluded_from_formulary(pdf.text, canonical)

    max_policy_chars = 22_000
    evidence_budget = min(11_000, max_policy_chars + 1_500)
    per_group = max(700, evidence_budget // 12)
    evidence = build_field_labeled_evidence(
        pdf.pages, canonical,
        extra_brands=(),
        page_filter_chars=min(30_000, max_policy_chars * 2),
        per_group_budget=per_group,
    )
    if len(evidence) > evidence_budget:
        evidence = evidence[:evidence_budget] + "\n[truncated]"

    prompt = build_bundle_prompt(
        brand=canonical,
        pdf_text="",
        brand_context="",
        fda_label_age=fda_age_for(canonical),
        excluded_hint=excluded,
        max_policy_chars=max_policy_chars,
        max_context_chars=8_000,
        field_labeled_evidence=evidence,
    )
    return prompt, pdf.file_id


async def call_once(prompt: str) -> dict:
    from openai import AsyncOpenAI  # type: ignore
    keys = get_api_keys()
    last_err = None
    for idx, key in enumerate(keys, 1):
        client = AsyncOpenAI(
            api_key=key,
            base_url="https://api.groq.com/openai/v1",
            timeout=300.0,
            max_retries=0,
        )
        try:
            resp = await client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0,
                response_format={"type": "json_object"},
            )
            print(f"[ok] using key #{idx}/{len(keys)}")
            return {
                "usage": resp.usage.model_dump() if resp.usage else {},
                "content_len_chars": len(resp.choices[0].message.content or ""),
            }
        except Exception as e:
            print(f"[key #{idx}/{len(keys)} failed] {str(e)[:200]}")
            last_err = e
    raise RuntimeError(f"All keys exhausted. Last error: {last_err}")


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    filename, brand = sys.argv[1], sys.argv[2]
    prompt, file_id = build_prompt_for(filename, brand)

    out_path = ROOT / f"sample_prompt_{file_id}_{brand}.txt"
    out_path.write_text(prompt, encoding="utf-8")
    print(f"Prompt written to: {out_path}")
    print(f"Prompt size: {len(prompt):,} chars")
    print(f"Rough token estimate (chars/4): ~{len(prompt)//4:,}")
    print()
    print("=== Making 1 live Groq call to measure real token usage ===")
    result = asyncio.run(call_once(prompt))
    print(f"Usage: {result['usage']}")
    print(f"Response content size: {result['content_len_chars']:,} chars")


if __name__ == "__main__":
    main()
