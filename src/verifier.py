"""Citation cross-check: does the LLM-provided evidence appear in the PDF?

The brand-bundle prompt asks the model to return, alongside each extracted
value, a short verbatim quote (`evidence`) that supports it. We verify each
quote against the source text. Failures don't auto-reject the value — they
flag it for either a stricter re-prompt or downstream review.

Match modes (in order of strictness):
    exact     — evidence is an exact substring of pdf_text (case insensitive,
                whitespace normalized).
    fuzzy     — longest matching block ratio >= FUZZY_THRESHOLD (SequenceMatcher).
    miss      — neither.

We keep this dependency-free: stdlib difflib only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal


FUZZY_THRESHOLD = 0.72
MIN_EVIDENCE_CHARS = 12
MAX_EVIDENCE_CHARS = 600


VerificationMode = Literal["exact", "fuzzy", "miss", "skipped"]


@dataclass
class VerificationResult:
    mode: VerificationMode
    ratio: float
    evidence_excerpt: str

    @property
    def passed(self) -> bool:
        return self.mode in ("exact", "fuzzy")


def _normalize(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def verify_citation(evidence: str | None, pdf_text: str) -> VerificationResult:
    """Compare `evidence` against the source PDF text.

    Returns 'skipped' for empty/too-short evidence (no signal to verify).
    """
    if not evidence:
        return VerificationResult("skipped", 0.0, "")
    snippet = str(evidence).strip()
    if len(snippet) < MIN_EVIDENCE_CHARS:
        return VerificationResult("skipped", 0.0, snippet[:120])
    if len(snippet) > MAX_EVIDENCE_CHARS:
        snippet = snippet[:MAX_EVIDENCE_CHARS]

    norm_evidence = _normalize(snippet)
    norm_text = _normalize(pdf_text)

    if norm_evidence in norm_text:
        return VerificationResult("exact", 1.0, snippet[:120])

    # Fuzzy: SequenceMatcher over the most-similar window in pdf_text.
    # Locating the best window: split text into overlapping chunks ~2x evidence
    # length so the matcher doesn't scan the whole 30K-char policy each call.
    win = max(len(norm_evidence) * 2, 400)
    step = win // 2
    best = 0.0
    for i in range(0, max(1, len(norm_text) - win + 1), step):
        window = norm_text[i: i + win]
        ratio = SequenceMatcher(None, norm_evidence, window).quick_ratio()
        if ratio <= best:
            continue
        ratio = SequenceMatcher(None, norm_evidence, window).ratio()
        if ratio > best:
            best = ratio
            if best >= 0.95:
                break
    mode: VerificationMode = "fuzzy" if best >= FUZZY_THRESHOLD else "miss"
    return VerificationResult(mode, best, snippet[:120])


def verify_bundle(
    extracted: dict[str, dict],
    pdf_text: str,
) -> dict[str, VerificationResult]:
    """Verify every param in a bundled extraction.

    `extracted` shape: {param_name: {'value': ..., 'evidence': '...'}, ...}.
    Returns: {param_name: VerificationResult}.
    """
    out: dict[str, VerificationResult] = {}
    for name, payload in extracted.items():
        ev = payload.get("evidence") if isinstance(payload, dict) else None
        out[name] = verify_citation(ev, pdf_text)
    return out


if __name__ == "__main__":
    src_text = (
        "The individual is 6 years of age or older and the request is for "
        "Cosentyx, Stelara, or Taltz."
    )
    cases = [
        ("exact substring", "6 years of age or older and the request is for Cosentyx"),
        ("fuzzy match",     "the individual is six years of age or older for Cosentyx"),
        ("complete miss",   "must be at least 18 years and a board-certified rheumatologist"),
        ("too short",       "yes"),
        ("empty",           ""),
    ]
    for label, ev in cases:
        r = verify_citation(ev, src_text)
        print(f"  {label:20s} -> {r.mode:7s}  ratio={r.ratio:.2f}")
