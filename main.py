"""Payer Policy Intelligence (PsO ADS Track) - H1'26 ADS Hackathon submission.

Single-file pipeline:
    PDFs + PA_Business_Rules.xlsx  --(Llama 3.3 70B via Groq)-->  result.csv

Usage:
    pip install openai openpyxl PyMuPDF
    export GROQ_API_KEY=...        # or set LLM_API_KEY for any OpenAI-compatible host
    python main.py --pdf-dir ./Sample_PsO_ADS_Track \\
                         --xlsx    ./PA_Business_Rules.xlsx \\
                         --output  ./result.csv

Per organizer rules (2026-05-25 meeting):
  - Final pipeline runs on an open-source Llama (3.1 8B / 3.3 70B). Default here is
    `llama-3.3-70b-versatile` on Groq. Override via LLM_MODEL / LLM_BASE_URL env vars
    to point at any OpenAI-compatible host (Together AI, Ollama, etc.).
  - API key is read from env (GROQ_API_KEY or LLM_API_KEY) - never hardcoded.
  - Brand list is discovered dynamically from each PDF; nothing brand-specific is
    hardcoded into the pipeline logic.
  - Only the (Filename, Brand) combinations listed in the Submissions tab are emitted.
  - 'NA' = parameter not mentioned. 'No' = explicit "no restriction".
    'Yes' = explicit restriction.
  - Age values: numeric thresholds preferred; if policy defers to FDA label we
    substitute the FDA-approved minimum age (table embedded below).
  - Access Score is bucketed to {0, 25, 50, 75, 100}; the raw 0-100 rubric value
    is preserved in the diagnostics JSON for the qualitative writeup.

Self-test (no API calls; verifies deterministic helpers):
    python main.py --selftest

Inspect submission rows / sanity-check inputs:
    python main.py --inspect

Smoke one row end-to-end (requires API key):
    python main.py --smoke <filename.pdf> <BRAND>
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable, Literal


# ============================================================================
# Section 1 - Runtime configuration
# ============================================================================
# Env-only configuration; no hardcoded paths. Kaggle/Colab path autodetection
# kept so the same file runs in either notebook environment without edits.

DEFAULT_MODEL = "llama-3.3-70b-versatile"
DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"


def detect_env() -> str:
    if "KAGGLE_KERNEL_RUN_TYPE" in os.environ or Path("/kaggle").exists():
        return "kaggle"
    if "COLAB_GPU" in os.environ or "COLAB_RELEASE_TAG" in os.environ:
        return "colab"
    return "local"


def _kaggle_search(filename: str) -> Path | None:
    root = Path("/kaggle/input")
    if not root.exists():
        return None
    for hit in root.rglob(filename):
        if hit.is_file():
            return hit
    return None


def _kaggle_search_dir(name: str) -> Path | None:
    root = Path("/kaggle/input")
    if not root.exists():
        return None
    for hit in root.rglob(name):
        if hit.is_dir():
            return hit
    return None


def default_project_root() -> Path:
    env = detect_env()
    if env == "kaggle":
        return Path("/kaggle/working")
    if env == "colab":
        for c in (Path("/content/ADS"), Path("/content/drive/MyDrive/ADS")):
            if c.exists():
                return c
        return Path("/content")
    return Path(__file__).resolve().parent


def default_pdf_dir() -> Path:
    env = detect_env()
    if env == "kaggle":
        d = _kaggle_search_dir("Sample_PsO_ADS_Track")
        if d is not None:
            return d
    root = default_project_root()
    for c in (
        root / "Sample_PsO_ADS_Track",
        root / "Data_PsO_ADS_Track" / "Sample_PsO_ADS_Track",
    ):
        if c.exists():
            return c
    return root / "Sample_PsO_ADS_Track"


def default_xlsx_path() -> Path:
    env = detect_env()
    if env == "kaggle":
        hit = _kaggle_search("PA_Business_Rules.xlsx")
        if hit is not None:
            return hit
    return default_project_root() / "PA_Business_Rules.xlsx"


def default_cache_dir() -> Path:
    env = detect_env()
    if env == "kaggle":
        d = Path("/kaggle/working/cache")
    elif env == "colab":
        d = Path("/content/cache")
    else:
        d = default_project_root() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_results_dir() -> Path:
    env = detect_env()
    if env == "kaggle":
        return Path("/kaggle/working")
    if env == "colab":
        return Path("/content")
    return default_project_root()


def get_api_key() -> str:
    """Look up the LLM API key. Caller is responsible for providing it via env;
    we never write a key into this file.

    Priority:
      1. LLM_API_KEY env var (provider-agnostic)
      2. GROQ_API_KEY env var (default provider)
      3. Kaggle Secrets / Colab userdata (notebook environments)
    """
    keys = get_api_keys()
    if keys:
        return keys[0]
    raise RuntimeError(
        "No LLM API key found. Set GROQ_API_KEY (or LLM_API_KEY) env var, or add "
        "it to Kaggle Secrets / Colab userdata."
    )


def get_api_keys() -> list[str]:
    """Collect all available LLM API keys in priority order, deduped.

    Reads env vars LLM_API_KEY, GROQ_API_KEY, then numbered fallbacks
    GROQ_API_KEY_2, GROQ_API_KEY_3, ..., LLM_API_KEY_2, etc. Notebook
    environments (Kaggle / Colab) are also checked for the same labels.
    The pipeline rotates through this list on rate-limit / daily-quota errors
    so a single 429 on key #1 doesn't kill the run.
    """
    out: list[str] = []
    seen: set[str] = set()

    def _add(v: str | None) -> None:
        if not v:
            return
        v = v.strip()
        if not v or v in seen:
            return
        seen.add(v)
        out.append(v)

    primary_labels = ("LLM_API_KEY", "GROQ_API_KEY")
    for var in primary_labels:
        _add(os.environ.get(var))
    for base in primary_labels:
        for i in range(2, 11):
            _add(os.environ.get(f"{base}_{i}"))

    env = detect_env()
    if env == "kaggle":
        try:
            from kaggle_secrets import UserSecretsClient  # type: ignore
            client = UserSecretsClient()
            for base in primary_labels:
                try:
                    _add(client.get_secret(base))
                except Exception:
                    pass
                for i in range(2, 11):
                    try:
                        _add(client.get_secret(f"{base}_{i}"))
                    except Exception:
                        pass
        except ImportError:
            pass
    if env == "colab":
        try:
            from google.colab import userdata  # type: ignore
            for base in primary_labels:
                try:
                    _add(userdata.get(base))
                except Exception:
                    pass
                for i in range(2, 11):
                    try:
                        _add(userdata.get(f"{base}_{i}"))
                    except Exception:
                        pass
        except ImportError:
            pass
    return out


# ============================================================================
# Section 2 - Brand catalog, aliases, and dynamic discovery
# ============================================================================
# The CANONICAL_BRANDS list is the PsO brand vocabulary published in the
# 'PsO Brands - For Ground Truth' tab of PA_Business_Rules.xlsx. It is NOT
# a hardcoded answer key - it is the alphabet the discovery pass uses to
# convert raw policy text into canonical brand names. The pipeline never
# assumes a brand is present; it lets the PDF speak for itself.
#
# For unseen test PDFs that may reference brands not in this list, the
# pipeline still emits any (Filename, Brand) row that appears in the
# Submissions tab; that row goes through extraction unmodified.

CANONICAL_BRANDS: tuple[str, ...] = (
    "ACITRETIN", "AMJEVITA", "AVSOLA", "BIMZELX", "CIMZIA", "COSENTYX",
    "CYCLOSPORINE", "CYLTEZO", "ENBREL", "HUMIRA", "HYRIMOZ", "IDACIO",
    "ILUMYA", "INFLECTRA", "HULIO", "METHOTREXATE", "OTEZLA", "REMICADE",
    "RENFLEXIS", "SILIQ", "SKYRIZI", "SOTYKTU", "STELARA", "TALTZ",
    "TREMFYA", "VTAMA", "YUFLYMA", "YUSIMRY", "ZORYVE", "WEZLANA",
    "SELARSDI", "YESINTEK", "PSYCHIVA", "QUALLENT", "STEQEYMA", "OTULFI",
)

_GENERIC_ALIASES: dict[str, str] = {
    "acitretin": "ACITRETIN",
    "cyclosporine": "CYCLOSPORINE",
    "methotrexate": "METHOTREXATE",
    "ustekinumab": "STELARA", "ust": "STELARA",
    "ustekinumab-auub": "WEZLANA",
    "ustekinumab-aysz": "SELARSDI",
    "ustekinumab-vkce": "STEQEYMA",
    "ustekinumab-aoxm": "OTULFI",
    "ustekinumab-fxfm": "PSYCHIVA",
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
    "infliximab": "REMICADE",
    "infliximab-dyyb": "INFLECTRA",
    "infliximab-abda": "RENFLEXIS",
    "infliximab-axxq": "AVSOLA",
    "infliximab-qbtx": "AVSOLA",
    "secukinumab": "COSENTYX",
    "ixekizumab": "TALTZ",
    "risankizumab": "SKYRIZI", "risankizumab-rzaa": "SKYRIZI",
    "guselkumab": "TREMFYA",
    "tildrakizumab": "ILUMYA", "tildrakizumab-asmn": "ILUMYA",
    "brodalumab": "SILIQ",
    "etanercept": "ENBREL",
    "certolizumab": "CIMZIA", "certolizumab pegol": "CIMZIA",
    "apremilast": "OTEZLA",
    "deucravacitinib": "SOTYKTU",
    "tapinarof": "VTAMA",
    "bimekizumab": "BIMZELX", "bimekizumab-bkzx": "BIMZELX",
    "roflumilast": "ZORYVE",
}

ALIASES: dict[str, str] = {b.lower(): b for b in CANONICAL_BRANDS}
ALIASES.update(_GENERIC_ALIASES)

# Conventional / generic systemic agents that appear almost exclusively as
# step-therapy prerequisites, not as PA subjects. Discovery flags them, but
# the pipeline does not emit rows for them unless they appear in the
# Submissions tab.
CONVENTIONAL_AGENTS: frozenset[str] = frozenset(
    {"ACITRETIN", "CYCLOSPORINE", "METHOTREXATE"}
)


def normalize_brand(s: str | None) -> str | None:
    if not s:
        return None
    key = re.sub(r"[®™\s]+", " ", str(s).strip().lower()).strip()
    if not key:
        return None
    if key in ALIASES:
        return ALIASES[key]
    first = key.split()[0]
    return ALIASES.get(first)


def aliases_for_brand(brand: str) -> list[str]:
    """Return all known string forms of `brand` (canonical + generic + suffixed
    biosimilars). For brands NOT in our canonical vocabulary, returns just the
    brand string itself - the pipeline still works on unseen brands because we
    fall back to the literal name. This keeps the code brand-agnostic per the
    organizer rule: any brand in the Submissions tab is searched in the PDF,
    not just the 36 names we shipped."""
    canonical = normalize_brand(brand)
    if canonical is not None:
        return [a for a, c in ALIASES.items() if c == canonical]
    # Unseen brand: use the literal token as its only alias.
    lit = re.sub(r"[®™\s]+", " ", str(brand).strip().lower()).strip()
    return [lit] if lit else []


_DISCOVERY_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(rf"(?i)(?<![a-z0-9-]){re.escape(alias)}(?![a-z0-9-])"), canonical)
    for alias, canonical in sorted(ALIASES.items(), key=lambda kv: -len(kv[0]))
]


def discover_brands(
    pdf_text: str,
    *,
    include_conventional: bool = False,
    extra_brands: Iterable[str] = (),
) -> list[str]:
    """Find brand names mentioned in `pdf_text`.

    Uses the canonical alias vocabulary + any `extra_brands` passed in
    (typically the unique brands read from the Submissions tab at runtime).
    Brand-agnostic: unseen brands like "NEWDRUG" are detected if they appear
    as whole-word matches in the PDF.
    """
    counts: dict[str, int] = {}
    for pattern, canonical in _DISCOVERY_PATTERNS:
        n = len(pattern.findall(pdf_text))
        if n:
            counts[canonical] = counts.get(canonical, 0) + n
    # Augment with runtime-supplied brands not in our canonical list.
    for b in extra_brands:
        if not b:
            continue
        canonical = normalize_brand(b)
        if canonical is not None:
            continue  # already covered by _DISCOVERY_PATTERNS
        literal = re.sub(r"[®™\s]+", " ", str(b).strip()).strip()
        if not literal:
            continue
        # Whole-word case-insensitive match.
        pat = re.compile(rf"(?i)(?<![a-z0-9-]){re.escape(literal)}(?![a-z0-9-])")
        n = len(pat.findall(pdf_text))
        if n:
            counts[literal.upper()] = counts.get(literal.upper(), 0) + n
    kept = list(counts)
    if not include_conventional:
        kept = [b for b in kept if b not in CONVENTIONAL_AGENTS]
    return sorted(kept)


def brand_mention_counts(pdf_text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for pattern, canonical in _DISCOVERY_PATTERNS:
        n = len(pattern.findall(pdf_text))
        if n:
            counts[canonical] = counts.get(canonical, 0) + n
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


_NEG_PHRASES = (
    "not covered on any", "not covered on the", "not on formulary",
    "non-formulary", "not medically necessary", "not preferred",
    "excluded from coverage", "is not approvable",
)


def is_excluded_from_formulary(pdf_text: str, brand: str) -> bool:
    aliases = aliases_for_brand(brand)
    text_lc = pdf_text.lower()
    for alias in aliases:
        for m in re.finditer(rf"(?<![a-z0-9-]){re.escape(alias)}(?![a-z0-9-])", text_lc):
            window = text_lc[max(0, m.start() - 80): m.end() + 80]
            if any(neg in window for neg in _NEG_PHRASES):
                return True
    return False


def brand_context_block(pdf_text: str, brand: str, *, window_chars: int = 600) -> str:
    """Legacy: narrow windows around brand mentions only. Kept for compatibility;
    `build_focused_policy_excerpt` is the recommended replacement."""
    aliases = aliases_for_brand(brand)
    text_lc = pdf_text.lower()
    spans: list[tuple[int, int]] = []
    for alias in aliases:
        for m in re.finditer(rf"(?<![a-z0-9-]){re.escape(alias)}(?![a-z0-9-])", text_lc):
            start = max(0, m.start() - window_chars // 2)
            end = min(len(pdf_text), m.end() + window_chars // 2)
            spans.append((start, end))
    if not spans:
        return ""
    spans.sort()
    merged: list[list[int]] = [list(spans[0])]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return "\n\n[...]\n\n".join(pdf_text[s:e] for s, e in merged)


# ----- Focused-excerpt preprocessor (retrieval-augmented) ---------------------
# For each (file, brand), the relevant signal in the PDF lives in a small set
# of keyword neighborhoods. Pulling just those spans (priority-ranked, merged,
# capped) lets us send 5-10x less text to the LLM while keeping the parts that
# actually carry the PA criteria. Indispensable for mega-PDFs like the 712K-char
# state Medicaid formulary (66156-4274314.pdf) where brand-relevant content is
# <0.5% of the document.

# Generic criteria-signal patterns. Brand aliases are added per-call.
# Priority tiers - LOWER number = HIGHER priority (filled first under budget):
#   P1: target brand mentions          (always include all)
#   P2: indication (psoriasis / PsO)   (always include all)
#   P3: critical single-occurrence field signals - the fields that MUST be
#       captured because they typically have one explicit mention and missing
#       them = wrong extraction: reauthorization, length of approval, quantity
#       limit, TB test, specialist names, age, phototherapy, FDA-labeled
#   P4: step-therapy framing + every OTHER PsO brand (cross-brand step chains
#       like "must fail TREMFYA"). Important but secondary to P3 fields.
#   P5: misc auth / continuation language - filled last
_FOCUS_PATTERNS_GENERIC: tuple[tuple[int, str], ...] = (
    # P2 - indication
    (2, r"plaque\s+psoriasis"),
    (2, r"\bpso\b"),
    (2, r"psoriasis"),
    # P3 - CRITICAL FIELD SIGNALS (these must not be crowded out)
    (3, r"reauthor(?:ization|ize)"),
    (3, r"length\s+of\s+approval"),
    (3, r"initial\s+authorization"),
    (3, r"\d{1,2}\s*months?\s+with"),
    (3, r"quantity\s+(?:level\s+)?limit"),
    (3, r"(?:tuberculosis|latent\s+tb|\btb\s*test|\btb\s+infection|\bltbi\b|\btst\b|\bigra\b|quantiferon)"),
    (3, r"documentation\s+for\s+all\s+indications"),
    (3, r"unable\s+to\s+take"),
    (3, r"dermatologist"),
    (3, r"rheumatologist"),
    (3, r"gastroenterologist"),
    (3, r"board[- ]certified"),
    (3, r"\d+\s*(?:years?|yrs?)\s+of\s+age"),
    (3, r"fda[- ](?:labeled|approved)"),
    (3, r"phototherapy|\bpuva\b"),
    # P4 - step-therapy framing
    (4, r"step\s*therapy"),
    (4, r"(?:non-)?preferred"),
    (4, r"step\s*[12345]"),
    (4, r"medical\s+covered\s+agents"),
    (4, r"(?:inadequate|insufficient)\s+response"),
    (4, r"intoleran(?:ce|t)"),
    (4, r"contraindicat"),
    (4, r"trial\s+(?:and|of)?\s*failure"),
    # P5 - misc auth / continuation
    (5, r"continuation"),
    (5, r"(?:pediatric|adult)\s+(?:patient|use)"),
)


# P3 window is wider than the rest because single-occurrence field signals
# (one reauth section, one QL clause, one TB sentence) need enough surrounding
# context to carry the actual criterion text.
_WIDE_PRIORITIES: frozenset[int] = frozenset({3})
_WIDE_WINDOW_CHARS = 900


def _other_brand_patterns(target_canonical: str) -> list[tuple[int, str]]:
    """P4 patterns for every PsO brand OTHER than the target brand.

    Captures cross-brand step chains ("must fail TREMFYA before STELARA") and
    full preferred/non-preferred tables. Sits BELOW P3 field signals so it
    cannot crowd out a single quantity-limit or reauth-criteria sentence.
    """
    out: list[tuple[int, str]] = []
    for alias, canonical in ALIASES.items():
        if canonical == target_canonical:
            continue
        out.append((4, rf"(?<![a-z0-9-]){re.escape(alias)}(?![a-z0-9-])"))
    return out


def build_focused_policy_excerpt(
    pdf_text: str,
    brand: str,
    *,
    max_chars: int = 12_000,
    window_chars: int = 500,
) -> str:
    """Return the union of the most policy-relevant spans of `pdf_text` for `brand`.

    Algorithm:
      1. Search for brand aliases (priority 1) + generic criteria signals
         (priority 2-5) across the lowercased text.
      2. For each match, mark a +/- window_chars/2 span. Merge overlapping spans
         (always keeping the highest priority seen).
      3. Greedy-fill the budget in priority order: include all P1 spans first,
         then P2, etc. Spans are positioned in their original document order on
         output (the model sees flow, not bullets).
      4. If the result is small (<3K chars), prepend the start of the document
         (which typically holds coverage tables) up to fill the budget.

    Effect on 66156-4274314.pdf (712K chars, OHP formulary): ~12K chars output
    centered on the single CIMZIA mention + psoriasis criteria + coverage rows.
    Effect on a 25K-char PDF: ~12K chars but with definitions/footers/codes
    stripped. Effect on a 5K-char PDF: nearly the whole document.
    """
    if len(pdf_text) <= max_chars:
        return pdf_text

    canonical = normalize_brand(brand) or brand.upper()
    # P1: every alias of the target brand (or the literal brand name if it is
    # not in our canonical vocabulary - this keeps the preprocessor working on
    # brands the organizer might introduce in the hidden test set).
    aliases = aliases_for_brand(brand)
    alias_patterns: list[tuple[int, str]] = [
        (1, rf"(?<![a-z0-9-]){re.escape(a)}(?![a-z0-9-])")
        for a in aliases
    ]
    # P4: every OTHER PsO brand. Captures cross-brand step references like
    # "must fail TREMFYA before STELARA" and the full preferred/non-preferred
    # tables (which list many brands but the target may appear only in one row).
    other_brand_patterns = _other_brand_patterns(canonical)
    patterns = alias_patterns + list(_FOCUS_PATTERNS_GENERIC) + other_brand_patterns

    text_lc = pdf_text.lower()
    # Each candidate span: (priority, match_order, pattern_idx, start, end).
    # match_order lets us round-robin within a priority tier - every pattern's
    # 1st hit is processed before any pattern's 2nd hit, so a singleton
    # "quantity limit" sentence isn't crowded out by a 30-mention "TB" pattern.
    spans: list[tuple[int, int, int, int, int]] = []
    for pat_idx, (prio, pat) in enumerate(patterns):
        half = (_WIDE_WINDOW_CHARS // 2) if prio in _WIDE_PRIORITIES else (window_chars // 2)
        try:
            for match_idx, m in enumerate(re.finditer(pat, text_lc)):
                s = max(0, m.start() - half)
                e = min(len(pdf_text), m.end() + half)
                spans.append((prio, match_idx, pat_idx, s, e))
        except re.error:
            continue

    if not spans:
        return pdf_text[:max_chars]

    # Per-priority budget allocation. P3 (critical single-occurrence field
    # signals) gets the largest share so QL / reauth / TB / specialist / age
    # don't get crowded out by 20+ "psoriasis" mentions (P2). Each tier may
    # consume up to its share; any unspent budget rolls over to the next tier.
    PRIORITY_BUDGETS = {1: 0.30, 2: 0.15, 3: 0.40, 4: 0.10, 5: 0.05}

    selected: list[list[int]] = []
    used = 0

    def _insert(s: int, e: int) -> int:
        """Insert [s,e] into `selected` (merging overlaps). Returns delta to `used`."""
        import bisect
        starts = [iv[0] for iv in selected]
        i = bisect.bisect_left(starts, s)
        if i > 0 and selected[i - 1][1] >= s:
            old = selected[i - 1][1] - selected[i - 1][0]
            selected[i - 1][1] = max(selected[i - 1][1], e)
            delta = (selected[i - 1][1] - selected[i - 1][0]) - old
            while i < len(selected) and selected[i][0] <= selected[i - 1][1]:
                old_r = selected[i][1] - selected[i][0]
                merged_end = max(selected[i - 1][1], selected[i][1])
                added = max(0, merged_end - selected[i - 1][1])
                selected[i - 1][1] = merged_end
                delta += added - old_r
                selected.pop(i)
            return delta
        if i < len(selected) and selected[i][0] <= e:
            old = selected[i][1] - selected[i][0]
            selected[i][0] = min(selected[i][0], s)
            selected[i][1] = max(selected[i][1], e)
            return (selected[i][1] - selected[i][0]) - old
        selected.insert(i, [s, e])
        return e - s

    # Process each priority tier in turn. Within a tier, iterate by
    # (match_order, pattern_idx) so every pattern's Nth hit is considered
    # before any pattern's (N+1)th hit. Leftover budget rolls forward.
    rollover = 0
    spans.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    for prio in (1, 2, 3, 4, 5):
        share = int(max_chars * PRIORITY_BUDGETS.get(prio, 0)) + rollover
        tier_used = 0
        for p, _mo, _pi, s, e in spans:
            if p != prio:
                continue
            if used >= max_chars:
                break
            if tier_used >= share:
                break
            delta = _insert(s, e)
            tier_used += delta
            used += delta
            if used > max_chars:
                overshoot = used - max_chars
                selected[-1][1] -= overshoot
                used -= overshoot
                if selected[-1][1] <= selected[-1][0]:
                    selected.pop()
                break
        rollover = max(0, share - tier_used)

    # Trim if we overshot slightly.
    if used > max_chars and selected:
        overflow = used - max_chars
        # Shrink from the end of the last span first.
        while overflow > 0 and selected:
            iv = selected[-1]
            shrink = min(overflow, iv[1] - iv[0])
            iv[1] -= shrink
            overflow -= shrink
            if iv[1] <= iv[0]:
                selected.pop()

    # If the result is tiny, top up with head-of-document (usually has coverage tables).
    total_chars = sum(e - s for s, e in selected) if selected else 0
    if total_chars < 3_000:
        head_budget = min(3_000 - total_chars, max_chars - total_chars)
        if head_budget > 200:
            head = (0, head_budget)
            # insert at front
            new_sel = [list(head)]
            for s, e in selected:
                if s < head_budget:
                    s = head_budget
                if s < e:
                    new_sel.append([s, e])
            selected = new_sel

    selected.sort(key=lambda x: x[0])
    return "\n\n[...]\n\n".join(pdf_text[s:e] for s, e in selected)


# ============================================================================
# Section 3 - FDA-labelled minimum age table
# ============================================================================
# Used only when a policy defers to the FDA label without naming a number.
# Per organizer guidance (2026-05-25 meeting): if the policy says "per FDA
# label", the submission must carry the actual numerical age threshold.

FDA_MIN_AGE: dict[str, str] = {
    "STELARA": ">=6", "COSENTYX": ">=6", "TALTZ": ">=6", "ENBREL": ">=4",
    "TREMFYA": ">=18", "SKYRIZI": ">=18", "CIMZIA": ">=18", "SILIQ": ">=18",
    "ILUMYA": ">=18", "OTEZLA": ">=6", "HUMIRA": ">=18", "AMJEVITA": ">=18",
    "AVSOLA": ">=18", "BIMZELX": ">=18", "CYLTEZO": ">=18", "HULIO": ">=18",
    "HYRIMOZ": ">=18", "IDACIO": ">=18", "INFLECTRA": ">=18", "REMICADE": ">=18",
    "RENFLEXIS": ">=18", "SOTYKTU": ">=18", "VTAMA": ">=2", "YUFLYMA": ">=18",
    "YUSIMRY": ">=18", "ZORYVE": ">=2", "WEZLANA": ">=6", "SELARSDI": ">=6",
    "YESINTEK": ">=6", "PSYCHIVA": ">=6", "QUALLENT": ">=6", "STEQEYMA": ">=6",
    "OTULFI": ">=6", "ACITRETIN": ">=18", "CYCLOSPORINE": ">=18",
    "METHOTREXATE": ">=18",
}

_DEFER_TOKENS = (
    "fda approved age", "fda labelled age", "fda labeled age",
    "fda label", "per label", "as per fda", "per prescribing information",
    "per package insert",
)


def fda_age_for(brand: str | None) -> str:
    """Look up FDA minimum age. Returns 'NA' when the brand is unknown - per
    organizer rule that 'NA' is the value for an unmentioned parameter and we
    have no FDA reference for unknown brands."""
    if not brand:
        return "NA"
    return FDA_MIN_AGE.get(brand.upper(), "NA")


def is_deferred_to_label(age_value: str | None) -> bool:
    if not age_value:
        return False
    s = str(age_value).strip().lower()
    return any(tok in s for tok in _DEFER_TOKENS)


# ============================================================================
# Section 4 - PARAMS registry, business-rule definitions, bundle prompt builder
# ============================================================================
# Each ParamSpec carries:
#   name        - exact submission column name
#   definition  - the verbatim business rule from PA_Business_Rules.xlsx
#   schema_hint - allowed-value description (sent to the LLM)
#   default     - fallback used when extraction fails twice
# Defaults follow organizer guidance: NA = unmentioned, No = explicit no
# restriction. Quantity Limits in particular defaults to NA per Siddharth's
# meeting clarification (was "No" in earlier iterations).

@dataclass
class ParamSpec:
    name: str
    definition: str
    schema_hint: str
    default: str


_AGE_DEF = """Indicates whether the policy includes age-based eligibility criteria for the
therapy (e.g. '>=18 years', '>=6 years'). If the policy defers to the FDA
label (says 'per FDA label' or similar without a number), output
'FDA approved age' - the submission file will substitute the numerical
FDA-approved age in post-processing. If the policy lists requirements for
two age groups, capture the youngest. If age is NOT mentioned at all, output
'NA'."""

_STEP_THERAPY_DOC_DEF = """All step therapy language from the policy is extracted verbatim, covering both
indication/brand-specific steps and any universal step criteria (criteria
applying across all indications in the policy). Phototherapy language is
INCLUDED here when it appears in step statements but is NOT counted toward
branded/generic totals - phototherapy is captured separately. If the policy
distinguishes moderate-to-severe vs severe PsO, only moderate-to-severe
language is captured. Output the verbatim step-therapy sentence(s), or 'NA'
if step therapy is not mentioned."""

_STEPS_BRANDS_DEF = """Count of branded/biologic steps required before the target drug can be
approved. A preferred ustekinumab or adalimumab product counts as a branded
step. A drug-class step (e.g. 'TNF inhibitor') counts as one branded step if
the target drug is in that class. Combine universal criteria and
indication/brand-specific criteria (AND), then identify the LEAST RESTRICTIVE
path through any OR statements and count only the branded steps along that
path. Phototherapy steps are excluded. Moderate-to-severe PsO only.

Disambiguation rules:
- If a step EXPLICITLY names a biologic / targeted / branded agent (e.g.
  'TNF inhibitor', 'IL-17 inhibitor', 'a preferred biologic', 'STELARA'),
  count it as branded.
- If a step does NOT specify biologic vs. non-biologic (e.g. 'trial of an
  alternative agent' with no class qualifier), it defaults to GENERIC, not
  branded.
- Preferred/non-preferred carve-out: when the policy lists preferred and
  non-preferred products and the target drug is non-preferred, any
  universal-criteria requirement to first try a preferred alternative also
  counts here IF that preferred alternative is itself branded/biologic.

Output 'NA' if no branded step is required (regardless of whether step
therapy is otherwise documented), otherwise a count string ('1', '2', ...).

EXCLUSIVITY RULE (critical): each documented step belongs to EXACTLY ONE
of {Brand, Generic, Phototherapy}. NEVER count the same step under multiple
fields. If you assign a step to # Generic, you MUST output 'NA' for # Brand
for that step (unless there is a SEPARATE additional branded step).

WORKED EXAMPLE - all-conventional step:
  Policy: "tried and had an inadequate response to ONE conventional agent
  (i.e., acitretin, anthralin, calcipotriene, calcitriol, coal tar
  products, cyclosporine, methotrexate, pimecrolimus, PUVA, tacrolimus,
  tazarotene, topical corticosteroids)"
  -> ALL listed agents are conventional/generic (methotrexate, acitretin,
     topicals). PUVA is phototherapy, not branded.
  -> # Brand = 'NA' (no branded step exists)
  -> # Generic = '1' (the single conventional-agent trial)
  -> Phototherapy = 'No' (PUVA is one OR option, bypassable)
  Do NOT output # Brand = '1' just because the step exists - it is GENERIC."""

_STEPS_GENERIC_DEF = """Count of non-biologic / generic steps required before the target drug can be
approved. Non-biologic agents include conventional systemic agents
(methotrexate, cyclosporine, acitretin), topical agents, and oral
non-biologics. If the policy has a 'Conventional Agent Prerequisites' table
or equivalent that REQUIRES the patient to have tried one or more of these
before the target drug, count one generic step per required trial (1 if 'trial
of ONE conventional agent', etc.). If a parent indication requires a step but
does not name any brand or biologic, default to a generic step. Combine
universal and indication-specific criteria (AND), take the LEAST RESTRICTIVE
path through OR statements, and count only non-biologic steps along that
path. Phototherapy excluded. Moderate-to-severe PsO only.

Disambiguation rules:
- A step that does NOT explicitly mention biologics / targeted drugs /
  brand names defaults to generic (count it here, not under branded).
- A step that explicitly names a biologic / branded agent / drug class
  containing the target drug is counted under branded, NOT here.
- Preferred/non-preferred carve-out: when preferred and non-preferred
  products are both listed and the target drug is non-preferred, any
  universal-criteria 'must try a preferred alternative first' step counts
  here ONLY IF the preferred alternative is non-biologic; if the preferred
  alternative is itself a biologic, that step is branded.

Output 'NA' if no generic step is required (regardless of whether step
therapy is otherwise documented). Otherwise a count string ('1', '2', '3',
'4'). NEVER count the same step under both # Brand and # Generic - each
step belongs to exactly ONE category.

Worked example: a policy listing 'Conventional Agent Prerequisites:
Methotrexate, Cyclosporine, Acitretin' with criterion 'trial and failure of
one conventional agent' counts as '1' generic step (least-restrictive path
= one trial)."""

_PHOTOTHERAPY_DEF = """Indicates whether the policy requires stepping through phototherapy (including
PUVA) before the target drug. Combine universal and indication-specific
phototherapy language (AND):
  'Yes' = phototherapy is a MANDATORY step and NOT in an OR statement
  'No'  = policy does not mention phototherapy as a required step
  'NA'  = policy lists no step-therapy criteria at all"""

_TB_TEST_DEF = """Indicates whether the policy requires a TB test prior to approval.
'Yes' if explicitly required, 'No' if the policy explicitly waives it,
'NA' if not mentioned."""

_INITIAL_AUTH_DEF = """Time period for which coverage is initially granted upon PA approval
(typically '6' or '12' months). If a PA exists for PsO but the duration is
not numerically stated, output 'Unspecified'. If no PA exists at all, output
'NA'.

CRITICAL - output unit is MONTHS (integer string). Convert other units:
- weeks -> months: divide by ~4 and round to nearest integer.
    e.g. '16 weeks' -> '4'; '12 weeks' -> '3'; '8 weeks' -> '2'.
- days  -> months: divide by 30 and round.
- years -> months: multiply by 12. '1 Year' -> '12'; '2 years' -> '24'.
NEVER strip the unit and return the raw number - '16 weeks' is NOT '16'.

CRITICAL - choose the right duration when the policy gives multiple numbers:
- If the policy contains a LABELED header table or sentence of the form
  'Coverage Duration: Initial: N months, Renewal: M months' (or
  'Initial Approval: N months ... Reauthorization: M months'), the Initial
  Authorization Duration is N. The header table OVERRIDES inline body
  text like 'Authorization of 12 months may be granted...' - that body
  language is a coverage ceiling, not the initial duration.
- If there is NO labeled Initial/Renewal table, use the body-text duration.
- Do NOT confuse 'Renewal' / 'Continuation' / 'Reauthorization' durations
  with Initial - those belong to the Reauthorization Duration field."""

_REAUTH_DURATION_DEF = """Length of time for which reauthorization is granted once the initial
approval ends (e.g. '6', '12'). Output unit is MONTHS (integer string).
Convert weeks/days/years to months using the same rules as the Initial
Authorization Duration field ('16 weeks' -> '4'; '1 Year' -> '12').

If reauthorization is required but no duration stated, output 'Unspecified'.
If reauthorization is not required, output 'NA'.

CRITICAL - single-value Coverage Duration: if the policy contains a single
'Coverage Duration: X' value (NOT a separate Initial/Renewal pair) AND the
policy ALSO has explicit Continuation / Reauthorization / Renewal criteria,
the same duration applies to BOTH Initial and Reauthorization.
e.g. 'Coverage Duration: 1 Year.' + 'For Continuation use: ...' -> Initial
Authorization Duration = '12' AND Reauthorization Duration = '12'."""

_REAUTH_REQUIRED_DEF = """Indicates whether reassessment and renewed approval is needed after the
initial coverage period expires. If either Reauthorization Duration OR
Reauthorization Requirements Documented in Policy is non-NA, this field MUST
be 'Yes'. Otherwise 'No'."""

_REAUTH_REQUIREMENTS_DEF = """The verbatim policy text describing reauthorization / continuation criteria
(continued clinical benefit, lack of disease progression, lab values, etc.).
Output the verbatim sentence(s) or 'NA' if not documented."""

_SPECIALIST_TYPES_DEF = """Specific medical specialties REQUIRED to be involved in diagnosing,
prescribing, or managing treatment under the policy. Capture the specialty
even when the requirement is for DIAGNOSIS, not just prescribing. Common
trigger phrases include:
  - 'prescribed by a [specialty]'
  - 'must be prescribed by / under the care of a [specialty]'
  - 'diagnosis...determined by a [specialty]' / 'confirmed by a [specialty]'
  - 'board-certified [specialty]'

INDICATION FILTERING (critical): when the policy lists DIFFERENT specialists
for DIFFERENT indications (e.g. 'rheumatologist for JIA, PsA, RA;
gastroenterologist for CD, UC; dermatologist for PS, AD; pulmonologist for
SSc-ILD'), output ONLY the specialist(s) tied to plaque psoriasis (PS / PsO
/ plaque psoriasis / chronic plaque psoriasis). Do NOT list specialists
tied only to other indications.
  Worked example: 'specialist in the area of the patient's diagnosis (e.g.,
  rheumatologist for JIA, PsA, RA; ...; dermatologist for PS, AD; ...)'
  -> for BRAND_OF_INTEREST in plaque psoriasis: 'Dermatologist' (NOT
  'Dermatologist; Rheumatologist').

Multiple specialties separated with semicolons (e.g. 'Dermatologist;
Rheumatologist') only when MULTIPLE specialists are required for the
plaque-psoriasis indication. 'NA' only if the policy is genuinely silent
about which specialty is involved.

Worked example: 'individual has a diagnosis of plaque psoriasis, determined
by a board certified dermatologist' -> output 'Dermatologist'."""

_QUANTITY_LIMITS_DEF = """Quantity limits. Capture verbatim text where the policy uses ANY of the
phrases 'quantity limit(s)', 'quantity level limit(s)', 'quantity restriction',
or the abbreviation 'QL' / 'QLL' - even when the text references FDA labeled
dosage or program limits. Do NOT capture text that ONLY talks about 'dosing'
or 'dosing limit' without one of the quantity-limit phrases above. Use 'No'
only when the policy explicitly states there is no quantity limit. Use 'NA'
only when none of the phrases above appears anywhere in the policy.

CAPTURE COMPLETENESS - the QL clause is often multi-sentence or a bulleted
list. Capture the FULL clause when it fits in 300 chars, otherwise capture
the most specific concrete sentence (e.g. the line stating dose-per-period).
Do NOT stop at a colon when the substantive limit comes AFTER the colon.
Do NOT add an ellipsis - if the clause is too long, return a shorter
COMPLETE sentence from within it rather than a truncated header line.

Positive examples (capture verbatim):
  - 'The prescribed dosage is within the program quantity limits based on
     FDA approved labeled dosage.' -> capture verbatim
  - 'Quantity Level Limit: 4 vials per 12 weeks' -> capture verbatim
  - 'Quantity Level Limit: Stelara 130 mg/26 mL: 4 vials (1 dose) | ...'
     -> capture verbatim, including the bullet list of dose-specific limits.
  - 'Quantity limit for the Target Agent(s) will be approved when ONE of
     the following is met: 1. The requested quantity (dose) does NOT exceed
     the program quantity limit...' -> capture through the concrete '1.' line,
     NOT just the colon-terminated header.
Negative example (do NOT capture):
  - 'maximum daily dose of 80 mg' (no quantity-limit phrase) -> 'NA'."""


PARAMS: dict[str, ParamSpec] = {
    "Age": ParamSpec(
        name="Age",
        definition=_AGE_DEF,
        schema_hint=(
            "'NA' (not mentioned), 'FDA approved age' (policy defers to FDA "
            "label - we substitute the numerical age in post-processing), or "
            "a threshold string like '>=18', '>=6', '>=4'"
        ),
        default="NA",
    ),
    "Step Therapy Requirements Documented in Policy": ParamSpec(
        name="Step Therapy Requirements Documented in Policy",
        definition=_STEP_THERAPY_DOC_DEF,
        schema_hint="verbatim step-therapy text from the policy, or 'NA' if not documented",
        default="NA",
    ),
    "Number of Steps through Brands": ParamSpec(
        name="Number of Steps through Brands",
        definition=_STEPS_BRANDS_DEF,
        schema_hint=(
            "an integer count as a string ('1', '2', '3', '4', '5'); "
            "'NA' if no branded step is required (whether or not step therapy "
            "is otherwise documented)"
        ),
        default="NA",
    ),
    "Number of Steps through Generic": ParamSpec(
        name="Number of Steps through Generic",
        definition=_STEPS_GENERIC_DEF,
        schema_hint=(
            "an integer count as a string ('1', '2', '3', '4'); "
            "'NA' if no generic step is required (whether or not step therapy "
            "is otherwise documented)"
        ),
        default="NA",
    ),
    "Step through-Phototherapy": ParamSpec(
        name="Step through-Phototherapy",
        definition=_PHOTOTHERAPY_DEF,
        schema_hint="'Yes', 'No', or 'NA' (if no step-therapy criteria at all)",
        default="NA",
    ),
    "TB Test required": ParamSpec(
        name="TB Test required",
        definition=_TB_TEST_DEF,
        schema_hint="'Yes', 'No', or 'NA' (not mentioned)",
        default="NA",
    ),
    "Quantity Limits": ParamSpec(
        name="Quantity Limits",
        definition=_QUANTITY_LIMITS_DEF,
        schema_hint=(
            "verbatim quantity-limit text from the policy; 'No' if the policy "
            "explicitly states there is no quantity limit; 'NA' if not specified"
        ),
        default="NA",
    ),
    "Specialist Types": ParamSpec(
        name="Specialist Types",
        definition=_SPECIALIST_TYPES_DEF,
        schema_hint=(
            "semicolon-separated list of specialty names (e.g. 'Dermatologist' "
            "or 'Dermatologist; Rheumatologist'); 'NA' if no restriction"
        ),
        default="NA",
    ),
    "Initial Authorization Duration(in-months)": ParamSpec(
        name="Initial Authorization Duration(in-months)",
        definition=_INITIAL_AUTH_DEF,
        schema_hint="integer month count as string ('3', '6', '12'), 'Unspecified', or 'NA'",
        default="Unspecified",
    ),
    "Reauthorization Duration(in-months)": ParamSpec(
        name="Reauthorization Duration(in-months)",
        definition=_REAUTH_DURATION_DEF,
        schema_hint="integer month count as string ('6', '12'), 'Unspecified', or 'NA'",
        default="NA",
    ),
    "Reauthorization Required": ParamSpec(
        name="Reauthorization Required",
        definition=_REAUTH_REQUIRED_DEF,
        schema_hint="'Yes' or 'No'",
        default="No",
    ),
    "Reauthorization Requirements Documented in Policy": ParamSpec(
        name="Reauthorization Requirements Documented in Policy",
        definition=_REAUTH_REQUIREMENTS_DEF,
        schema_hint="verbatim reauthorization-criteria text, or 'NA' if not documented",
        default="NA",
    ),
}


SUBMISSION_COLUMNS: list[str] = [
    "Filename", "Brand",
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


_CONFIDENCE_GUIDANCE = """CONFIDENCE (per-field self-assessment, used to flag low-trust extractions
for human review - does NOT affect scoring):
- 'high'   = the policy states this field literally and unambiguously, AND
             your evidence quote is a direct verbatim substring of the policy.
- 'medium' = the value is supported by policy text but requires interpretation
             (e.g. picking the least-restrictive OR branch; resolving 'per FDA
             label' to a numeric age; deriving a step count from a multi-clause
             criteria block).
- 'low'    = you fell back to the default because evidence was missing,
             contradictory, or the policy is silent.
Return one of these three strings under the 'confidence' key for every field.
"""


_VALUE_CONVENTIONS = """VALUE CONVENTIONS (organizer-authoritative - get these right):
- 'NA' = the parameter is not mentioned anywhere in the policy.
- 'No' = the policy EXPLICITLY says there is no such restriction.
- 'Yes' = the policy EXPLICITLY says the restriction applies.
- Implicit/silent on a field -> 'NA' (NOT 'No'). Worked examples:
  * Policy never mentions TB testing            -> 'TB Test required' = 'NA'
  * Policy says 'no TB test required'           -> 'TB Test required' = 'No'
  * Policy requires 'TB testing before therapy' -> 'TB Test required' = 'Yes'
  * Policy never mentions quantity limits       -> 'Quantity Limits' = 'NA'
  * Policy says 'no quantity limits apply'      -> 'Quantity Limits' = 'No'
  * Policy quotes 'quantity limit: 4 vials/mo'  -> 'Quantity Limits' = verbatim
- Prefer literal/explicit interpretation; do NOT infer values the policy does
  not state.
- For Age: if the policy refers to 'FDA-labeled age', return 'FDA approved age'
  (a post-processing step substitutes the numerical age). If age is not
  mentioned at all, return 'NA'.
- For Quantity Limits: 'NA' when not specified; return verbatim text only when
  the policy uses the phrase 'quantity limit(s)'.
"""


_CARVE_OUT_NOTES = """CRITICAL - POLICY VERSIONING:
- Many policies include 'POLICY HISTORY' / 'CHANGE LOG' sections listing dated
  amendments. Those describe PAST states. The LATEST dated entry supersedes
  earlier ones. NEVER quote a historical entry as the current policy.
- To determine CURRENT coverage, use: (a) the current Preferred/Non-Preferred
  table at the top, (b) the current Medical Covered Agents table, (c) the
  current 'not covered on any [...] Formulary' list, and (d) the LATEST
  history entry that mentions BRAND_OF_INTEREST.
- If a brand appears in a current coverage table AND in an older history entry
  saying it was 'not medically necessary', the CURRENT table wins.

CRITICAL - BRAND-SPECIFIC REASONING:
- For each field, reason: what does the policy say for BRAND_OF_INTEREST
  specifically?
- Apply brand-specific carve-outs (e.g. '6 years of age or older AND the
  request is for Cosentyx, Stelara, or Taltz') for that brand only.
- Class-level step references (e.g. 'trial of a TNF inhibitor') count as ONE
  branded step.
- Phototherapy steps are EXCLUDED from Brands/Generic counts and reported only
  under Step through-Phototherapy. Phototherapy in an OR statement is NOT
  mandatory.
- If BRAND_OF_INTEREST is in the CURRENT 'not covered' / 'not medically
  necessary' / 'non-formulary' list, output 'NA' for verbatim-text fields,
  'No' for binary fields, and 'NA' for durations. Cite the CURRENT exclusion
  language - not a superseded history note.
- Each value must be supported by a verbatim 'evidence' quote (8-300 chars)
  copied from the policy text. If you cannot quote support, return the default
  value and set evidence to an empty string.
"""


_COUNTING_LOGIC = """COUNTING LOGIC (organizer rubric - apply for # Brand Steps,
# Generic Steps, and Step through-Phototherapy):
1. Step criteria can have TWO layers, combined via AND:
   a) Universal criteria (applies to ALL indications) - usually phrased
      'Documentation for all indications: The patient is unable to take
      [DRUG], where indicated, for the given diagnosis due to a trial and
      inadequate treatment response or intolerance...' This counts as
      ONE step. If [DRUG] is a biologic / biosimilar / targeted synthetic
      drug -> branded. If [DRUG] is conventional (methotrexate, etc.) ->
      generic.
   b) Indication-specific criteria (Plaque PsO only).
2. Within indication-specific, TWO statements with NO explicit AND/OR
   connector default to OR. Take the LEAST RESTRICTIVE path.
3. LEAST RESTRICTIVE ordering (lowest barrier wins):
   generic conventional < branded biologic < phototherapy.
   When an OR branch offers (a) a branded biologic trial AND (b) a
   conventional/generic agent trial (e.g. methotrexate, cyclosporine,
   acitretin), pick (b) - count it as 1 generic step, NOT 1 branded.
   When phototherapy is one alternative inside an OR with a pharmacologic
   alternative, set Step through-Phototherapy = 'No' (the patient can
   bypass phototherapy via the pharmacologic option).
4. AND-chained sub-criteria INSIDE a single OR branch are ONE path = ONE
   step total. Do NOT count each AND sub-clause as a separate step.
   Worked example: a branch reading '(BSA >= 3% AND (phototherapy_failure
   OR MTX_failure OR clinical_reason_to_avoid))' contributes 1 generic
   step on the chosen path, NOT 2 or 3.
5. Worked end-to-end example (Yesintek policy):
   - Universal: 'patient unable to take Yesintek' -> 1 branded step.
   - Indication-specific OR: option A = previous biologic (1 branded),
     option B = phototherapy_or_MTX_or_avoid_clinical_reason (1 generic).
   - Least restrictive = option B -> 1 generic.
   - Phototherapy = 'No' (bypassable via MTX).
   - Final: # Brand = 1, # Generic = 1, Phototherapy = 'No'.
"""


def _trim_for_bundle(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return text[:half] + "\n\n[... truncated middle ...]\n\n" + text[-half:]


def build_bundle_prompt(
    *,
    brand: str,
    pdf_text: str,
    brand_context: str = "",
    fda_label_age: str = "NA",
    excluded_hint: bool = False,
    max_policy_chars: int = 22_000,
    max_context_chars: int = 8_000,
    field_labeled_evidence: str = "",
) -> str:
    field_lines: list[str] = []
    for pname in BUNDLE_PARAM_ORDER:
        spec = PARAMS[pname]
        field_lines.append(
            f"- {pname!r}\n"
            f"    definition: {spec.definition.strip()}\n"
            f"    allowed values: {spec.schema_hint}\n"
            f"    default (use when truly unspecified): {spec.default!r}"
        )
    fields_block = "\n\n".join(field_lines)

    sections: list[str] = [
        "You are extracting structured Prior Authorization parameters from a "
        "U.S. payer policy. Return ONE JSON object exactly matching the schema "
        "below. No prose, no markdown fences.",
        "",
        f"BRAND_OF_INTEREST: {brand}",
        f"FDA_LABEL_AGE (numerical fallback for {brand} if policy defers to label): {fda_label_age}",
    ]
    if excluded_hint:
        sections.append(
            "DISCOVERY_HINT: the brand appears near 'not covered' / "
            "'non-formulary' / 'not medically necessary' language - verify before "
            "populating non-NA values."
        )
    sections.extend([
        "",
        _VALUE_CONVENTIONS,
        "",
        _CONFIDENCE_GUIDANCE,
        "",
        _CARVE_OUT_NOTES,
        "",
        _COUNTING_LOGIC,
        "",
        "FIELDS TO EXTRACT (one entry per field in the output JSON):",
        fields_block,
        "",
        "OUTPUT JSON SCHEMA:",
        '{"params": {',
        '  "Age": {"value": "<...>", "evidence": "<verbatim quote from policy>", "confidence": "high|medium|low"},',
        '  "Step Therapy Requirements Documented in Policy": {"value": "...", "evidence": "...", "confidence": "..."},',
        "  ... (one entry per field above, identical names) ...",
        "}}",
        "",
        "RULES:",
        "- Use the EXACT field names listed above as JSON keys.",
        "- 'value' MUST conform to the allowed values for that field.",
        "- 'evidence' MUST be a verbatim substring of the policy text (no paraphrasing).",
        "- ZERO ELLIPSES allowed in 'value' or 'evidence' for ANY field. The "
        "substrings '...', '…', '..', and the word 'truncated' are FORBIDDEN. If a "
        "quote is too long, return a SHORTER COMPLETE fragment that ends on a "
        "clause boundary - NOT a truncated string with trailing dots. Example: "
        "policy says 'The requested agent is eligible for continuation of therapy "
        "AND ONE of the following: [criteria...]' -> CORRECT: 'The requested agent "
        "is eligible for continuation of therapy AND ONE of the following:' (no "
        "dots). WRONG: 'The requested agent is eligible for continuation...' (has "
        "ellipsis).",
        "- 'confidence' MUST be one of 'high', 'medium', 'low' (see CONFIDENCE above).",
        "- If you cannot find direct evidence, use the field's default value, "
        "set evidence to an empty string \"\", and set confidence to 'low'.",
        "- Focus on chronic plaque psoriasis (PsO) language for BRAND_OF_INTEREST only.",
        "",
    ])

    if brand_context:
        sections.extend([
            f"BRAND-FOCUSED EXCERPTS for {brand} "
            f"(snippets from the policy mentioning this brand):",
            "<<<EXCERPTS",
            _trim_for_bundle(brand_context, max_chars=max_context_chars),
            "EXCERPTS>>>",
            "",
        ])

    if field_labeled_evidence:
        sections.extend([
            "POLICY EVIDENCE (grouped by field). Use ONLY the evidence under each "
            "label to answer the matching schema field. '(no evidence found)' "
            "means the corresponding field should be 'NA' (unless the value rules "
            "say a different default applies):",
            "<<<EVIDENCE",
            field_labeled_evidence,
            "EVIDENCE>>>",
        ])
    else:
        sections.extend([
            "FULL POLICY TEXT:",
            "<<<POLICY",
            _trim_for_bundle(pdf_text, max_chars=max_policy_chars),
            "POLICY>>>",
        ])
    return "\n".join(sections)


def empty_bundle_defaults() -> dict[str, dict[str, str]]:
    return {
        name: {"value": PARAMS[name].default, "evidence": "", "confidence": "low"}
        for name in BUNDLE_PARAM_ORDER
    }


def _bundle_na_fields(bundle: dict[str, dict[str, str]]) -> list[str]:
    """List bundle fields that came back as bare 'NA' (i.e. the LLM defaulted
    rather than extracting evidence). Used to gate the 2-pass NA-refill.

    Reauthorization Required defaults to 'No' (not 'NA'), so it's excluded
    from the count - a 'No' there is a real signal, not a default."""
    na = []
    for name in BUNDLE_PARAM_ORDER:
        entry = bundle.get(name, {}) or {}
        if not isinstance(entry, dict):
            continue
        v = str(entry.get("value", "")).strip()
        if v.upper() == "NA":
            na.append(name)
    return na


def build_refill_prompt(
    *,
    brand: str,
    na_field_names: list[str],
    fda_label_age: Any,
    excluded_hint: bool,
    field_labeled_evidence: str,
    previous_values: dict[str, str],
) -> str:
    """Build a tightly-scoped second-pass prompt. Re-asks ONLY the NA fields
    from pass 1, with a directive telling the model that the prior pass missed
    these. Same evidence excerpt (the gate said evidence quality wasn't the
    issue); different framing."""
    field_defs: list[str] = []
    for name in na_field_names:
        spec = PARAMS[name]
        field_defs.append(
            f"### {name}\nDefault: {spec.default}\nSchema: {spec.schema_hint}\n"
            f"Definition:\n{spec.definition}\n"
        )
    fda_clause = (
        f"FDA-labeled minimum age for {brand}: {fda_label_age}.\n"
        if fda_label_age and fda_label_age != "NA"
        else ""
    )
    excl_clause = (
        f"NOTE: {brand} appears EXCLUDED from this formulary.\n"
        if excluded_hint
        else ""
    )
    prior_summary = "\n".join(
        f"  {n}: {previous_values.get(n, 'NA')}" for n in BUNDLE_PARAM_ORDER
    )
    body = (
        "You previously extracted Prior Authorization parameters from this "
        f"policy for {brand}. The fields below came back as 'NA' (default). "
        "Re-examine the EVIDENCE block carefully — many large multi-drug "
        "formularies hold the relevant criteria several pages away from the "
        "brand-name catalog row. Update any field where the policy text "
        "actually supports a value; keep 'NA' for any field genuinely silent.\n\n"
        f"{fda_clause}{excl_clause}\n"
        "Pass-1 values (for context, not to be repeated):\n"
        f"{prior_summary}\n\n"
        "Re-examine ONLY these fields:\n\n"
        + "\n".join(field_defs)
        + "\nReturn a JSON object whose keys are the field names listed above. "
        "Each value MUST be a dict with 'value', 'evidence' (8-300 char "
        "verbatim quote from the policy, or '' if you keep NA), and "
        "'confidence' ('high' | 'medium' | 'low').\n\n"
        + _VALUE_CONVENTIONS
        + "\n"
        + _COUNTING_LOGIC
        + "\n"
        + "EVIDENCE>>>\n"
        + field_labeled_evidence
        + "\n<<<END EVIDENCE\n"
    )
    return body


# ----- Auto brand discovery prompt --------------------------------------------
# Used when no Submissions tab is supplied: one LLM call returns the list of
# drug brand names a policy covers (or excludes). Then we run our normal
# extraction over each discovered brand. Makes the pipeline brand-agnostic in
# the strongest sense - the only input needed is the PDF itself.

def build_brand_discovery_prompt(coverage_excerpt: str) -> str:
    return (
        "You are reading a U.S. payer Prior Authorization policy. List every "
        "DRUG BRAND NAME (proprietary or trade name) the policy mentions as a "
        "covered, preferred, non-preferred, or excluded agent for the treatment "
        "of plaque psoriasis. Include both brand names and any generic-name "
        "variants you see. EXCLUDE:\n"
        "- Conventional systemic agents that are typically step-therapy "
        "prerequisites only (methotrexate, cyclosporine, acitretin)\n"
        "- Drug classes (e.g. 'TNF inhibitors')\n"
        "- ICD/HCPCS/J-code identifiers\n"
        "- Indication names (e.g. 'plaque psoriasis')\n\n"
        "Return ONE JSON object exactly in this shape (no prose, no fences):\n"
        '{"brands": ["BRAND_NAME_1", "BRAND_NAME_2", ...]}\n\n'
        "Use the uppercased proprietary name where possible. Deduplicate.\n\n"
        "POLICY EXCERPT:\n"
        "<<<EXCERPT\n"
        f"{coverage_excerpt}\n"
        "EXCERPT>>>"
    )


def build_coverage_table_excerpt(
    pdf_pages: list[str],
    *,
    max_chars: int = 10_000,
) -> str:
    """Page-filter to pages that look like coverage tables (preferred /
    non-preferred / covered agents lists). Used by auto brand discovery so the
    discovery LLM call doesn't burn tokens on the whole document."""
    if not pdf_pages:
        return ""
    # Score by coverage-table indicators specifically.
    indicators = (
        r"(?:non-)?preferred\s+(?:agent|product|brand)",
        r"medical\s+covered\s+agents",
        r"covered\s+agents",
        r"step\s*[12345]",
        r"non[- ]formulary",
        r"plaque\s+psoriasis",
        r"\bpso\b",
    )
    scored: list[tuple[int, int]] = []
    for i, page in enumerate(pdf_pages):
        page_lc = page.lower()
        s = 0
        for pat in indicators:
            try:
                s += 3 * len(re.findall(pat, page_lc))
            except re.error:
                continue
        # Slight bonus for early pages (PA policies put coverage tables at top).
        if i < 5:
            s += 2
        if s > 0:
            scored.append((s, i))
    scored.sort(reverse=True)
    chosen: list[int] = []
    used = 0
    for _s, i in scored:
        page_len = len(pdf_pages[i])
        if used + page_len > max_chars:
            room = max_chars - used
            if room > 400:
                chosen.append(i)
                used += room
            break
        chosen.append(i)
        used += page_len
    if not chosen:
        return "\n\n".join(pdf_pages)[:max_chars]
    chosen.sort()
    parts: list[str] = []
    total = 0
    for i in chosen:
        block = pdf_pages[i]
        if total + len(block) > max_chars:
            block = block[: max_chars - total]
        parts.append(block)
        total += len(block)
        if total >= max_chars:
            break
    return "\n\n".join(parts)


async def auto_discover_brands(
    client: "LlmClient",
    pdf: PdfDoc,
    *,
    max_excerpt_chars: int = 9_000,
) -> list[str]:
    """Return the canonical brand list inferred from `pdf`. Empty list on
    LLM failure."""
    if not pdf.pages:
        return []
    excerpt = build_coverage_table_excerpt(pdf.pages, max_chars=max_excerpt_chars)
    prompt = build_brand_discovery_prompt(excerpt)
    raw = await client.discover_brand_list(file_id=pdf.file_id, prompt=prompt)
    out: list[str] = []
    seen: set[str] = set()
    for b in raw:
        canonical = normalize_brand(b) or b.strip().upper()
        if not canonical or canonical in seen:
            continue
        if canonical in CONVENTIONAL_AGENTS:
            continue
        seen.add(canonical)
        out.append(canonical)
    return out


# ----- Compact bundle prompt (for tight-TPM models like Llama 3.1 8B free) ----
# Same JSON contract as build_bundle_prompt, but the scaffolding is ~5x smaller
# so the prompt fits under Groq's 6K TPM cap on the 8B free tier.

_COMPACT_FIELD_TABLE = """\
- "Age" [STRING]: numeric ">=N" / "FDA approved age" / "NA"   default "NA"
- "Step Therapy Requirements Documented in Policy" [VERBATIM-TEXT]:
    quote the actual step-therapy sentences from the policy (NOT "Yes"/"No"),
    or "NA"   default "NA"
- "Number of Steps through Brands" [STRING]: "1"-"5" / "No" / "NA"   default "NA"
- "Number of Steps through Generic" [STRING]: "1"-"4" / "No" / "NA"   default "NA"
- "Step through-Phototherapy" [STRING]: "Yes" / "No" / "NA"   default "NA"
- "TB Test required" [STRING]: "Yes" / "No" / "NA"   default "NA"
- "Quantity Limits" [VERBATIM-TEXT]:
    quote the QL sentence verbatim if the phrase "quantity limit" appears in
    the policy (NOT "Yes"/"No"), else "No" if explicitly no limit, else "NA"
    default "NA"
- "Specialist Types" [STRING]: "Dermatologist[; Rheumatologist; ...]" / "NA"   default "NA"
- "Initial Authorization Duration(in-months)" [STRING]: "3"/"6"/"12" / "Unspecified" / "NA"   default "Unspecified"
- "Reauthorization Duration(in-months)" [STRING]: "6"/"12" / "Unspecified" / "NA"   default "NA"
- "Reauthorization Required" [STRING]: "Yes" / "No"   default "No"
- "Reauthorization Requirements Documented in Policy" [VERBATIM-TEXT]:
    quote the actual reauth criteria sentences from the policy (NOT "Yes"/"No"),
    or "NA"   default "NA"

IMPORTANT: For [VERBATIM-TEXT] fields, the "value" MUST be the actual sentence
copied from the policy, never the words "Yes" or "No". If you cannot find a
sentence to quote, use the default ("NA") and set evidence to "".
"""


def build_compact_bundle_prompt(
    *,
    brand: str,
    pdf_text: str,
    brand_context: str = "",
    fda_label_age: str = "NA",
    excluded_hint: bool = False,
    max_policy_chars: int = 11_000,
    max_context_chars: int = 5_000,
    field_labeled_evidence: str = "",
) -> str:
    excl = ""
    if excluded_hint:
        excl = (
            "\nDISCOVERY_HINT: brand appears near 'not covered' / 'non-formulary' "
            "language - verify before non-NA values."
        )
    head = (
        f"Extract Prior Authorization fields for BRAND_OF_INTEREST={brand} from "
        f"the U.S. payer policy below. Return ONE JSON object, no prose.\n"
        f"FDA_LABEL_AGE (numerical fallback when policy defers to FDA label): {fda_label_age}{excl}"
    )
    value_rules = (
        "VALUE RULES (organizer-authoritative - get these right):\n"
        "- 'NA' = field NOT mentioned anywhere in the policy at all.\n"
        "- 'No' = policy EXPLICITLY says there is no such restriction.\n"
        "- 'Yes' = policy EXPLICITLY says the restriction applies.\n"
        "  Implicit/unmentioned -> 'NA' (NOT 'No'). Examples:\n"
        "    - Policy never mentions TB testing            -> 'TB Test required' = 'NA'\n"
        "    - Policy says 'no TB testing required'        -> 'TB Test required' = 'No'\n"
        "    - Policy says 'patient must have TB test'     -> 'TB Test required' = 'Yes'\n"
        "    - Policy never mentions quantity limits       -> 'Quantity Limits' = 'NA'\n"
        "    - Policy says 'no quantity limit'             -> 'Quantity Limits' = 'No'\n"
        "    - Policy quotes 'quantity limit: 4 vials/mo'  -> 'Quantity Limits' = verbatim quote\n"
        "- Step counts: digit string '1'..'5' if N steps required, 'No' if zero steps but "
        "step therapy IS documented, 'NA' if step therapy not documented at all.\n"
        "- Age: numeric '>=N' if stated; 'FDA approved age' if policy defers to FDA label; "
        "'NA' if age not mentioned.\n"
        "- Quantity Limits: capture verbatim ONLY if the phrase 'quantity limit(s)' appears "
        "in the policy text; 'No' if policy says no limit; 'NA' otherwise.\n"
        "- Specialist Types: include any specialty REQUIRED to diagnose, prescribe, or manage "
        "treatment (e.g. 'determined by a board-certified dermatologist' -> 'Dermatologist')."
    )
    carve_outs = (
        "CARVE-OUTS:\n"
        "- POLICY HISTORY / CHANGE LOG entries are SUPERSEDED - use current tables only.\n"
        "- Apply brand-specific exceptions for BRAND_OF_INTEREST; use LEAST-RESTRICTIVE path "
        "through OR statements.\n"
        "- Phototherapy is excluded from step counts (reported separately under "
        "'Step through-Phototherapy').\n"
        "- If BRAND_OF_INTEREST is in the CURRENT 'not covered' / 'non-formulary' list, "
        "output 'NA' for verbatim-text fields, 'No' for binary fields, 'NA' for durations."
    )
    output_schema = (
        "OUTPUT JSON SCHEMA:\n"
        '{"params": {\n'
        '  "<field name>": {"value": "<...>", "evidence": "<verbatim quote from policy>", "confidence": "high|medium|low"},\n'
        "  ...one entry per field below, identical field names...\n"
        "}}\n"
        "Each 'evidence' MUST be a verbatim substring of the policy text "
        '(or "" if no quote support; then use the default and confidence=\"low\").\n'
        "CONFIDENCE: 'high'=verbatim & unambiguous; 'medium'=policy-supported "
        "but required interpretation; 'low'=fell back to default / silent policy."
    )
    fields = "FIELDS (key | allowed values | default):\n" + _COMPACT_FIELD_TABLE
    excerpt_block = ""
    if brand_context:
        excerpt_block = (
            f"BRAND-FOCUSED EXCERPTS for {brand}:\n<<<EXCERPTS\n"
            f"{_trim_for_bundle(brand_context, max_chars=max_context_chars)}\nEXCERPTS>>>\n"
        )
    # When field-labeled evidence is supplied, send it INSTEAD of the raw policy
    # dump - the labeled sections tell the model exactly which excerpt addresses
    # which field, dramatically reducing field cross-contamination.
    if field_labeled_evidence:
        policy_block = (
            "POLICY EVIDENCE (grouped by field). Use ONLY the evidence under each "
            "label to answer the matching schema field. If a group says '(no "
            "evidence found)', the corresponding field should be 'NA' (unless a "
            "default like 'No' applies per the value rules):\n<<<EVIDENCE\n"
            f"{field_labeled_evidence}\nEVIDENCE>>>"
        )
    else:
        policy_block = (
            "FULL POLICY:\n<<<POLICY\n"
            f"{_trim_for_bundle(pdf_text, max_chars=max_policy_chars)}\nPOLICY>>>"
        )
    parts = [head, "", value_rules, "", carve_outs, "", fields, "", output_schema, ""]
    if excerpt_block:
        parts.extend([excerpt_block, ""])
    parts.append(policy_block)
    return "\n".join(parts)


# ============================================================================
# Section 5 - Access Score (deterministic rubric, bucketed)
# ============================================================================
# Anchored at 50 (= FDA-label parity); per-param deltas accumulate.
# Final value is snapped to the recommended buckets {0, 25, 50, 75, 100};
# the raw 0-100 rubric score is preserved in diagnostics for the writeup.
#
# Bucket semantics (used to defend the rubric in the qualitative review):
#   0    Formally Not Covered / Excluded. is_no_policy() forces this when
#        the row has no payer criteria at all (excluded brand / absent in PDF).
#   25   Deeply Restricted. >=2 brand-step requirements, or restrictive auth
#        durations stacked with phototherapy/TB requirements.
#   50   FDA Label Parity. Standard clinical gating (TB test, single step)
#        roughly equivalent to the FDA label - this is the anchor.
#   75   Preferred Tier. Less restrictive than the FDA label: 'Unspecified'
#        durations, single-step or no-step access, broad specialist set.
#   100  Zero Restrictions. No step therapy + no specialty restriction +
#        FDA-labelled age + no quantity limit + no TB requirement, plus
#        explicit no-restrictions language in the policy.

ANCHOR = 50
SCORE_BUCKETS: tuple[int, ...] = (0, 25, 50, 75, 100)


def _norm(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _is_na(v: Any) -> bool:
    s = _norm(v).lower()
    return s in ("", "na", "n/a", "none", "null", "unspecified", "no")


def _is_strict_na(v: Any) -> bool:
    s = _norm(v).lower()
    return s in ("", "na", "n/a", "none", "null", "nan")


def _parse_int(v: Any) -> int | None:
    m = re.search(r"\d+", _norm(v))
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def _yes(v: Any) -> bool:
    return _norm(v).lower() == "yes"


def _no(v: Any) -> bool:
    return _norm(v).lower() == "no"


def _age_delta(age: Any, *, fda_label_age: Any = None) -> int:
    """Penalize an age cutoff only when it is STRICTER than the FDA label.

    For adult-only brands (Tremfya, Skyrizi, Sotyktu, Taltz, Cosentyx...)
    the FDA label is '>=18', so a policy stating '>=18' is parity with the
    label - not an extra restriction. The legacy rule penalized any '>=18'
    regardless and unfairly cost adult-only brands -5 vs pediatric-approved
    brands like Enbrel ('>=4') and Stelara ('>=6').
    """
    s = _norm(age).lower()
    if _is_na(s):
        return 0
    if "fda" in s:
        return 0
    n = _parse_int(age)
    if n is None:
        return 0
    fda_n = _parse_int(fda_label_age) if fda_label_age is not None else None
    if fda_n is not None:
        return -5 if n > fda_n else 0
    return -5 if n >= 18 else 0


def _steps_brands_delta(v: Any) -> int:
    n = _parse_int(v)
    if n is None or n <= 0:
        return 0
    return max(-20, -10 * n)


def _steps_generic_delta(v: Any) -> int:
    n = _parse_int(v)
    if n is None or n <= 0:
        return 0
    return max(-15, -5 * n)


def _phototherapy_delta(v: Any) -> int:
    return -10 if _yes(v) else 0


def _tb_delta(v: Any) -> int:
    return -5 if _yes(v) else 0


def _initial_auth_delta(v: Any) -> int:
    s = _norm(v).lower()
    if not s:
        return 0
    if "unspecified" in s:
        return 5
    if _is_na(s):
        return 0
    n = _parse_int(v)
    if n is None:
        return 0
    return -5 if n < 12 else 0


def _reauth_duration_delta(v: Any) -> int:
    s = _norm(v).lower()
    if "unspecified" in s or _is_na(s):
        return 0
    n = _parse_int(v)
    if n is None:
        return 0
    return -5 if n < 12 else 0


def _specialist_delta(v: Any) -> int:
    s = _norm(v)
    if _is_na(s):
        return 0
    parts = [p.strip() for p in re.split(r"[;,/]", s) if p.strip()]
    return -5 if len(parts) == 1 else 0


def _quantity_delta(v: Any) -> int:
    s = _norm(v).lower()
    if _is_na(s):
        return 0
    if s == "no":
        return 0
    return -5


def _no_steps_bonus(p: dict[str, Any]) -> int:
    required = (
        "Number of Steps through Brands",
        "Number of Steps through Generic",
        "Step through-Phototherapy",
        "Age",
    )
    if not all(k in p and _norm(p.get(k)) for k in required):
        return 0
    brands_s = _norm(p.get("Number of Steps through Brands")).lower()
    generic_s = _norm(p.get("Number of Steps through Generic")).lower()
    bn = _parse_int(brands_s)
    gn = _parse_int(generic_s)
    brands_zero = brands_s in ("na", "no") or bn == 0
    generic_zero = generic_s in ("na", "no") or gn == 0
    photo_no = _no(p.get("Step through-Phototherapy"))
    age_open = "fda" in _norm(p.get("Age")).lower() or _norm(p.get("Age")).lower() == "na"
    return 20 if (brands_zero and generic_zero and photo_no and age_open) else 0


def is_no_policy(p: dict[str, Any]) -> bool:
    """Signature of an excluded brand or a brand absent from the PDF - the
    rubric would otherwise overshoot to ~75 ("no restrictions") when truth is
    "no payer access". Force score to 0 in this case."""
    step_text = _norm(p.get("Step Therapy Requirements Documented in Policy"))
    reauth_text = _norm(p.get("Reauthorization Requirements Documented in Policy"))
    specialist = _norm(p.get("Specialist Types"))
    initial = _norm(p.get("Initial Authorization Duration(in-months)")).lower()
    tb = _norm(p.get("TB Test required"))
    quantity = _norm(p.get("Quantity Limits"))
    reauth_req = _norm(p.get("Reauthorization Required"))
    bn = _parse_int(p.get("Number of Steps through Brands"))
    gn = _parse_int(p.get("Number of Steps through Generic"))
    photo = _norm(p.get("Step through-Phototherapy"))
    return (
        _is_strict_na(step_text)
        and _is_strict_na(reauth_text)
        and _is_strict_na(specialist)
        and (initial == "" or "unspecified" in initial or _is_strict_na(initial))
        and (_is_strict_na(tb) or tb.lower() == "no")
        and (_is_strict_na(quantity) or quantity.lower() == "no")
        and (_is_strict_na(reauth_req) or reauth_req.lower() == "no")
        and (bn is None or bn == 0)
        and (gn is None or gn == 0)
        and (_is_strict_na(photo) or photo.lower() == "no")
    )


def _raw_score(p: dict[str, Any], *, fda_label_age: Any = None) -> int:
    if is_no_policy(p):
        return 0
    s = ANCHOR
    s += _age_delta(p.get("Age"), fda_label_age=fda_label_age)
    s += _steps_brands_delta(p.get("Number of Steps through Brands"))
    s += _steps_generic_delta(p.get("Number of Steps through Generic"))
    s += _phototherapy_delta(p.get("Step through-Phototherapy"))
    s += _tb_delta(p.get("TB Test required"))
    s += _initial_auth_delta(p.get("Initial Authorization Duration(in-months)"))
    s += _reauth_duration_delta(p.get("Reauthorization Duration(in-months)"))
    s += _specialist_delta(p.get("Specialist Types"))
    s += _quantity_delta(p.get("Quantity Limits"))
    s += _no_steps_bonus(p)
    return max(0, min(100, s))


def bucket_score(raw: int) -> int:
    """Snap a 0-100 score to the nearest of {0, 25, 50, 75, 100}.
    Ties round up (e.g. 12 -> 25, 37 -> 25, 38 -> 50)."""
    raw = max(0, min(100, int(raw)))
    return min(SCORE_BUCKETS, key=lambda b: (abs(b - raw), -b))


def score(p: dict[str, Any], *, fda_label_age: Any = None) -> int:
    """Compute the bucketed Access Score for one row."""
    return bucket_score(_raw_score(p, fda_label_age=fda_label_age))


def _age_reason(v: Any, delta: int, fda_label_age: Any) -> str:
    s = _norm(v).lower()
    if _is_na(s):
        return "age not specified — no impact"
    if "fda" in s:
        return "policy defers to FDA label — parity"
    if delta == 0:
        fda_n = _parse_int(fda_label_age) if fda_label_age is not None else None
        if fda_n is not None:
            return f"threshold {_norm(v)} <= FDA label ({fda_n}) — parity"
        return "threshold below adult cutoff — no penalty"
    return "policy threshold stricter than FDA label"


def _count_reason(v: Any, delta: int, kind: str) -> str:
    n = _parse_int(v)
    if delta == 0:
        return f"no {kind} steps required"
    return f"{n} {kind} step(s) (delta capped)"


def _phototherapy_reason(v: Any, delta: int) -> str:
    if delta == 0:
        return "phototherapy not required (or bypassable)"
    return "phototherapy required as a mandatory step"


def _tb_reason(v: Any, delta: int) -> str:
    return "TB test required" if delta < 0 else "TB test not required / not mentioned"


def _initial_auth_reason(v: Any, delta: int) -> str:
    s = _norm(v).lower()
    if delta > 0:
        return "PA exists but duration unspecified — partial bonus"
    if delta < 0:
        n = _parse_int(v)
        return f"initial duration {n} month(s) < 12 — short-grant penalty"
    if _is_na(s):
        return "no PA documented"
    return "initial duration >= 12 months"


def _reauth_duration_reason(v: Any, delta: int) -> str:
    if delta < 0:
        n = _parse_int(v)
        return f"reauth duration {n} month(s) < 12 — short-grant penalty"
    s = _norm(v).lower()
    if "unspecified" in s or _is_na(s):
        return "reauth duration not stated / not required"
    return "reauth duration >= 12 months"


def _specialist_reason(v: Any, delta: int) -> str:
    if delta == 0:
        s = _norm(v)
        if _is_na(s):
            return "no specialist restriction"
        return "multiple specialties accepted — no penalty"
    return "single specialty required"


def _quantity_reason(v: Any, delta: int) -> str:
    s = _norm(v).lower()
    if _is_na(s) or s == "no":
        return "no quantity limit"
    return "explicit quantity limit"


def _no_steps_bonus_reason(p: dict[str, Any], delta: int) -> str:
    if delta > 0:
        return "all step fields = 0/NA and age open — all-clear bonus"
    return "not all step fields cleared — no bonus"


def score_contributions(
    p: dict[str, Any],
    deltas: dict[str, int],
    *,
    fda_label_age: Any = None,
) -> list[dict[str, Any]]:
    """Build a human-readable per-parameter contribution list.

    Joins each delta with the param value that drove it and a short reason
    string, so diagnostics readers can audit 'why did this row score X'
    without decoding internal delta keys."""
    return [
        {"param": "Anchor (FDA parity)", "value": None,
         "delta": deltas["anchor"],
         "reason": "rubric anchor (50 = FDA-label parity)"},
        {"param": "Age", "value": _norm(p.get("Age")),
         "delta": deltas["age"],
         "reason": _age_reason(p.get("Age"), deltas["age"], fda_label_age)},
        {"param": "Number of Steps through Brands",
         "value": _norm(p.get("Number of Steps through Brands")),
         "delta": deltas["steps_brands"],
         "reason": _count_reason(p.get("Number of Steps through Brands"),
                                  deltas["steps_brands"], "branded")},
        {"param": "Number of Steps through Generic",
         "value": _norm(p.get("Number of Steps through Generic")),
         "delta": deltas["steps_generic"],
         "reason": _count_reason(p.get("Number of Steps through Generic"),
                                  deltas["steps_generic"], "generic")},
        {"param": "Step through-Phototherapy",
         "value": _norm(p.get("Step through-Phototherapy")),
         "delta": deltas["phototherapy"],
         "reason": _phototherapy_reason(p.get("Step through-Phototherapy"),
                                         deltas["phototherapy"])},
        {"param": "TB Test required", "value": _norm(p.get("TB Test required")),
         "delta": deltas["tb_test"],
         "reason": _tb_reason(p.get("TB Test required"), deltas["tb_test"])},
        {"param": "Initial Authorization Duration(in-months)",
         "value": _norm(p.get("Initial Authorization Duration(in-months)")),
         "delta": deltas["initial_auth"],
         "reason": _initial_auth_reason(
             p.get("Initial Authorization Duration(in-months)"),
             deltas["initial_auth"])},
        {"param": "Reauthorization Duration(in-months)",
         "value": _norm(p.get("Reauthorization Duration(in-months)")),
         "delta": deltas["reauth_duration"],
         "reason": _reauth_duration_reason(
             p.get("Reauthorization Duration(in-months)"),
             deltas["reauth_duration"])},
        {"param": "Specialist Types", "value": _norm(p.get("Specialist Types")),
         "delta": deltas["specialist"],
         "reason": _specialist_reason(p.get("Specialist Types"),
                                       deltas["specialist"])},
        {"param": "Quantity Limits", "value": _norm(p.get("Quantity Limits")),
         "delta": deltas["quantity_limit"],
         "reason": _quantity_reason(p.get("Quantity Limits"),
                                     deltas["quantity_limit"])},
        {"param": "No-steps bonus", "value": None,
         "delta": deltas["no_steps_bonus"],
         "reason": _no_steps_bonus_reason(p, deltas["no_steps_bonus"])},
    ]


def score_with_breakdown(
    p: dict[str, Any],
    *,
    excluded: bool = False,
    fda_label_age: Any = None,
) -> dict[str, Any]:
    no_policy = is_no_policy(p) or excluded
    deltas = {
        "anchor": ANCHOR,
        "age": _age_delta(p.get("Age"), fda_label_age=fda_label_age),
        "steps_brands": _steps_brands_delta(p.get("Number of Steps through Brands")),
        "steps_generic": _steps_generic_delta(p.get("Number of Steps through Generic")),
        "phototherapy": _phototherapy_delta(p.get("Step through-Phototherapy")),
        "tb_test": _tb_delta(p.get("TB Test required")),
        "initial_auth": _initial_auth_delta(p.get("Initial Authorization Duration(in-months)")),
        "reauth_duration": _reauth_duration_delta(p.get("Reauthorization Duration(in-months)")),
        "specialist": _specialist_delta(p.get("Specialist Types")),
        "quantity_limit": _quantity_delta(p.get("Quantity Limits")),
        "no_steps_bonus": _no_steps_bonus(p),
    }
    raw_total = sum(deltas.values())
    raw = 0 if no_policy else max(0, min(100, raw_total))
    return {
        "score": bucket_score(raw),
        "raw_score": raw,
        "raw_total": raw_total,
        "deltas": deltas,
        "contributions": score_contributions(p, deltas, fda_label_age=fda_label_age),
        "no_policy_override": no_policy,
    }


# ============================================================================
# Section 6 - Post-processing (deterministic business-rule fixes)
# ============================================================================

def fix_reauth_required(p: dict[str, Any]) -> dict[str, Any]:
    duration = p.get("Reauthorization Duration(in-months)")
    requirements = p.get("Reauthorization Requirements Documented in Policy")
    derived = "Yes" if (not _is_strict_na(duration)) or (not _is_strict_na(requirements)) else "No"
    p["Reauthorization Required"] = derived
    return p


def fix_initial_auth_duration(p: dict[str, Any]) -> dict[str, Any]:
    val = p.get("Initial Authorization Duration(in-months)")
    if _is_strict_na(val):
        p["Initial Authorization Duration(in-months)"] = "Unspecified"
    return p


def fix_reauth_duration_consistency(p: dict[str, Any]) -> dict[str, Any]:
    required = _yes(p.get("Reauthorization Required"))
    duration = p.get("Reauthorization Duration(in-months)")
    if required and _is_strict_na(duration):
        p["Reauthorization Duration(in-months)"] = "Unspecified"
    elif not required:
        p["Reauthorization Duration(in-months)"] = "NA"
    return p


def fix_step_count_consistency(p: dict[str, Any]) -> dict[str, Any]:
    """Normalize step-count fields:
      1. If no step-therapy language is documented, step-count fields must be
         'NA' (param is unmentioned).
      2. Coerce any 'No' on brand/generic step count fields to 'NA' - the
         schema collapses 'no step of this type' and 'not documented' into a
         single 'NA' bucket to match the organizer rubric.
    Only coerces in the safe direction - never fabricates non-zero counts.
    """
    if _is_strict_na(p.get("Step Therapy Requirements Documented in Policy")):
        for field_name in (
            "Number of Steps through Brands",
            "Number of Steps through Generic",
        ):
            v = p.get(field_name)
            if v is None or _is_na(v):
                p[field_name] = "NA"
        if _is_strict_na(p.get("Step through-Phototherapy")):
            p["Step through-Phototherapy"] = "NA"
    # Collapse 'No' -> 'NA' on the count fields (Phototherapy keeps Yes/No/NA).
    for field_name in (
        "Number of Steps through Brands",
        "Number of Steps through Generic",
    ):
        v = p.get(field_name)
        if isinstance(v, str) and v.strip().lower() == "no":
            p[field_name] = "NA"
    return p


def fix_age_with_fda_fallback(p: dict[str, Any], brand: str | None) -> dict[str, Any]:
    val = p.get("Age")
    if is_deferred_to_label(val):
        substitute = fda_age_for(brand)
        p["Age"] = substitute
    return p


# Deferred-PA clause: a Preferred Specialty Management Policy where the only
# brand-specific text is a single sentence delegating PA criteria to a separate
# policy document. Cigna's template phrasing is:
#   "Approve <Brand> (initial therapy for a duration as directed or 1 year for
#    a patient continuing therapy) if the patient meets the standard ...
#    <Brand> Prior Authorization Policy criteria."
# When this pattern is the brand's only mention of PA terms, the LLM tends to
# misattribute step-therapy / specialist / reauth quotes from neighbouring
# drug sections. This fix snaps those fields back to NA, sets Initial=NA and
# Reauth Duration=12 (the clause's "1 year") to match the policy text.
_DEFERRED_PA_RX = re.compile(
    r"Approve\s+{brand}\s*\(\s*initial\s+therapy\s+for\s+a\s+duration\s+as\s+directed"
    r"\s+or\s+1\s+year\s+for\s+a\s+patient\s+continuing\s+therapy\s*\)"
    r".{{0,400}}?meets\s+the\s+standard.{{0,200}}?{brand}\s+Prior\s*\n?\s*Authorization\s+Policy\s+criteria",
    re.IGNORECASE | re.DOTALL,
)


def detect_deferred_pa_clause(pdf_text: str, brand: str | None) -> str:
    """Return the matched deferred-PA clause text for the brand, or ''.
    Only matches when the brand-specific clause is a pure delegation to a
    separate brand-named PA policy (see _DEFERRED_PA_RX)."""
    if not pdf_text or not brand:
        return ""
    rx = re.compile(
        _DEFERRED_PA_RX.pattern.format(brand=re.escape(brand)),
        _DEFERRED_PA_RX.flags,
    )
    m = rx.search(pdf_text)
    return m.group(0) if m else ""


def fix_deferred_brand_clause(
    p: dict[str, Any], brand: str | None, pdf_text: str | None
) -> dict[str, Any]:
    """If the PDF's only brand-specific clause delegates PA to another policy,
    blank out fields whose evidence must have come from a neighbouring drug,
    and snap Initial/Reauth durations to match the clause's literal wording."""
    if not pdf_text or not brand:
        return p
    clause = detect_deferred_pa_clause(pdf_text, brand)
    if not clause:
        return p
    # Off-brand fields → NA. The deferring clause is silent on these; any
    # non-NA value in the extracted bundle was pulled from another drug's
    # section in the same PDF.
    for field_name in (
        "Step Therapy Requirements Documented in Policy",
        "Number of Steps through Brands",
        "Number of Steps through Generic",
        "Step through-Phototherapy",
        "TB Test required",
        "Quantity Limits",
        "Specialist Types",
    ):
        p[field_name] = "NA"
    # Initial: clause says "duration as directed" → NA (downstream
    # fix_initial_auth_duration will coerce to "Unspecified").
    p["Initial Authorization Duration(in-months)"] = "NA"
    # Continuation: clause says "1 year for a patient continuing therapy".
    p["Reauthorization Duration(in-months)"] = "12"
    p["Reauthorization Required"] = "Yes"
    # Replace any borrowed reauth quote with the clause's own deferral text.
    p["Reauthorization Requirements Documented in Policy"] = (
        f"Patient meets the standard {brand} Prior Authorization Policy criteria; "
        "1 year approved for a patient continuing therapy."
    )
    # Age: the deferring clause delegates to the standard <brand> PA Policy,
    # which for Age means the FDA-labeled minimum. Seed from the FDA table
    # only when Age wasn't already extracted (NA / deferred sentinel) so the
    # LLM-then-postprocess path can keep a real value (e.g. ">=4" from
    # Appendix A) when one was found.
    if _is_na(p.get("Age")) or is_deferred_to_label(p.get("Age")):
        fda_age = fda_age_for(brand)
        if fda_age != "NA":
            p["Age"] = fda_age
    return p


def apply_all(
    p: dict[str, Any],
    *,
    brand: str | None = None,
    pdf_text: str | None = None,
) -> dict[str, Any]:
    if brand and pdf_text:
        fix_deferred_brand_clause(p, brand, pdf_text)
    fix_initial_auth_duration(p)
    fix_reauth_required(p)
    fix_reauth_duration_consistency(p)
    fix_step_count_consistency(p)
    if brand:
        fix_age_with_fda_fallback(p, brand)
    return p


def absent_brand_row(filename: str, brand: str) -> dict[str, Any]:
    """All-NA row for a brand the Submissions tab requests but PDF discovery
    did not find. Internally flagged so callers can strip the marker before
    writing the CSV."""
    row: dict[str, Any] = {"Filename": filename, "Brand": brand}
    for name, spec in PARAMS.items():
        row[name] = spec.default
    # Use FDA-labelled minimum age if we know the brand; otherwise leave 'NA'.
    age_lookup = fda_age_for(brand)
    if age_lookup != "NA":
        row["Age"] = age_lookup
    fix_reauth_required(row)
    row["_absent_in_pdf"] = True
    return row


def strip_internal_flags(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if not k.startswith("_")}


# ============================================================================
# Section 7 - Citation verifier (does evidence appear in the source text?)
# ============================================================================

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


def _normalize_for_match(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def verify_citation(evidence: str | None, pdf_text: str) -> VerificationResult:
    if not evidence:
        return VerificationResult("skipped", 0.0, "")
    snippet = str(evidence).strip()
    if len(snippet) < MIN_EVIDENCE_CHARS:
        return VerificationResult("skipped", 0.0, snippet[:120])
    if len(snippet) > MAX_EVIDENCE_CHARS:
        snippet = snippet[:MAX_EVIDENCE_CHARS]
    norm_evidence = _normalize_for_match(snippet)
    norm_text = _normalize_for_match(pdf_text)
    if norm_evidence in norm_text:
        return VerificationResult("exact", 1.0, snippet[:120])
    win = max(len(norm_evidence) * 2, 400)
    step = win // 2
    best = 0.0
    for i in range(0, max(1, len(norm_text) - win + 1), step):
        window = norm_text[i: i + win]
        quick = SequenceMatcher(None, norm_evidence, window).quick_ratio()
        if quick <= best:
            continue
        ratio = SequenceMatcher(None, norm_evidence, window).ratio()
        if ratio > best:
            best = ratio
            if best >= 0.95:
                break
    mode: VerificationMode = "fuzzy" if best >= FUZZY_THRESHOLD else "miss"
    return VerificationResult(mode, best, snippet[:120])


def verify_bundle(extracted: dict[str, dict], pdf_text: str) -> dict[str, VerificationResult]:
    out: dict[str, VerificationResult] = {}
    for name, payload in extracted.items():
        ev = payload.get("evidence") if isinstance(payload, dict) else None
        out[name] = verify_citation(ev, pdf_text)
    return out


# ============================================================================
# Section 8 - PDF text extraction
# ============================================================================

MIN_TEXT_CHARS_PER_PAGE = 50


@dataclass
class PdfDoc:
    file_id: str
    path: Path
    text: str
    pages: list[str]
    page_count: int
    char_count: int
    has_text: bool


def extract_pdf(path: str | Path) -> PdfDoc:
    try:
        import fitz  # PyMuPDF
    except ImportError as e:
        raise RuntimeError(
            "PyMuPDF (fitz) is required. Install with: pip install PyMuPDF"
        ) from e
    p = Path(path)
    doc = fitz.open(str(p))
    try:
        pages_text = [page.get_text("text") or "" for page in doc]
        joined = "\n\f\n".join(pages_text).strip()
        page_count = doc.page_count
    finally:
        doc.close()
    char_count = len(joined)
    has_text = char_count >= MIN_TEXT_CHARS_PER_PAGE * max(1, page_count // 4 or 1)
    return PdfDoc(
        file_id=p.name,
        path=p,
        text=joined,
        pages=pages_text,
        page_count=page_count,
        char_count=char_count,
        has_text=has_text,
    )


# ============================================================================
# Section 8b - Page Index + per-field retrieval profiles
# ============================================================================
# Two-stage filter that runs BEFORE we hit the LLM:
#
#   Stage A (page-level): score every page by (brand mentions + PsO mentions +
#   field-keyword density - code-table density). Keep top-K pages within a
#   char budget. For a 712K-char formulary this drops 99% of pages in O(n).
#
#   Stage B (per-field span extraction): within the page-filtered text, gather
#   evidence spans grouped by FIELD_EVIDENCE_GROUPS. Emit a labeled prompt
#   block like:
#       [Quantity Limits]
#       "...verbatim sentence containing the quantity-limit phrase..."
#       [TB Test]
#       (no evidence found in policy)
#   so the LLM extractor cannot cross-mix fields.
#
# Field-keyed, not brand-keyed: generalizes across unseen brands. Pages with no
# brand hits but high PsO + criteria hits still get retained because PA policies
# often have a universal-criteria section that applies to all biologics.


# Evidence groups. Each group is a (label, patterns, context_chars) triple.
# Groups are *evidence regions* - multiple output fields may share the same
# evidence group (e.g. step count + step text + brand-vs-generic share the
# step-therapy section).
@dataclass
class EvidenceGroup:
    label: str
    patterns: tuple[str, ...]
    context_chars: int = 500
    max_spans: int = 4


FIELD_EVIDENCE_GROUPS: tuple[EvidenceGroup, ...] = (
    EvidenceGroup(
        label="Coverage & Indication",
        patterns=(
            r"plaque\s+psoriasis",
            r"\bpso\b",
            r"(?:non-)?preferred\s+(?:agent|product|brand)",
            r"medical\s+covered\s+agents",
            r"covered\s+agents",
            r"non[- ]formulary",
        ),
        context_chars=600,
        max_spans=4,
    ),
    EvidenceGroup(
        label="Age",
        patterns=(
            r"\d+\s*(?:years?|yrs?)\s+(?:and\s+)?(?:of\s+age|older)",
            r"(?:age|aged?)\s+(?:>=?|greater\s+than|at\s+least)\s*\d+",
            r"pediatric\s+(?:patient|use|approval|indication)",
            r"adult\s+(?:patient|use|approval|indication)",
            r"fda[- ](?:labeled|approved)\s+age",
        ),
        context_chars=400,
        max_spans=3,
    ),
    EvidenceGroup(
        label="Step Therapy",
        patterns=(
            r"step\s*therapy",
            r"step\s*[12345]",
            r"(?:inadequate|insufficient)\s+(?:response|treatment)",
            r"failure\s+(?:of|to|from)",
            r"intoleran(?:ce|t)",
            r"contraindicat",
            r"trial\s+(?:and|of)?\s*failure",
            r"required\s+trial",
            r"prior\s+(?:treatment|therapy|biologic)",
            # Universal-step markers from organizer Reference tab (Yesintek
            # example). Without these the page filter sometimes misses the
            # "Documentation for all indications" block that holds the
            # universal trial/fail clause.
            r"documentation\s+for\s+all\s+indications",
            r"unable\s+to\s+take",
            r"where\s+indicated[, ]+for\s+the\s+given\s+diagnosis",
            r"trial\s+and\s+inadequate\s+treatment\s+response",
        ),
        context_chars=600,
        max_spans=6,
    ),
    EvidenceGroup(
        label="Phototherapy",
        patterns=(
            r"phototherapy",
            r"\bpuva\b",
            r"\bu[\\s-]?v[\\s-]?b\b",
            r"narrow[- ]band",
            r"psoralen",
        ),
        context_chars=400,
        max_spans=2,
    ),
    EvidenceGroup(
        label="TB Test",
        patterns=(
            r"tuberculosis",
            r"\btb\s+(?:test|screen|infection|status)",
            r"latent\s+tb",
            r"\bltbi\b",
            r"tuberculin",
            r"\btst\b",
            r"quantiferon",
            r"\bigra\b",
            r"interferon[- ](?:gamma\s+)?release\s+assay",
            r"\bppd\b",
            r"mycobacter",
            r"negative\s+tuberculosis",
            r"screen(?:ing)?\s+for\s+tuberculosis",
        ),
        context_chars=400,
        max_spans=3,
    ),
    EvidenceGroup(
        label="Quantity Limits",
        patterns=(
            r"quantity\s+limit",
            r"\bq\.?l\b",
            r"maximum\s+quantity",
            r"quantity\s+level\s+limit",
            r"supply\s+limit",
        ),
        context_chars=400,
        max_spans=3,
    ),
    EvidenceGroup(
        label="Specialist Types",
        patterns=(
            r"(?:derm|rheumat|gastroenter|hemat|onc|ophthalm|neur)olog(?:ist|y)",
            r"board[- ]certified",
            r"prescribed\s+by\s+(?:a|an)",
            r"under\s+the\s+care\s+of",
            r"determined\s+by\s+a",
            r"consultation\s+with",
            r"specialist",
        ),
        context_chars=400,
        max_spans=3,
    ),
    EvidenceGroup(
        label="Initial Authorization",
        patterns=(
            r"initial\s+(?:authorization|approval)",
            r"length\s+of\s+approval",
            r"(?:approval|coverage)\s+(?:will\s+be|granted|valid|approved)\s+(?:for|up\s+to)",
            r"\d{1,2}\s*months?\s+(?:initial|approval|with)",
            r"first\s+\d+\s*(?:weeks?|months?)",
        ),
        context_chars=500,
        max_spans=3,
    ),
    EvidenceGroup(
        label="Reauthorization",
        patterns=(
            r"reauthor(?:ization|ize|izing)",
            r"continuation\s+(?:of|criteria|use|therapy)",
            r"renewal",
            r"continued\s+(?:therapy|treatment|approval|use|response)",
            r"reapproval",
            r"(?:clinical|treatment)\s+(?:improvement|response|benefit)",
        ),
        context_chars=600,
        max_spans=4,
    ),
)


# Maps output field name -> which EvidenceGroup label provides its evidence
# (multiple fields can share a group). Used to label the prompt sections.
FIELD_TO_GROUP: dict[str, str] = {
    "Age": "Age",
    "Step Therapy Requirements Documented in Policy": "Step Therapy",
    "Number of Steps through Brands": "Step Therapy",
    "Number of Steps through Generic": "Step Therapy",
    "Step through-Phototherapy": "Phototherapy",
    "TB Test required": "TB Test",
    "Quantity Limits": "Quantity Limits",
    "Specialist Types": "Specialist Types",
    "Initial Authorization Duration(in-months)": "Initial Authorization",
    "Reauthorization Duration(in-months)": "Reauthorization",
    "Reauthorization Required": "Reauthorization",
    "Reauthorization Requirements Documented in Policy": "Reauthorization",
}


@dataclass
class PageScore:
    index: int  # 0-based page number
    score: int
    hits: dict[str, int]  # category -> hit count


class PageIndex:
    """Score each PDF page by relevance to (brand + PsO + per-field signals)
    and let callers select the top-K pages under a byte budget."""

    def __init__(
        self,
        pages: list[str],
        brand: str,
        *,
        extra_brands: Iterable[str] = (),
    ) -> None:
        self.pages = pages
        self.brand = brand
        self._extra_brands = tuple(extra_brands)
        self._aliases = self._build_alias_set(brand)
        self.scores: list[PageScore] = [
            self._score_page(i, page) for i, page in enumerate(pages)
        ]

    def _build_alias_set(self, brand: str) -> list[str]:
        s = set(aliases_for_brand(brand))
        # Cross-brand step refs (other PsO brands) help score "step therapy" pages.
        for alias, _canonical in ALIASES.items():
            s.add(alias)
        return sorted(s, key=len, reverse=True)

    def _score_page(self, idx: int, page: str) -> PageScore:
        page_lc = page.lower()
        hits: dict[str, int] = {}
        score = 0

        # Brand: target-brand mentions are heavy; other brands are light.
        target_aliases = set(aliases_for_brand(self.brand))
        for alias in self._aliases:
            n = len(re.findall(rf"(?<![a-z0-9-]){re.escape(alias)}(?![a-z0-9-])", page_lc))
            if not n:
                continue
            if alias in target_aliases:
                hits["target_brand"] = hits.get("target_brand", 0) + n
                score += 12 * n
            else:
                hits["other_brand"] = hits.get("other_brand", 0) + n
                score += 1 * n

        # PsO indication
        for pat, w in [(r"plaque\s+psoriasis", 6), (r"psoriasis", 4), (r"\bpso\b", 3)]:
            n = len(re.findall(pat, page_lc))
            if n:
                hits["indication"] = hits.get("indication", 0) + n
                score += w * n

        # Field-level keyword density (sum hits across all field groups)
        for grp in FIELD_EVIDENCE_GROUPS:
            for pat in grp.patterns:
                try:
                    n = len(re.findall(pat, page_lc))
                except re.error:
                    continue
                if n:
                    hits[grp.label] = hits.get(grp.label, 0) + n
                    score += 2 * n  # field signals carry weight

        # Bonus: pages that look like PA criteria (structured, numbered, with
        # explicit "must" / "criteria" language) - this distinguishes criteria
        # pages from narrative review sections that also mention the brand.
        criteria_signals = (
            r"patient\s+must",
            r"member\s+must",
            r"individual\s+(?:has|must)",
            r"(?:the\s+)?following\s+criteria",
            r"approval\s+criteria",
            r"all\s+of\s+the\s+following",
            r"one\s+of\s+the\s+following",
            r"required\s+for\s+(?:approval|coverage)",
            r"^\s*\d+\.\s+",
            r"^\s*[a-h]\.\s+",
        )
        crit_hits = 0
        for pat in criteria_signals:
            try:
                crit_hits += len(re.findall(pat, page, flags=re.MULTILINE))
            except re.error:
                continue
        if crit_hits:
            score += min(20, 2 * crit_hits)
            hits["criteria_style"] = crit_hits

        # Penalty: pages dominated by codes/numbers (ICD/HCPCS/J-Code tables).
        if len(page) > 200:
            alpha = sum(1 for c in page if c.isalpha() or c.isspace())
            ratio = alpha / max(1, len(page))
            if ratio < 0.55:
                score = max(0, score - 8)
                hits["code_table_penalty"] = 1

        return PageScore(index=idx, score=score, hits=hits)

    def _group_anchor_pages(self) -> dict[str, int]:
        """For each EvidenceGroup, find the page with the most hits for that
        group's keywords. Used to mandatorily include at least one page per
        group so single-occurrence signals (one TB sentence, one QL clause)
        cannot be filtered out at the page level."""
        anchors: dict[str, int] = {}
        for grp in FIELD_EVIDENCE_GROUPS:
            best_page = -1
            best_hits = 0
            for i, page in enumerate(self.pages):
                page_lc = page.lower()
                hits = 0
                for pat in grp.patterns:
                    try:
                        hits += len(re.findall(pat, page_lc))
                    except re.error:
                        continue
                if hits > best_hits:
                    best_hits = hits
                    best_page = i
            if best_page >= 0:
                anchors[grp.label] = best_page
        return anchors

    def select_pages(self, *, max_chars: int) -> str:
        """Return concatenated text of high-relevance pages up to budget.

        Selection strategy:
          1. Anchor pass: for each EvidenceGroup, the page with the most hits
             for that group's patterns is force-included. Guarantees per-field
             coverage even when a signal occurs only once in the document.
          2. Score pass: remaining budget is filled by overall PageScore rank.
        """
        anchors = self._group_anchor_pages()
        must_include = set(anchors.values())
        chosen: list[int] = list(must_include)
        used = sum(len(self.pages[i]) for i in chosen)

        # If anchors alone overflow the budget, keep the highest-scoring of them.
        if used > max_chars:
            ordered = sorted(
                chosen, key=lambda i: -self.scores[i].score
            )
            chosen = []
            used = 0
            for i in ordered:
                page_len = len(self.pages[i])
                if used + page_len > max_chars:
                    room = max_chars - used
                    if room > 400:
                        chosen.append(i)
                        used += room
                    break
                chosen.append(i)
                used += page_len
        else:
            # Fill remaining budget by overall score, skipping already-chosen.
            ranked = sorted(self.scores, key=lambda s: (-s.score, s.index))
            for s in ranked:
                if s.score <= 0:
                    break
                if s.index in must_include:
                    continue
                page_len = len(self.pages[s.index])
                if used + page_len > max_chars:
                    room = max_chars - used
                    if room > 500:
                        chosen.append(s.index)
                        used += room
                    break
                chosen.append(s.index)
                used += page_len

        if not chosen:
            return "\n\n".join(self.pages)[:max_chars]
        chosen = sorted(set(chosen))
        out_parts: list[str] = []
        total = 0
        for i in chosen:
            page = self.pages[i]
            header = f"[--- Page {i + 1} of {len(self.pages)} ---]"
            block = f"{header}\n{page}"
            if total + len(block) > max_chars:
                block = block[: max_chars - total]
            out_parts.append(block)
            total += len(block)
            if total >= max_chars:
                break
        return "\n\n".join(out_parts)


def _extract_group_spans(
    text: str,
    group: EvidenceGroup,
    *,
    char_budget: int,
) -> str:
    """Pull the first `max_spans` non-overlapping windows around any keyword
    in `group` from `text`. Returns concatenated spans up to char_budget."""
    text_lc = text.lower()
    half = group.context_chars // 2
    spans: list[tuple[int, int]] = []
    for pat in group.patterns:
        try:
            for m in re.finditer(pat, text_lc):
                s = max(0, m.start() - half)
                e = min(len(text), m.end() + half)
                spans.append((s, e))
                if len(spans) >= group.max_spans * 3:
                    break
        except re.error:
            continue
        if len(spans) >= group.max_spans * 3:
            break
    if not spans:
        return ""
    # Merge overlapping
    spans.sort()
    merged: list[list[int]] = [list(spans[0])]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    # Keep up to max_spans, prefer earliest by position (PA policies put
    # criteria early; history sections come later).
    merged = merged[: group.max_spans]
    out_parts: list[str] = []
    total = 0
    for s, e in merged:
        snippet = text[s:e].strip()
        if not snippet:
            continue
        if total + len(snippet) > char_budget:
            remaining = char_budget - total
            if remaining > 100:
                out_parts.append(snippet[:remaining] + "...")
                total = char_budget
            break
        out_parts.append(snippet)
        total += len(snippet)
    return "\n[...]\n".join(out_parts)


_FORMULARY_BOOK_THRESHOLDS = {
    "min_chars": 100_000,
    "min_products_affected": 8,
    "min_coverage_duration": 5,
    "min_target_agent": 8,
}


def _is_formulary_book(full_text: str) -> bool:
    """Heuristic: does this PDF look like a multi-drug formulary book rather
    than a single-drug PA policy?

    Two vendor signatures match here:
      - Express Scripts / CVS style: 'Products Affected' header above each
        drug entry plus 'Coverage Duration' columns. Single-drug PA policies
        have at most 1-2 of each; a Medicare/Medicaid formulary book has dozens.
      - HCSC / Prime Therapeutics style: 'Target Brand Agent' / 'Target
        Generic Agent' column headers repeated once per drug entry.
    Either signature is sufficient. PDF text-extraction often inserts newlines
    inside multi-word column headers, so we use whitespace-flexible regexes.
    """
    t = full_text
    if len(t) < _FORMULARY_BOOK_THRESHOLDS["min_chars"]:
        return False
    pa = len(re.findall(r"Products\s+Affected", t))
    cd = len(re.findall(r"Coverage\s+Duration", t))
    es_style = (pa >= _FORMULARY_BOOK_THRESHOLDS["min_products_affected"]
                and cd >= _FORMULARY_BOOK_THRESHOLDS["min_coverage_duration"])
    tga = len(re.findall(r"Target\s+Brand\s+Agent", t))
    pt_style = tga >= _FORMULARY_BOOK_THRESHOLDS["min_target_agent"]
    return es_style or pt_style


_PSO_ENUM_PREFIX = r"(?:\(?[A-Z][.\)]|\d+[.\)])"


def _find_pso_indication_section(full_text: str, *, max_window: int = 10_000) -> str:
    """Locate Plaque Psoriasis indication sections in a multi-indication
    clinical policy. Returns a concatenation of every PsO subsection found,
    each bounded by the next sibling enumerator header.

    Two policy shapes this needs to cover:
      - "Biologic DMARDs" books: a single 'Plaque Psoriasis' section header,
        properly capitalized, possibly prefixed 'A. ', listing brand criteria.
      - Single-drug multi-indication PA policies (e.g. Wellmark Stelara):
        the policy repeats 'A) Plaque psoriasis (PsO)' under Required
        Documentation, Criteria for Initial Approval, and Continuation of
        Therapy. All four are needed - the reauth criteria live in the last
        one and don't repeat the indication name.
    """
    header_re = re.compile(
        r"(?im)^[ \t]*(?:"
        # Form A: enumerator + "Plaque Psoriasis" possibly followed by a
        # sentence on the same line ("2. Plaque Psoriasis. Approve for...").
        rf"(?P<enum>{_PSO_ENUM_PREFIX})[ \t]*"
        r"Plaque\s+Psoriasis"
        r"(?:\s*\([^)]*\))?"
        r"(?:[ \t]*[.:][ \t]*[^\n]*)?\s*$"
        r"|"
        # Form B: standalone "Plaque Psoriasis" header with no enumerator
        # and no trailing sentence (Biologic DMARDs style).
        r"Plaque\s+Psoriasis"
        r"(?:\s*\([^)]*\))?[ \t]*:?\s*$"
        r")"
    )
    matches = list(header_re.finditer(full_text))
    if not matches:
        return ""

    def _sibling_re(enum: str) -> re.Pattern:
        """Build a regex matching the NEXT sibling header in the same enumerator
        style as the PsO header. E.g. 'A)' -> match 'B)'/'C)'/...; 'A.' -> 'B.';
        '1.' -> '2.'/'3.'/.... Sub-items in different case ('a.', 'i.', 'ii.')
        or different style are NOT matched, so we don't truncate the section at
        the first sub-bullet. NOTE: case-sensitive on purpose - the (?i) flag
        would let 'a.   Tremfya' match as a sibling of 'A.  Plaque Psoriasis'."""
        e = enum.strip()
        if not e:
            return re.compile(r"(?m)^[ \t]*\(?[A-Z][.\)][ \t]*[A-Z]")
        if e[0] == "(" and e.endswith(")"):
            return re.compile(r"(?m)^[ \t]*\([A-Z]\)[ \t]*[A-Z]")
        if e.endswith(")"):
            return re.compile(r"(?m)^[ \t]*[A-Z]\)[ \t]*[A-Z]")
        if e.endswith("."):
            if e[:-1].isdigit():
                return re.compile(r"(?m)^[ \t]*\d+\.[ \t]*[A-Z]")
            return re.compile(r"(?m)^[ \t]*[A-Z]\.[ \t]*[A-Z]")
        return re.compile(r"(?m)^[ \t]*\(?[A-Z][.\)][ \t]*[A-Z]")

    chunks: list[str] = []
    total = 0
    for m in matches:
        s = m.start()
        search_from = m.end()
        enum = m.group("enum") or ""
        sibling_re = _sibling_re(enum)
        end = s + max_window
        for nm in sibling_re.finditer(full_text, search_from):
            line_end = full_text.find("\n", nm.start())
            if line_end == -1:
                line_end = len(full_text)
            if not header_re.match(full_text, nm.start(), line_end):
                end = nm.start()
                break
        end = min(end, s + max_window, len(full_text))
        chunk = full_text[s:end]
        if total + len(chunk) > max_window:
            chunk = chunk[: max_window - total]
        if chunk:
            chunks.append(chunk)
            total += len(chunk)
        if total >= max_window:
            break
    return "\n\n".join(chunks)


def _find_prescriber_specialties_section(full_text: str, *, max_window: int = 1500) -> str:
    """Locate the 'Prescriber Specialties' / 'Prescribing Specialist' block.

    In multi-indication PA policies the per-indication specialist mapping
    ('A. Plaque psoriasis: dermatologist / B. Psoriatic arthritis: ...') lives
    in its own short section that sits OUTSIDE the PsO indication block. The
    PsO-only windowing in build_field_labeled_evidence would otherwise omit it,
    causing Specialist Types to default to NA when the policy clearly names
    'dermatologist' for plaque psoriasis.
    """
    m = re.search(
        r"(?im)^[ \t]*(?:"
        r"Prescriber\s+Specialt(?:ies|y)"
        r"|Prescribing\s+Specialt(?:ies|y)"
        r"|Specialty\s+Required"
        r"|Prescribing\s+Provider"
        r")[^\n]*\n",
        full_text,
    )
    if not m:
        return ""
    start = m.start()
    rest = full_text[m.end():]
    end_match = re.search(
        r"(?im)^[ \t]*(?:Criteria\s+for|Continuation\s+of|Continued\s+Therapy"
        r"|Other\s*$|Dosage|POLICY\s*$|REFERENCES|Quantity\s+Limits"
        r"|Required\s+Documentation|Appendix)",
        rest,
    )
    end = m.end() + (end_match.start() if end_match else max_window)
    return full_text[start : min(end, start + max_window, len(full_text))]


def _find_continued_therapy_section(full_text: str, *, max_window: int = 8_000) -> str:
    """Locate the cross-indication Continued Therapy / Continuation section.
    In multi-indication clinical policies this section holds the reauthorization
    criteria that apply to every indication including PsO."""
    m = re.search(
        r"(?m)^[ \t]*(?:I+\.\s+|I+\s+)?(?:Continued\s+Therapy|Continuation\s+of\s+Therapy)"
        r"[ \t]*:?\s*$",
        full_text,
    )
    if not m:
        return ""
    start = m.start()
    rest = full_text[start + 200 :]
    # End at next Roman-numeral section (III., IV.) or top-level letter section.
    end_match = re.search(r"(?m)^[ \t]*(?:III\.|IV\.|V\.|[A-Z]\.\s+[A-Z])", rest)
    end = start + 200 + (end_match.start() if end_match else max_window)
    return full_text[start : min(end, start + max_window)]


def _find_quantity_limits_section(full_text: str, *, max_window: int = 1500) -> str:
    """Locate the 'Quantity Limit(s)' / 'Quantity Level Limit' / 'Dose limit'
    section in PA policies.

    In multi-indication clinical policies (Express Scripts / Optum / UHC) the
    QL block is its own short section outside the PsO indication body; the
    PsO-only retrieval window misses it and the LLM defaults Quantity Limits to
    NA. Returning the QL block lets the per-group evidence carry the actual
    Quantity Level Limit text to the model.
    """
    m = re.search(
        r"(?im)^[ \t]*(?:"
        r"Quantity\s+Limits?"
        r"|Quantity\s+Level\s+Limits?"
        r"|Quantity\s+Limitations?"
        r"|Dose\s+Limit(?:ation)?s?"
        r"|Maximum\s+Quantity"
        r"|Supply\s+Limit"
        r")[ \t]*:?[^\n]*\n",
        full_text,
    )
    if not m:
        return ""
    start = m.start()
    rest = full_text[m.end():]
    end_match = re.search(
        r"(?im)^[ \t]*(?:Criteria\s+for|Continuation\s+of|Continued\s+Therapy"
        r"|Prescriber\s+Specialt|Other\s*$|Dosage|POLICY\s*$|REFERENCES"
        r"|Required\s+Documentation|Appendix|Indications?|Background)",
        rest,
    )
    end = m.end() + (end_match.start() if end_match else max_window)
    return full_text[start : min(end, start + max_window, len(full_text))]


def _find_age_section(full_text: str, *, max_window: int = 1500) -> str:
    """Locate an Age / Pediatric / Minimum Age section block, plus any sentence
    naming a numerical age threshold near the start of the document.

    UnitedHealth single-brand PA policies bury Age in either an 'Age
    Restrictions' header or a single sentence ('patient is N years of age and
    older'). The per-field Age group regex catches the sentence form but the
    page-level filter sometimes drops the surrounding context. This helper
    returns either the headered block (preferred) or the first sentence
    matching the age-threshold pattern with its surrounding paragraph.
    """
    m = re.search(
        r"(?im)^[ \t]*(?:"
        r"Age\s+Restrictions?"
        r"|Minimum\s+Age"
        r"|Pediatric\s+(?:Use|Approval|Patients?|Considerations?)"
        r"|Age\s+Limit(?:ation)?s?"
        r"|Patient\s+Age"
        r")[ \t]*:?[^\n]*\n",
        full_text,
    )
    if m:
        start = m.start()
        rest = full_text[m.end():]
        end_match = re.search(
            r"(?im)^[ \t]*(?:Criteria\s+for|Continuation\s+of|Continued\s+Therapy"
            r"|Prescriber\s+Specialt|Quantity\s+Limits?|Other\s*$|Dosage"
            r"|POLICY\s*$|REFERENCES|Required\s+Documentation|Appendix"
            r"|Indications?|Background)",
            rest,
        )
        end = m.end() + (end_match.start() if end_match else max_window)
        return full_text[start : min(end, start + max_window, len(full_text))]
    # Fallback: locate the first numerical-age sentence and return its window.
    # Handles inline phrasings like 'Patient is > 18 years of age',
    # 'member is 18 years of age or older', 'Children >= 6 years'.
    s = re.search(
        r"(?i)(?:patient|member|child(?:ren)?|adolescent)\s+(?:is\s+)?"
        r"(?:>=?|at\s+least|>\s*|≥\s*)?\s*\d+\s*(?:years?|yrs?)\s+"
        r"(?:of\s+age|or\s+older|and\s+older)",
        full_text,
    )
    if not s:
        s = re.search(
            r"(?i)(?:>=?|≥|at\s+least)\s*\d+\s*(?:years?|yrs?)\s+(?:and\s+)?older",
            full_text,
        )
    if not s:
        return ""
    start = max(0, s.start() - 200)
    end = min(len(full_text), s.end() + max_window - 200)
    return full_text[start:end]


def _is_multi_indication_clinical_policy(full_text: str) -> bool:
    """Heuristic: does this PDF look like a multi-indication clinical policy
    (one document covering Plaque Psoriasis + IBD + RA + PsA + etc., each as
    its own subsection)?

    Signature: has a 'Plaque Psoriasis' indication-section header AND has at
    least 2 OTHER indication section headers (PsA / Crohn's / UC / RA / etc.).
    Other indications must appear as enumerated section headers, not just as
    references or appendix mentions - this is what distinguishes a true
    multi-indication policy from a single-PsO PA policy that happens to cite
    Crohn's guidelines.

    The previous version required len(full_text) >= 50_000, which excluded
    single-drug PA policies (~15-25K chars) that still cover multiple
    indications and bleed cross-indication text into PsO answers when the
    per-group regex retrieval runs over the whole document.
    """
    if not _find_pso_indication_section(full_text):
        return False
    other_indications = [
        r"Polyarticular\s+Juvenile\s+Idiopathic\s+Arthritis",
        r"Polymyalgia\s+Rheumatica",
        r"Psoriatic\s+Arthritis",
        r"Rheumatoid\s+Arthritis",
        r"Ulcerative\s+Colitis",
        r"Crohn'?s?\s+Disease",
        r"Atopic\s+Dermatitis",
        r"Axial\s+Spondyloarthritis",
        r"Hidradenitis\s+Suppurativa",
    ]
    hits = sum(
        1 for p in other_indications
        if re.search(
            rf"(?im)^[ \t]*{_PSO_ENUM_PREFIX}[ \t]*{p}"
            r"(?:\s*\([^)]*\))?"
            r"(?:[ \t]*[.:][ \t]*[^\n]*)?\s*$",
            full_text,
        )
    )
    return hits >= 2


def _find_brand_section_window(full_text: str, brand: str, *, max_window: int = 6000) -> str:
    """Return the text block bounded by the brand's section header and the next
    drug's section header (or `max_window` chars, whichever is smaller).

    In formulary books, each drug appears as a title-case section header on its
    own line (e.g. '^Enbrel$', '^Stelara$', '^Endari$') followed by Products /
    PA Criteria / Age Restrictions / Coverage Duration / Other Criteria blocks.
    Bounding the window to this drug's section keeps the universal step,
    Coverage Duration value, and Continuation criteria all together - which is
    exactly what the per-group regex retrieval misses when it runs over the
    full document.
    """
    # Try canonical brand spelling first, then title-case, then upper-case.
    candidates: list[str] = []
    canon = (normalize_brand(brand) or brand).strip()
    if canon:
        candidates.extend([canon.title(), canon.capitalize(), canon.upper(), canon])
    # Dedup, preserve order
    seen: set[str] = set()
    candidates = [c for c in candidates if not (c in seen or seen.add(c))]

    start = -1
    for cand in candidates:
        for m in re.finditer(rf"^\s*{re.escape(cand)}\s*$", full_text, re.MULTILINE | re.IGNORECASE):
            start = m.start()
            break
        if start >= 0:
            break
    if start < 0:
        return ""

    # End boundary: the NEXT title-case 1-3 word drug header on its own line
    # AFTER the brand section. Title-case + own-line is the formulary's
    # section-header signature.
    after = full_text[start + 1 :]
    end_match = re.search(
        r"\n[ \t]*([A-Z][a-z]{2,}(?:[- ][A-Z][a-z]+){0,2})\s*\n[ \t]*Products\s+Affected",
        after,
    )
    if end_match:
        end = start + 1 + end_match.start()
    else:
        end = start + max_window
    end = min(end, start + max_window, len(full_text))
    return full_text[start:end]


def build_field_labeled_evidence(
    pdf_pages: list[str],
    brand: str,
    *,
    extra_brands: Iterable[str] = (),
    page_filter_chars: int = 35_000,
    per_group_budget: int = 1_200,
) -> str:
    """Two-stage retrieval: page filter, then per-field span extraction.

    Returns a prompt-ready string with `[Group Label]` headers in front of each
    evidence excerpt. Groups with no evidence emit `(none found)` so the model
    sees the absence explicitly - prevents NA/No confusion for those fields.

    Formulary-book handling: when the source is a large multi-drug formulary
    (detected by repeating 'Products Affected' / 'Coverage Duration' headers),
    we ALSO inject a brand-scoped window (header through next drug section)
    into the filtered text. This recovers Initial/Reauthorization rows that the
    document-wide regex retrieval otherwise misses when 50+ unrelated drugs are
    in the same PDF.
    """
    if not pdf_pages:
        return ""
    # Stage A: page-level filter
    index = PageIndex(pdf_pages, brand=brand, extra_brands=extra_brands)
    filtered_text = index.select_pages(max_chars=page_filter_chars)

    # Stage A': formulary brand-window injection
    full_text = "\n".join(pdf_pages)
    brand_window = ""
    if _is_formulary_book(full_text):
        brand_window = _find_brand_section_window(full_text, brand)

    # Sanity gate: only use the brand window when it carries clinical content.
    # Some formularies (HCSC/Prime Therapeutics style) repeat each drug name
    # in a front-of-book catalog table AND in a back-of-book shared criteria
    # block. The brand-anchor regex grabs the first occurrence (catalog table)
    # by default, which has dose/codes but no PA criteria. When that happens,
    # the window is just rows of unrelated drug entries with no "psoriasis"
    # mention - fall through to Stage B's page scorer instead.
    if brand_window:
        clinical_signals = ("psoriasis", "treatment of ps", "bsa", "conventional agent")
        bw_lower = brand_window.lower()
        if any(sig in bw_lower for sig in clinical_signals):
            # The window is the policy for this drug. Per-field groups would
            # only pull text from OTHER drugs (different renewal criteria,
            # unrelated TB clauses, etc.) and waste ~1.5K tokens per call on
            # noise. Emit only the brand window - cuts total prompt size by
            # ~22% and removes cross-drug bleed risk.
            return f"[Formulary Brand Row - scoped to {brand}]\n{brand_window}"
        # Catalog-only window: discard and let Stage B run.
        brand_window = ""

    # Stage A'': multi-indication clinical policy windowing. Same idea as the
    # formulary brand-window, but scoped to the PsO indication section + the
    # cross-indication Continued Therapy section. Prevents bleed from CD / UC /
    # PsA / RA criteria that share the same document.
    if _is_multi_indication_clinical_policy(full_text):
        pso_section = _find_pso_indication_section(full_text)
        cont_section = _find_continued_therapy_section(full_text)
        specialty_section = _find_prescriber_specialties_section(full_text)
        ql_section = _find_quantity_limits_section(full_text)
        if pso_section:
            parts = [f"[Plaque Psoriasis Indication Section - PsO-scoped]\n{pso_section}"]
            if specialty_section:
                parts.append(
                    f"[Prescriber Specialties - includes specialist mapping "
                    f"for plaque psoriasis]\n{specialty_section}"
                )
            if ql_section:
                # Multi-indication policies often hold the QL block OUTSIDE the
                # PsO indication body; including it stops the LLM from defaulting
                # Quantity Limits to NA.
                parts.append(
                    f"[Quantity Limits Section - applies to plaque psoriasis]\n{ql_section}"
                )
            if cont_section:
                parts.append(
                    f"[Continued Therapy Section - applies to all indications "
                    f"including PsO]\n{cont_section}"
                )
            return "\n\n".join(parts)

    # Stage B: per-group span extraction (single-drug PA policies).
    # Inject dedicated section finds for the two highest-miss fields (Age and
    # Quantity Limits) so the per-group regex doesn't lose them when the
    # page-level filter is tight.
    age_section = _find_age_section(full_text)
    ql_section = _find_quantity_limits_section(full_text)
    sections: list[str] = []
    for group in FIELD_EVIDENCE_GROUPS:
        spans = _extract_group_spans(filtered_text, group, char_budget=per_group_budget)
        # Prepend the section-find text for Age / Quantity Limits so the LLM
        # sees it before any group-regex fragments.
        if group.label == "Age" and age_section:
            spans = f"{age_section}\n\n{spans}" if spans else age_section
        elif group.label == "Quantity Limits" and ql_section:
            spans = f"{ql_section}\n\n{spans}" if spans else ql_section
        if spans:
            sections.append(f"[{group.label}]\n{spans}")
        else:
            sections.append(f"[{group.label}]\n(no evidence found in policy)")
    return "\n\n".join(sections)


# ============================================================================
# Section 9 - Token-bucket rate limiter
# ============================================================================

class QuotaExhausted(Exception):
    """Daily quota exhausted. Pipeline checkpoints and exits cleanly."""


@dataclass
class _BucketState:
    capacity: float
    tokens: float
    last_refill: float
    refill_per_sec: float


class TokenBucket:
    """Async token bucket. acquire() blocks until 1 token is available."""

    def __init__(self, rpm: float = 30.0, burst: float = 5.0) -> None:
        if rpm <= 0:
            raise ValueError("rpm must be positive")
        self._state = _BucketState(
            capacity=float(burst),
            tokens=float(burst),
            last_refill=time.monotonic(),
            refill_per_sec=rpm / 60.0,
        )
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self._state.last_refill
                self._state.tokens = min(
                    self._state.capacity,
                    self._state.tokens + elapsed * self._state.refill_per_sec,
                )
                self._state.last_refill = now
                if self._state.tokens >= 1.0:
                    self._state.tokens -= 1.0
                    return
                deficit = 1.0 - self._state.tokens
                wait = deficit / self._state.refill_per_sec
            await asyncio.sleep(wait)


# ============================================================================
# Section 10 - LLM client (Groq / OpenAI-compatible host, Llama 3.3 70B)
# ============================================================================
# Uses the `openai` SDK pointed at Groq's OpenAI-compatible endpoint by
# default. Switch hosts by setting LLM_BASE_URL (e.g. Together AI). Caches
# successful responses to sqlite keyed by (file_id, brand, prompt_hash) so
# re-runs are free.

MAX_CONCURRENT = 2
DEFAULT_RPM = 4.0  # Conservative for Groq free-tier 12K TPM with ~10K-token calls.
RETRY_MAX = 6
RETRY_BASE_DELAY = 4.0


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def cache_key(file_id: str, brand: str, param: str, ph: str) -> str:
    return f"{file_id}::{brand}::{param}::{ph}"


def open_cache(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_cache (
            cache_key TEXT PRIMARY KEY,
            file_id TEXT NOT NULL,
            brand TEXT NOT NULL,
            param TEXT NOT NULL,
            prompt_hash TEXT NOT NULL,
            response_json TEXT NOT NULL,
            model TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_file_brand ON llm_cache(file_id, brand);")
    conn.commit()
    return conn


def _cache_get(conn: sqlite3.Connection, key: str) -> dict | None:
    row = conn.execute(
        "SELECT response_json FROM llm_cache WHERE cache_key = ?", (key,)
    ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return None


def _cache_put(
    conn: sqlite3.Connection, key: str, file_id: str, brand: str,
    param: str, ph: str, payload: dict, model: str,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO llm_cache
            (cache_key, file_id, brand, param, prompt_hash, response_json, model, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            key, file_id, brand, param, ph,
            json.dumps(payload, ensure_ascii=False),
            model,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()


@dataclass
class CallStats:
    cache_hits: int = 0
    api_calls: int = 0
    json_retries: int = 0
    rate_limit_retries: int = 0
    fallbacks_used: int = 0
    errors: int = 0
    quota_exhausted: bool = False
    keys_rotated: int = 0


_DAILY_QUOTA_MARKERS = (
    "per_day", "per day", "requests_per_day",
    "tokens_per_day", "daily quota",
)


def is_daily_quota_error(err: Exception) -> bool:
    text = str(err).lower()
    if "429" not in text and "rate" not in text and "quota" not in text:
        return False
    return any(marker in text for marker in _DAILY_QUOTA_MARKERS)


class LlmClient:
    """Async OpenAI-compatible LLM client with sqlite caching.

    Defaults target Groq's Llama 3.3 70B. Pass a different base_url/model to
    use Together AI, a local vLLM/Ollama endpoint, or any OpenAI-compatible
    server.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_keys: list[str] | None = None,
        conn: sqlite3.Connection,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        max_concurrent: int = MAX_CONCURRENT,
        rpm: float = DEFAULT_RPM,
        request_timeout: float = 300.0,
    ) -> None:
        try:
            from openai import AsyncOpenAI  # type: ignore
        except ImportError as e:
            raise RuntimeError(
                "openai>=1.0 is required. Install with: pip install openai"
            ) from e
        # Accept either a single key (back-compat) or a list of keys. The list
        # form lets the client rotate to a backup key when the primary hits a
        # rate-limit / daily-quota error.
        keys: list[str] = []
        if api_keys:
            keys = [k for k in api_keys if k]
        if api_key and api_key not in keys:
            keys.insert(0, api_key)
        if not keys:
            raise ValueError("LlmClient requires at least one API key")
        self._keys = keys
        self._key_idx = 0
        self._AsyncOpenAI = AsyncOpenAI
        self._base_url = base_url
        self._request_timeout = request_timeout
        self._client = self._AsyncOpenAI(
            api_key=self._keys[0],
            base_url=base_url,
            timeout=request_timeout,
            max_retries=5,  # SDK handles TPM holds + 429s with exponential backoff
        )
        self._conn = conn
        self._model = model
        self._sem = asyncio.Semaphore(max_concurrent)
        self._bucket = TokenBucket(rpm=rpm)
        self.stats = CallStats()

    def _rotate_key(self) -> bool:
        """Switch to the next API key. Returns True if a new key is now active,
        False if all keys are exhausted. Rebuilds the underlying AsyncOpenAI
        client so subsequent requests use the new credential.
        """
        if self._key_idx + 1 >= len(self._keys):
            return False
        self._key_idx += 1
        self._client = self._AsyncOpenAI(
            api_key=self._keys[self._key_idx],
            base_url=self._base_url,
            timeout=self._request_timeout,
            max_retries=5,
        )
        self.stats.keys_rotated += 1
        print(
            f"  [KEY ROTATION] Switched to key #{self._key_idx + 1}/{len(self._keys)}",
            flush=True,
        )
        return True

    async def extract_bundle(
        self,
        *,
        file_id: str,
        brand: str,
        prompt: str,
    ) -> dict[str, dict[str, str]]:
        ph = prompt_hash(prompt)
        key = cache_key(file_id, brand, "__bundle__", ph)
        cached = _cache_get(self._conn, key)
        if cached is not None:
            self.stats.cache_hits += 1
            return _coerce_bundle_shape(cached)
        parsed, ok = await self._call_json_with_retries(prompt)
        if not ok:
            self.stats.fallbacks_used += 1
            return empty_bundle_defaults()
        bundle = _coerce_bundle_shape(parsed)
        _cache_put(self._conn, key, file_id, brand, "__bundle__", ph, bundle, self._model)
        return bundle

    async def discover_brand_list(
        self,
        *,
        file_id: str,
        prompt: str,
    ) -> list[str]:
        """One LLM call that returns a list of drug brand names mentioned as
        covered/non-covered agents in the policy. Used when no Submissions tab
        is available - makes the pipeline runnable on a bare PDF."""
        ph = prompt_hash(prompt)
        key = cache_key(file_id, "__discover__", "__brands__", ph)
        cached = _cache_get(self._conn, key)
        if cached is not None and isinstance(cached, dict) and "brands" in cached:
            self.stats.cache_hits += 1
            return [str(b) for b in cached["brands"]]
        parsed, ok = await self._call_json_with_retries(prompt)
        if not ok:
            self.stats.fallbacks_used += 1
            return []
        brands: list[str] = []
        if isinstance(parsed, dict):
            raw = parsed.get("brands") or parsed.get("Brands") or parsed.get("drugs")
            if isinstance(raw, list):
                brands = [str(b).strip() for b in raw if str(b).strip()]
        payload = {"brands": brands}
        _cache_put(self._conn, key, file_id, "__discover__", "__brands__", ph, payload, self._model)
        return brands

    async def _call_json_with_retries(self, prompt: str) -> tuple[Any, bool]:
        attempt = 0
        while attempt < RETRY_MAX:
            try:
                text = await self._generate(prompt, json_mode=True)
            except QuotaExhausted:
                # Try the next key before giving up. If none left, surface
                # QuotaExhausted so the pipeline can checkpoint and exit.
                if self._rotate_key():
                    attempt = 0
                    continue
                self.stats.quota_exhausted = True
                raise
            except Exception as e:
                if is_daily_quota_error(e):
                    if self._rotate_key():
                        attempt = 0
                        continue
                    self.stats.quota_exhausted = True
                    raise QuotaExhausted(str(e)) from e
                msg = str(e)
                msg_lc = msg.lower()
                # HTTP 413 = request too large for the model's TPM window.
                # Waiting will not help — the request size exceeds the per-minute
                # cap. Fail fast with a clear message instead of burning retries.
                if "413" in msg_lc or "request too large" in msg_lc or "reduce your message size" in msg_lc:
                    self.stats.errors += 1
                    print(f"  [PROMPT TOO LARGE] {msg[:300]}", flush=True)
                    return None, False
                if "429" in msg_lc or ("rate" in msg_lc and "limit" in msg_lc):
                    # Per-minute 429: back off on the current key. After the
                    # last attempt, try rotating to a backup key as a final
                    # rescue before giving up.
                    self.stats.rate_limit_retries += 1
                    if attempt + 1 >= RETRY_MAX:
                        if self._rotate_key():
                            attempt = 0
                            continue
                    delay = RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0, 0.5)
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue
                self.stats.errors += 1
                return None, False
            self.stats.api_calls += 1
            parsed = _try_parse_json(text)
            if parsed is not None:
                return parsed, True
            self.stats.json_retries += 1
            stricter = prompt + "\n\nReturn ONLY valid JSON. No prose. No markdown fences."
            try:
                text2 = await self._generate(stricter, json_mode=True)
            except QuotaExhausted:
                if self._rotate_key():
                    try:
                        text2 = await self._generate(stricter, json_mode=True)
                    except Exception:
                        self.stats.errors += 1
                        return None, False
                else:
                    self.stats.quota_exhausted = True
                    raise
            except Exception:
                self.stats.errors += 1
                return None, False
            self.stats.api_calls += 1
            parsed2 = _try_parse_json(text2)
            if parsed2 is not None:
                return parsed2, True
            return None, False
        return None, False

    async def _generate(self, prompt: str, *, json_mode: bool) -> str:
        await self._bucket.acquire()
        async with self._sem:
            kwargs: dict[str, Any] = {
                "model": self._model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.0,
            }
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            resp = await self._client.chat.completions.create(**kwargs)
        if not resp.choices:
            return ""
        msg = resp.choices[0].message
        return (msg.content or "").strip()


def _try_parse_json(text: str) -> Any | None:
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        # Salvage: find the outermost {...} block.
        start = s.find("{")
        end = s.rfind("}")
        if 0 <= start < end:
            try:
                return json.loads(s[start: end + 1])
            except json.JSONDecodeError:
                return None
        return None


def _stringify(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return str(v)


_CONFIDENCE_LEVELS: frozenset[str] = frozenset({"high", "medium", "low"})


def _coerce_confidence(v: Any) -> str:
    """Normalize a model-supplied confidence value to one of {high, medium, low,
    unknown}. Anything missing / unparseable becomes 'unknown' so downstream
    consumers can distinguish 'model said it didn't know' (low) from 'the field
    was not present at all' (unknown, e.g. cached responses from before the
    schema added this field)."""
    if v is None:
        return "unknown"
    s = str(v).strip().lower()
    if not s:
        return "unknown"
    if s in _CONFIDENCE_LEVELS:
        return s
    # Tolerate a few common variants the model might emit.
    if s in ("hi", "high confidence"):
        return "high"
    if s in ("med", "mid", "moderate"):
        return "medium"
    if s in ("lo", "uncertain", "unsure"):
        return "low"
    return "unknown"


def _coerce_bundle_shape(parsed: Any) -> dict[str, dict[str, str]]:
    if not isinstance(parsed, dict):
        return empty_bundle_defaults()
    inner = parsed.get("params") if isinstance(parsed.get("params"), dict) else parsed
    out: dict[str, dict[str, str]] = {}
    for name in BUNDLE_PARAM_ORDER:
        entry = inner.get(name) if isinstance(inner, dict) else None
        if isinstance(entry, dict):
            out[name] = {
                "value": _stringify(entry.get("value", PARAMS[name].default)),
                "evidence": _stringify(entry.get("evidence", "")),
                "confidence": _coerce_confidence(entry.get("confidence")),
            }
        elif entry is None:
            out[name] = {"value": PARAMS[name].default, "evidence": "", "confidence": "unknown"}
        else:
            out[name] = {"value": _stringify(entry), "evidence": "", "confidence": "unknown"}
    return validate_bundle_values(out)


# Allowed-value validators per field. The LLM is told the schema in-prompt;
# this layer catches hallucinations (e.g. binary field returns "Required",
# verbatim-text field returns "Yes") and coerces them to safe values.

_YES_NO_NA_FIELDS = (
    "Step through-Phototherapy",
    "TB Test required",
    "Reauthorization Required",
)
_STEP_COUNT_FIELDS = (
    "Number of Steps through Brands",
    "Number of Steps through Generic",
)
_VERBATIM_TEXT_FIELDS = (
    "Step Therapy Requirements Documented in Policy",
    "Reauthorization Requirements Documented in Policy",
    "Quantity Limits",  # also accepts 'No' / 'NA'
)
_DURATION_FIELDS = (
    "Initial Authorization Duration(in-months)",
    "Reauthorization Duration(in-months)",
)


def _coerce_yes_no_na(v: str, default: str) -> str:
    s = v.strip().lower()
    if s == "yes":
        return "Yes"
    if s == "no":
        return "No"
    if s in ("", "na", "n/a", "none", "null", "nan"):
        return "NA"
    # Hallucinated value (e.g. "Required" / "Not specified"). Fall back to default.
    return default


def _coerce_step_count(v: str, default: str) -> str:
    s = v.strip()
    if re.fullmatch(r"[1-9]\d?", s):
        return s
    sl = s.lower()
    if sl == "no":
        return "No"
    if sl in ("", "na", "n/a", "none", "null", "nan", "0"):
        return "NA"
    # If the LLM wrote "two" instead of "2", or anything else, fall back to default.
    return default


def _coerce_duration(v: str, default: str) -> str:
    s = v.strip()
    if re.fullmatch(r"\d{1,3}", s):
        return s
    sl = s.lower()
    if sl == "unspecified":
        return "Unspecified"
    if sl in ("", "na", "n/a", "none", "null", "nan"):
        return "NA"
    # Extract leading integer if present (e.g. "12 months").
    m = re.match(r"(\d{1,3})", s)
    if m:
        return m.group(1)
    return default


def _coerce_age(v: str) -> str:
    s = v.strip()
    if not s or s.lower() in ("na", "n/a", "none", "null", "nan"):
        return "NA"
    # The deferred-to-FDA marker is allowed; postprocess substitutes it.
    if is_deferred_to_label(s):
        return "FDA approved age"
    # Numeric threshold like ">=18" or "18".
    m = re.search(r"\d+", s)
    if m:
        return s if ">=" in s else f">={m.group(0)}"
    return "NA"


def _coerce_specialist_types(v: str) -> str:
    s = v.strip()
    if not s or s.lower() in ("na", "n/a", "none", "null", "nan", "no"):
        return "NA"
    return s  # accept the model's semicolon-separated list as-is


def _coerce_verbatim_text(v: str, default: str, *, allow_no: bool = False) -> str:
    s = v.strip()
    sl = s.lower()
    if sl in ("", "na", "n/a", "none", "null", "nan"):
        return "NA"
    if allow_no and sl == "no":
        return "No"
    # Reject "Yes" / "Required" - these are not valid verbatim quotes.
    if sl in ("yes", "no", "required", "not required", "true", "false"):
        return default
    return s


def validate_bundle_values(bundle: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """Coerce out-of-schema values to safe defaults. Caches the original raw
    value under 'raw' so the diagnostics file can show what was rejected."""
    for name, entry in bundle.items():
        raw = entry.get("value", "")
        default = PARAMS[name].default
        if name == "Age":
            entry["value"] = _coerce_age(raw)
        elif name in _YES_NO_NA_FIELDS:
            entry["value"] = _coerce_yes_no_na(raw, default)
        elif name in _STEP_COUNT_FIELDS:
            entry["value"] = _coerce_step_count(raw, default)
        elif name in _DURATION_FIELDS:
            entry["value"] = _coerce_duration(raw, default)
        elif name == "Specialist Types":
            entry["value"] = _coerce_specialist_types(raw)
        elif name == "Quantity Limits":
            entry["value"] = _coerce_verbatim_text(raw, default, allow_no=True)
        elif name in _VERBATIM_TEXT_FIELDS:
            entry["value"] = _coerce_verbatim_text(raw, default, allow_no=False)
    return bundle


# ============================================================================
# Section 11 - Pipeline orchestrator
# ============================================================================

@dataclass
class SubmissionRow:
    filename: str
    brand: str


@dataclass
class PipelineRow:
    filename: str
    brand: str
    values: dict[str, str]
    citations: dict[str, dict[str, str]] = field(default_factory=dict)
    verification: dict[str, str] = field(default_factory=dict)
    access_score: int = 0
    access_breakdown: dict[str, Any] = field(default_factory=dict)
    absent_in_pdf: bool = False
    excluded_hint: bool = False
    # One of: "deferred-pa" | "excluded" | "formulary-book" |
    # "multi-indication" | "single-brand-pa" | "" (unclassified, e.g. absent row).
    # Drives retrieval, prompt selection, and post-processing.
    template: str = ""
    # True when the row was filled without invoking the LLM
    # (deferred-pa short-circuit or absent_brand_row).
    llm_skipped: bool = False

    def as_csv_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"Filename": self.filename, "Brand": self.brand}
        d.update(self.values)
        d["Access Score"] = self.access_score
        return {col: d.get(col, "") for col in SUBMISSION_COLUMNS}


# Ordered short-circuit classifier. Reuses existing detectors only — no new
# regex. Used by extract_one_brand to pick the retrieval path, prompt size,
# and post-processing. Brand-agnostic: no brand-name table is consulted.
TEMPLATE_TAGS = (
    "deferred-pa",      # Cigna PSM "Approve <brand> ... 1 year" deferral
    "excluded",         # brand is non-formulary / explicitly excluded
    "formulary-book",   # large multi-drug formulary
    "multi-indication", # PsO + >=2 other indications share one clinical policy
    "single-brand-pa",  # everything else (default)
)


def _classify_template(pdf_text: str, brand: str) -> str:
    # Order matters: more specific structural signals before brand-presence
    # heuristics. is_excluded_from_formulary uses a brand-near-negative-phrase
    # window that over-fires on conditional "not medically necessary for
    # members who do not meet" language found in normal PA policies. Putting
    # structural detectors (formulary book, multi-indication) ahead of it
    # keeps that false-positive out of the template tag.
    if detect_deferred_pa_clause(pdf_text, brand):
        return "deferred-pa"
    if _is_formulary_book(pdf_text):
        return "formulary-book"
    if _is_multi_indication_clinical_policy(pdf_text):
        return "multi-indication"
    if is_excluded_from_formulary(pdf_text, brand):
        return "excluded"
    return "single-brand-pa"


def load_submission_rows(xlsx_path: Path) -> list[SubmissionRow]:
    try:
        import openpyxl  # type: ignore
    except ImportError as e:
        raise RuntimeError(
            "openpyxl is required. Install with: pip install openpyxl"
        ) from e
    wb = openpyxl.load_workbook(str(xlsx_path), data_only=True)
    ws = wb["Submissions"]
    rows: list[SubmissionRow] = []
    seen: set[tuple[str, str]] = set()
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == 0:
            continue
        if not row or not row[0] or not row[1]:
            continue
        filename = str(row[0]).strip()
        brand = str(row[1]).strip()
        key = (filename, brand)
        if key in seen:
            continue
        seen.add(key)
        rows.append(SubmissionRow(filename=filename, brand=brand))
    return rows


async def extract_one_brand(
    client: LlmClient,
    pdf: PdfDoc,
    brand: str,
    *,
    max_policy_chars: int = 22_000,
    max_context_chars: int = 8_000,
    compact_prompt: bool = False,
    field_labeled: bool = True,
    extra_brands: Iterable[str] = (),
    refill_na: bool = False,
    refill_min_na: int = 4,
    refill_min_chars: int = 50_000,
) -> PipelineRow:
    canonical = normalize_brand(brand) or brand.upper()
    excluded = is_excluded_from_formulary(pdf.text, canonical)
    template = _classify_template(pdf.text, canonical)

    # Deterministic short-circuit. When the PDF's only brand-specific clause is
    # a deferring sentence ("Approve <brand> ... 1 year for continuing therapy ...
    # meets standard <brand> PA Policy criteria"), fix_deferred_brand_clause
    # already produces the canonical field values. Skip the LLM entirely.
    if template == "deferred-pa":
        defaults = empty_bundle_defaults()
        values = {name: defaults[name]["value"] for name in BUNDLE_PARAM_ORDER}
        # fix_deferred_brand_clause seeds Age from the FDA table when it's NA.
        apply_all(values, brand=canonical, pdf_text=pdf.text)
        clause = detect_deferred_pa_clause(pdf.text, canonical)
        bundle = {
            name: {"value": values[name], "evidence": clause, "confidence": "high"}
            for name in BUNDLE_PARAM_ORDER
        }
        verification = verify_bundle(bundle, pdf.text)
        breakdown = score_with_breakdown(
            values, excluded=excluded, fda_label_age=fda_age_for(canonical),
        )
        return PipelineRow(
            filename=pdf.file_id,
            brand=canonical,
            values=values,
            citations=bundle,
            verification={n: v.mode for n, v in verification.items()},
            access_score=int(breakdown["score"]),
            access_breakdown=breakdown,
            absent_in_pdf=False,
            excluded_hint=excluded,
            template=template,
            llm_skipped=True,
        )

    field_labeled_evidence = ""
    if field_labeled and pdf.pages:
        # Two-stage retrieval: page-index filter -> per-field span extraction,
        # then assemble field-labeled prompt sections. The bundle prompt drops
        # the unlabeled "FULL POLICY" dump entirely when this is set.
        # Hard ceiling so the assembled evidence stays under the model TPM.
        # Large PDFs (>50K chars) trigger a wider window so a deeply-buried
        # PsO clause (e.g. SILIQ at offset ~115K of 154K) doesn't fall outside
        # the page-filter selection. The wider window costs ~6-8K extra tokens
        # per call; rotation across keys absorbs the TPM hit.
        is_large = len(pdf.text) >= 50_000
        evidence_cap = 20_000 if is_large else 11_000
        page_filter_cap = 60_000 if is_large else 30_000
        evidence_budget = min(evidence_cap, max_policy_chars + 1_500)
        per_group = max(700, evidence_budget // 12)
        field_labeled_evidence = build_field_labeled_evidence(
            pdf.pages, canonical,
            extra_brands=extra_brands,
            page_filter_chars=min(page_filter_cap, max_policy_chars * 3),
            per_group_budget=per_group,
        )
        # Final guard: trim if assembled block overshot the budget.
        if len(field_labeled_evidence) > evidence_budget:
            field_labeled_evidence = field_labeled_evidence[:evidence_budget] + "\n[truncated]"
        focused = ""  # not used when field_labeled_evidence is non-empty
    else:
        # Legacy single-block focused excerpt (kept as fallback).
        focused = build_focused_policy_excerpt(
            pdf.text, canonical, max_chars=max_policy_chars,
        )

    builder = build_compact_bundle_prompt if compact_prompt else build_bundle_prompt
    prompt = builder(
        brand=canonical,
        pdf_text=focused,
        brand_context="",
        fda_label_age=fda_age_for(canonical),
        excluded_hint=excluded,
        max_policy_chars=max_policy_chars,
        max_context_chars=max_context_chars,
        field_labeled_evidence=field_labeled_evidence,
    )
    bundle = await client.extract_bundle(
        file_id=pdf.file_id,
        brand=canonical,
        prompt=prompt,
    )

    # 2-pass NA-refill: when a large-PDF row comes back with many NA fields,
    # the first pass likely missed evidence buried deep in the document.
    # Re-ask the model with the same evidence but a directive that surfaces
    # the gap. Cached independently — re-runs are free.
    if (refill_na
            and field_labeled_evidence
            and len(pdf.text) >= refill_min_chars):
        na_fields = _bundle_na_fields(bundle)
        if len(na_fields) >= refill_min_na:
            prior_values = {name: bundle[name].get("value", "NA")
                            for name in BUNDLE_PARAM_ORDER}
            refill_prompt = build_refill_prompt(
                brand=canonical,
                na_field_names=na_fields,
                fda_label_age=fda_age_for(canonical),
                excluded_hint=excluded,
                field_labeled_evidence=field_labeled_evidence,
                previous_values=prior_values,
            )
            refill_bundle = await client.extract_bundle(
                file_id=pdf.file_id,
                brand=canonical,
                prompt=refill_prompt,
            )
            for name in na_fields:
                rv = refill_bundle.get(name) or {}
                if not isinstance(rv, dict):
                    continue
                rv_val = str(rv.get("value", "")).strip()
                if rv_val and rv_val.upper() != "NA":
                    bundle[name] = rv

    verification = verify_bundle(bundle, pdf.text)
    values = {name: bundle[name]["value"] for name in BUNDLE_PARAM_ORDER}
    apply_all(values, brand=canonical, pdf_text=pdf.text)
    breakdown = score_with_breakdown(
        values,
        excluded=excluded,
        fda_label_age=fda_age_for(canonical),
    )
    return PipelineRow(
        filename=pdf.file_id,
        brand=canonical,
        values=values,
        citations=bundle,
        verification={n: v.mode for n, v in verification.items()},
        access_score=int(breakdown["score"]),
        access_breakdown=breakdown,
        absent_in_pdf=False,
        excluded_hint=excluded,
        template=template,
        llm_skipped=False,
    )


def _verify_summary(verification: dict[str, str]) -> str:
    if not verification:
        return "-"
    counts: dict[str, int] = {}
    for mode in verification.values():
        counts[mode] = counts.get(mode, 0) + 1
    return "".join(f"{k[0]}{v}" for k, v in sorted(counts.items()))


def write_result_csv(rows: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SUBMISSION_COLUMNS)
        writer.writeheader()
        for r in rows:
            writer.writerow({col: r.get(col, "") for col in SUBMISSION_COLUMNS})


def _confidence_summary(citations: dict[str, dict[str, str]]) -> dict[str, int]:
    """Roll-up of per-field confidence levels for the row (excludes 'unknown'
    sentinel from cached responses without the field)."""
    counts: dict[str, int] = {"high": 0, "medium": 0, "low": 0, "unknown": 0}
    for v in citations.values():
        c = v.get("confidence", "unknown") if isinstance(v, dict) else "unknown"
        if c not in counts:
            c = "unknown"
        counts[c] += 1
    return counts


def _write_diagnostics(rows: list[PipelineRow], path: Path) -> None:
    payload = [
        {
            "filename": r.filename,
            "brand": r.brand,
            "absent_in_pdf": r.absent_in_pdf,
            "excluded_hint": r.excluded_hint,
            "template": r.template,
            "llm_skipped": r.llm_skipped,
            "access_score_bucketed": r.access_score,
            "access_score_raw": r.access_breakdown.get("raw_score"),
            "access_deltas": r.access_breakdown.get("deltas", {}),
            "score_contributions": r.access_breakdown.get("contributions", []),
            "no_policy_override": r.access_breakdown.get("no_policy_override", False),
            "verification": r.verification,
            "confidence_summary": _confidence_summary(r.citations),
            "citations": {
                k: {
                    "value": v.get("value", ""),
                    "evidence": (v.get("evidence", "") or "")[:240],
                    "confidence": v.get("confidence", "unknown"),
                }
                for k, v in r.citations.items()
            },
        }
        for r in rows
    ]
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _select_diverse(rows: list[SubmissionRow], n: int) -> list[SubmissionRow]:
    """Round-robin across brands so a small sample still covers the rare ones.
    Within a brand, preserve original ordering (Submissions-tab order)."""
    by_brand: dict[str, list[SubmissionRow]] = {}
    for r in rows:
        by_brand.setdefault(r.brand, []).append(r)
    queues = list(by_brand.values())
    out: list[SubmissionRow] = []
    while queues and len(out) < n:
        for q in list(queues):
            if not q:
                queues.remove(q)
                continue
            out.append(q.pop(0))
            if len(out) >= n:
                break
    return out


async def run_pipeline(
    *,
    pdf_dir: Path,
    xlsx_path: Path,
    output_path: Path,
    cache_db: Path,
    base_url: str,
    model: str,
    max_concurrent: int,
    rpm: float,
    progress: bool,
    max_rows: int | None = None,
    diverse: bool = False,
    max_policy_chars: int = 22_000,
    max_context_chars: int = 8_000,
    compact_prompt: bool = False,
    field_labeled: bool = True,
    auto_discover: bool = False,
    refill_na: bool = False,
) -> Path:
    """End-to-end: read Submissions tab, run per-PDF discovery + extraction,
    write result.csv + diagnostics.

    max_rows: cap the number of (Filename, Brand) rows processed (for
    validation runs). When `diverse` is True, select rows round-robin across
    brands so rare brands get included.
    """
    submission_rows = load_submission_rows(xlsx_path)
    if max_rows is not None:
        if diverse:
            submission_rows = _select_diverse(submission_rows, max_rows)
        else:
            submission_rows = submission_rows[:max_rows]
    required_by_file: dict[str, set[str]] = {}
    # Dynamic brand vocabulary: every unique brand string from the Submissions
    # tab. Passed to discover_brands so even brands not in our canonical list
    # (e.g. a new biologic in the hidden test set) get found in the PDF.
    submission_brand_set: set[str] = set()
    for r in submission_rows:
        required_by_file.setdefault(r.filename, set()).add(
            normalize_brand(r.brand) or r.brand.upper()
        )
        submission_brand_set.add(r.brand)

    api_keys = get_api_keys()
    if not api_keys:
        raise RuntimeError(
            "No LLM API key found. Set GROQ_API_KEY (or LLM_API_KEY) env var."
        )
    if len(api_keys) > 1:
        print(f"Keys loaded: {len(api_keys)} (will rotate on rate-limit / quota errors)")
    conn = open_cache(cache_db)
    client = LlmClient(
        api_keys=api_keys,
        conn=conn,
        base_url=base_url,
        model=model,
        max_concurrent=max_concurrent,
        rpm=rpm,
    )

    filenames = sorted(required_by_file.keys())
    output_rows: list[PipelineRow] = []
    quota_hit = False

    try:
        for fidx, fname in enumerate(filenames, start=1):
            pdf_path = pdf_dir / fname
            if not pdf_path.exists():
                if progress:
                    print(f"[{fidx}/{len(filenames)}] SKIP missing: {fname}")
                # Still emit the required rows as absent.
                for brand in sorted(required_by_file.get(fname, set())):
                    output_rows.append(_make_absent_row(fname, brand))
                continue
            try:
                pdf = extract_pdf(pdf_path)
            except Exception as e:
                if progress:
                    print(f"[{fidx}/{len(filenames)}] PDF read failed for {fname}: {e}")
                for brand in sorted(required_by_file.get(fname, set())):
                    output_rows.append(_make_absent_row(fname, brand))
                continue

            discovered = set(discover_brands(
                pdf.text, extra_brands=submission_brand_set
            )) - CONVENTIONAL_AGENTS

            # Optional: ask the LLM to enumerate brands present in the PDF.
            # Adds 1 call per PDF; results join `discovered` and (when no
            # Submissions tab is provided) become the emit set.
            auto_discovered: list[str] = []
            if auto_discover:
                try:
                    auto_discovered = await auto_discover_brands(client, pdf)
                    discovered |= set(auto_discovered) - CONVENTIONAL_AGENTS
                except QuotaExhausted:
                    print(
                        "\n*** Daily quota exhausted during brand discovery. "
                        f"Wrote {len(output_rows)} rows so far. Resume after quota reset.\n"
                    )
                    quota_hit = True
                    break

            required = required_by_file.get(fname, set())
            # When auto-discovery is on AND the Submissions tab is empty for
            # this file, fall back to extracting every brand the LLM found.
            if not required and auto_discover:
                required = set(auto_discovered)
            brands_to_emit = sorted(required)

            if progress:
                tag = f" auto={len(auto_discovered)}" if auto_discover else ""
                print(
                    f"[{fidx}/{len(filenames)}] {fname}  "
                    f"discovered={len(discovered)}{tag} required={len(required)}"
                )

            for brand in brands_to_emit:
                if quota_hit:
                    output_rows.append(_make_absent_row(fname, brand))
                    continue
                try:
                    if brand not in discovered:
                        row = _make_absent_row(fname, brand)
                    else:
                        row = await extract_one_brand(
                            client, pdf, brand,
                            max_policy_chars=max_policy_chars,
                            max_context_chars=max_context_chars,
                            compact_prompt=compact_prompt,
                            field_labeled=field_labeled,
                            extra_brands=submission_brand_set,
                            refill_na=refill_na,
                        )
                except QuotaExhausted:
                    print(
                        "\n*** Daily quota exhausted. "
                        f"Wrote {len(output_rows)} rows so far. Re-run after "
                        "the quota resets - the sqlite cache makes resume idempotent.\n"
                    )
                    quota_hit = True
                    output_rows.append(_make_absent_row(fname, brand))
                    continue
                output_rows.append(row)
                if progress:
                    v_summary = _verify_summary(row.verification)
                    flag = "  ABSENT" if row.absent_in_pdf else (
                        "  EXCL" if row.excluded_hint else ""
                    )
                    print(
                        f"    -> {brand:<14s} score={row.access_score:3d} "
                        f"cite={v_summary}{flag}  stats={client.stats}"
                    )
    finally:
        write_result_csv([r.as_csv_dict() for r in output_rows], output_path)
        _write_diagnostics(output_rows, output_path.with_suffix(".diagnostics.json"))
        conn.close()

    if progress:
        print(f"\nFinal: {len(output_rows)} rows -> {output_path}")
        print(f"Diagnostics -> {output_path.with_suffix('.diagnostics.json')}")
        print(f"Client stats: {client.stats}")
        if quota_hit:
            print("Exit reason: daily quota exhausted.")
    return output_path


def _make_absent_row(filename: str, brand: str) -> PipelineRow:
    d = absent_brand_row(filename, brand)
    values = {k: v for k, v in d.items()
              if k not in ("Filename", "Brand") and not k.startswith("_")}
    breakdown = score_with_breakdown(values, fda_label_age=fda_age_for(brand))
    return PipelineRow(
        filename=filename,
        brand=brand,
        values=values,
        citations={},
        verification={},
        access_score=int(breakdown["score"]),
        access_breakdown=breakdown,
        absent_in_pdf=True,
    )


# ============================================================================
# Section 12 - Self-test (no API calls)
# ============================================================================
# Deterministic-only checks. Run with `python main.py --selftest`.

def _selftest() -> int:
    failures: list[str] = []

    def check(name: str, actual, expected) -> None:
        ok = actual == expected
        status = "PASS" if ok else "FAIL"
        print(f"  [{status}] {name}: expected={expected!r} actual={actual!r}")
        if not ok:
            failures.append(name)

    print("\n-- bucketing --")
    check("bucket(0) -> 0", bucket_score(0), 0)
    check("bucket(12) -> 0 (closer to 0)", bucket_score(12), 0)
    check("bucket(13) -> 25", bucket_score(13), 25)
    check("bucket(37) -> 25", bucket_score(37), 25)
    check("bucket(38) -> 50", bucket_score(38), 50)
    check("bucket(50) -> 50", bucket_score(50), 50)
    check("bucket(63) -> 75", bucket_score(63), 75)
    check("bucket(100) -> 100", bucket_score(100), 100)
    check("bucket(150 clamps) -> 100", bucket_score(150), 100)

    print("\n-- permissive policy --")
    permissive = {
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
    # raw = 50 + 20 bonus + 5 unspec = 75 -> bucketed 75
    check("permissive -> 75 bucket", score(permissive), 75)

    print("\n-- restrictive policy --")
    restrictive = {
        "Age": ">=18",
        "Number of Steps through Brands": "2",
        "Number of Steps through Generic": "1",
        "Step through-Phototherapy": "Yes",
        "TB Test required": "Yes",
        "Initial Authorization Duration(in-months)": "6",
        "Reauthorization Duration(in-months)": "6",
        "Specialist Types": "Dermatologist",
        "Quantity Limits": "180 days supply",
    }
    # raw = 50 -5 -20 -5 -10 -5 -5 -5 -5 -5 = -15 -> clamp 0 -> bucket 0
    check("restrictive -> 0 bucket", score(restrictive), 0)

    print("\n-- reference example (Reference tab worked) --")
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
    br = score_with_breakdown(reference)
    print(f"    reference breakdown: raw_score={br['raw_score']} bucketed={br['score']}")
    check("reference raw in [5, 30]", 5 <= br["raw_score"] <= 30, True)
    check("reference bucketed in {0, 25}", br["score"] in (0, 25), True)

    print("\n-- Delphi calibration anchors (lock the weights against drift) --")
    # Three anchor rows mirroring real corpus rows. If anyone retunes the
    # rubric weights, these break first.
    #
    # TOUGH anchor: 176207-4867884.pdf TREMFYA shape — stacked penalties
    # (generic step + specialist + TB) with no offsetting bonus.
    tough = {
        "Age": ">=18",
        "Step Therapy Requirements Documented in Policy": "Trial of an alternative agent required.",
        "Number of Steps through Brands": "NA",
        "Number of Steps through Generic": "1",
        "Step through-Phototherapy": "No",
        "TB Test required": "Yes",
        "Quantity Limits": "NA",
        "Specialist Types": "Dermatologist",
        "Initial Authorization Duration(in-months)": "12",
        "Reauthorization Duration(in-months)": "12",
        "Reauthorization Required": "Yes",
        "Reauthorization Requirements Documented in Policy": "Documented clinical improvement.",
    }
    br_tough = score_with_breakdown(tough, fda_label_age=">=18")
    check("Delphi tough anchor: bucket = 25",
          br_tough["score"], 25)
    check("Delphi tough anchor: raw in [25, 45]",
          25 <= br_tough["raw_score"] <= 45, True)

    # MIDDLE anchor: 148593-4960549.pdf STELARA shape — single specialty penalty
    # cancels an initial-auth Unspecified bonus, landing on the anchor.
    middle = {
        "Age": ">=6",
        "Step Therapy Requirements Documented in Policy":
            "Plaque Psoriasis criteria: confirmed by a dermatologist.",
        "Number of Steps through Brands": "NA",
        "Number of Steps through Generic": "NA",
        "Step through-Phototherapy": "NA",
        "TB Test required": "NA",
        "Quantity Limits": "NA",
        "Specialist Types": "Dermatologist",
        "Initial Authorization Duration(in-months)": "Unspecified",
        "Reauthorization Duration(in-months)": "NA",
        "Reauthorization Required": "Yes",
        "Reauthorization Requirements Documented in Policy": "Continued response required.",
    }
    br_middle = score_with_breakdown(middle, fda_label_age=">=6")
    check("Delphi middle anchor: bucket = 50",
          br_middle["score"], 50)

    # PERMISSIVE anchor: synthetic shape that would score 75 by raw rubric
    # arithmetic, with non-NA verbatim text fields preventing the no_policy
    # override. Locks the no_steps_bonus path.
    permissive_anchor = {
        "Age": "FDA approved age",
        "Step Therapy Requirements Documented in Policy":
            "No step therapy required.",
        "Number of Steps through Brands": "NA",
        "Number of Steps through Generic": "NA",
        "Step through-Phototherapy": "No",
        "TB Test required": "No",
        "Quantity Limits": "No",
        "Specialist Types": "NA",
        "Initial Authorization Duration(in-months)": "Unspecified",
        "Reauthorization Duration(in-months)": "NA",
        "Reauthorization Required": "Yes",
        "Reauthorization Requirements Documented in Policy":
            "Continued response required.",
    }
    br_perm = score_with_breakdown(permissive_anchor)
    check("Delphi permissive anchor: bucket >= 75",
          br_perm["score"] >= 75, True)

    # CORPUS GAP DOCUMENTED: when *every* verbatim text field is NA AND every
    # binary lands at NA/No, is_no_policy() force-zeroes the row even though
    # the field arithmetic would otherwise hit 75. This is intentional — that
    # signature is indistinguishable from "brand absent / no payer access" —
    # but it means no truly permissive policy can score above 0 unless the
    # extractor preserves at least one explicit "no restriction" verbatim
    # quote. This test pins that behavior so a future override change can't
    # silently flip 33 corpus rows from 0 to 75.
    permissive_silent = dict(permissive_anchor)
    permissive_silent["Step Therapy Requirements Documented in Policy"] = "NA"
    permissive_silent["Reauthorization Requirements Documented in Policy"] = "NA"
    permissive_silent["Reauthorization Required"] = "No"
    br_silent = score_with_breakdown(permissive_silent)
    check("Delphi permissive-but-silent: no_policy_override engages",
          br_silent["no_policy_override"], True)
    check("Delphi permissive-but-silent: forced to 0",
          br_silent["score"], 0)

    print("\n-- score contributions: per-param explainability --")
    contribs = br["contributions"]
    check("contributions is list of 11 entries", len(contribs), 11)
    check("contributions sum to raw_total",
          sum(c["delta"] for c in contribs), br["raw_total"])
    by_param = {c["param"]: c for c in contribs}
    check("anchor contribution = 50",
          by_param["Anchor (FDA parity)"]["delta"], 50)
    check("Quantity Limits contribution carries value",
          by_param["Quantity Limits"]["value"],
          "Quantity Level Limit: 4 vials per 12 weeks")
    check("Number of Steps through Brands reason mentions branded",
          "branded" in by_param["Number of Steps through Brands"]["reason"].lower(), True)
    # Per-param explainability for an absent / excluded brand
    absent = absent_brand_row("dummy.pdf", "STELARA")
    absent_values = {k: v for k, v in absent.items()
                     if k not in ("Filename", "Brand") and not k.startswith("_")}
    br_absent = score_with_breakdown(absent_values, fda_label_age=fda_age_for("STELARA"))
    check("absent row: no_policy_override is True",
          br_absent["no_policy_override"], True)
    check("absent row: bucketed score = 0", br_absent["score"], 0)
    check("absent row: contributions still emitted",
          len(br_absent["contributions"]), 11)

    print("\n-- postprocess: reauth required derivation --")
    p = {
        "Reauthorization Duration(in-months)": "NA",
        "Reauthorization Requirements Documented in Policy": "NA",
        "Reauthorization Required": "No",
    }
    fix_reauth_required(p)
    check("both NA -> No", p["Reauthorization Required"], "No")
    p = {
        "Reauthorization Duration(in-months)": "12",
        "Reauthorization Requirements Documented in Policy": "NA",
        "Reauthorization Required": "No",
    }
    fix_reauth_required(p)
    check("duration non-NA -> Yes", p["Reauthorization Required"], "Yes")

    print("\n-- postprocess: initial auth duration --")
    p = {"Initial Authorization Duration(in-months)": "NA"}
    fix_initial_auth_duration(p)
    check("NA -> Unspecified", p["Initial Authorization Duration(in-months)"], "Unspecified")

    print("\n-- postprocess: reauth duration consistency --")
    p = {"Reauthorization Required": "Yes", "Reauthorization Duration(in-months)": "NA"}
    fix_reauth_duration_consistency(p)
    check("Required=Yes + Dur=NA -> Unspecified", p["Reauthorization Duration(in-months)"], "Unspecified")
    p = {"Reauthorization Required": "No", "Reauthorization Duration(in-months)": "12"}
    fix_reauth_duration_consistency(p)
    check("Required=No -> Duration=NA", p["Reauthorization Duration(in-months)"], "NA")

    print("\n-- postprocess: step count consistency --")
    p = {
        "Step Therapy Requirements Documented in Policy": "NA",
        "Number of Steps through Brands": None,
        "Number of Steps through Generic": None,
        "Step through-Phototherapy": None,
    }
    fix_step_count_consistency(p)
    check("no step text -> brands NA", p["Number of Steps through Brands"], "NA")
    check("no step text -> generic NA", p["Number of Steps through Generic"], "NA")
    check("no step text -> photo NA", p["Step through-Phototherapy"], "NA")

    print("\n-- postprocess: deferred-PA brand clause --")
    # Cigna Inflammatory Conditions PSM-policy template. ENBREL row 269830-4591538.
    deferring_pdf = (
        "...some neighbouring drug section with step-therapy quotes...\n"
        "Enbrel\n"
        "All Conditions.  Approve Enbrel (initial therapy for a duration as "
        "directed or 1 year for a patient continuing therapy) if the patient "
        "meets the standard Inflammatory Conditions - Enbrel Prior\n"
        "Authorization Policy criteria.\n"
        "Humira (NDCs starting with 00074) ...\n"
    )
    # Hallucinated bundle: LLM grabbed criteria from Cimzia/Cosentyx neighbours.
    bad_bundle = {
        "Age": ">=4",
        "Step Therapy Requirements Documented in Policy":
            "Patient has tried TWO of a tocilizumab subcutaneous product, Enbrel ...",
        "Number of Steps through Brands": "2",
        "Number of Steps through Generic": "NA",
        "Step through-Phototherapy": "NA",
        "TB Test required": "NA",
        "Quantity Limits": "NA",
        "Specialist Types": "Rheumatologist",
        "Initial Authorization Duration(in-months)": "3",
        "Reauthorization Duration(in-months)": "6",
        "Reauthorization Required": "Yes",
        "Reauthorization Requirements Documented in Policy":
            "Patient meets the standard Inflammatory Conditions - Cosentyx ...",
    }
    fixed = dict(bad_bundle)
    fix_deferred_brand_clause(fixed, "ENBREL", deferring_pdf)
    check("deferred-PA: Step Therapy -> NA",
          fixed["Step Therapy Requirements Documented in Policy"], "NA")
    check("deferred-PA: Number of Steps Brands -> NA",
          fixed["Number of Steps through Brands"], "NA")
    check("deferred-PA: Specialist Types -> NA",
          fixed["Specialist Types"], "NA")
    check("deferred-PA: Initial Auth -> NA",
          fixed["Initial Authorization Duration(in-months)"], "NA")
    check("deferred-PA: Reauth Duration -> 12",
          fixed["Reauthorization Duration(in-months)"], "12")
    check("deferred-PA: Reauth Required -> Yes",
          fixed["Reauthorization Required"], "Yes")
    check("deferred-PA: Age NOT touched by clause-fix",
          fixed["Age"], ">=4")
    check("deferred-PA: Reauth Requirements no longer names Cosentyx",
          "Cosentyx" not in fixed["Reauthorization Requirements Documented in Policy"], True)
    # No clause -> no override.
    unchanged = dict(bad_bundle)
    fix_deferred_brand_clause(unchanged, "ENBREL", "Some unrelated policy text.")
    check("no clause: Initial Auth untouched",
          unchanged["Initial Authorization Duration(in-months)"], "3")
    # Clause for a different brand -> no override.
    cross = dict(bad_bundle)
    fix_deferred_brand_clause(cross, "HUMIRA", deferring_pdf)
    check("brand mismatch: Initial Auth untouched",
          cross["Initial Authorization Duration(in-months)"], "3")
    # apply_all wiring: brand + pdf_text triggers it; full chain produces the
    # expected canonical values for the 269830-4591538 ENBREL row.
    chained = dict(bad_bundle)
    apply_all(chained, brand="ENBREL", pdf_text=deferring_pdf)
    check("apply_all: Initial -> Unspecified (NA + initial-auth fix)",
          chained["Initial Authorization Duration(in-months)"], "Unspecified")
    check("apply_all: Reauth Duration -> 12",
          chained["Reauthorization Duration(in-months)"], "12")
    check("apply_all: Step Therapy -> NA",
          chained["Step Therapy Requirements Documented in Policy"], "NA")

    print("\n-- template classifier matrix --")
    # Per-template fixtures: each tuple is (filename, brand, expected template).
    # Test runs only when the PDF is on disk so the suite stays usable from
    # cache-only environments (Kaggle scratch, etc.).
    TEMPLATE_FIXTURES = [
        ("269830-4591538.pdf", "ENBREL",  "deferred-pa"),
        ("283789-5060638.pdf", "ENBREL",  "formulary-book"),
        ("163262-4627017.pdf", "BIMZELX", "multi-indication"),
        ("167126-4508319.pdf", "TREMFYA", "single-brand-pa"),
    ]
    try:
        import fitz as _fitz  # type: ignore
    except ImportError:
        _fitz = None  # type: ignore[assignment]
    pdf_dir = default_pdf_dir()
    for fname, brand, expected in TEMPLATE_FIXTURES:
        path = pdf_dir / fname
        if _fitz is None or not path.exists():
            check(f"fixture-skip {fname}/{brand} ({expected})", True, True)
            continue
        text = "\n".join(p.get_text() for p in _fitz.open(str(path)))
        got = _classify_template(text, brand)
        check(f"{expected:<18} -> {fname} / {brand}", got, expected)

    # deferred-pa fixture: deterministic-only path must produce canonical row
    # without touching the LLM. Mirrors scripts/unittest_269830_enbrel.py.
    deferred_path = pdf_dir / "269830-4591538.pdf"
    if _fitz is not None and deferred_path.exists():
        text = "\n".join(p.get_text() for p in _fitz.open(str(deferred_path)))
        values = {n: empty_bundle_defaults()[n]["value"] for n in BUNDLE_PARAM_ORDER}
        apply_all(values, brand="ENBREL", pdf_text=text)
        check("deferred-pa fixture: Step Therapy NA",
              values["Step Therapy Requirements Documented in Policy"], "NA")
        check("deferred-pa fixture: Reauth Duration 12",
              values["Reauthorization Duration(in-months)"], "12")
        check("deferred-pa fixture: Initial Auth -> Unspecified",
              values["Initial Authorization Duration(in-months)"], "Unspecified")
        check("deferred-pa fixture: Age FDA fallback >=4",
              values["Age"], ">=4")

    # Section-finder coverage: real PDFs from each template must surface their
    # Age / QL anchors (Step 3 fix).
    if _fitz is not None:
        for fname, kind, expected_min in [
            ("215824-5041653.pdf", "age", 100),  # ES multi-indication TREMFYA, inline age
            ("176810-4889390.pdf", "ql",  100),  # ES multi-indication TREMFYA, QL block
        ]:
            path = pdf_dir / fname
            if not path.exists():
                check(f"section-finder-skip {fname}/{kind}", True, True)
                continue
            text = "\n".join(p.get_text() for p in _fitz.open(str(path)))
            section = (
                _find_age_section(text) if kind == "age"
                else _find_quantity_limits_section(text)
            )
            check(f"{kind} section >= {expected_min} chars in {fname}",
                  len(section) >= expected_min, True)

    print("\n-- postprocess: FDA age fallback --")
    p = {"Age": "FDA approved age"}
    fix_age_with_fda_fallback(p, "STELARA")
    check("Stelara FDA-deferred -> >=6", p["Age"], ">=6")
    p = {"Age": ">=18"}
    fix_age_with_fda_fallback(p, "STELARA")
    check("explicit numeric unchanged", p["Age"], ">=18")
    p = {"Age": "FDA approved age"}
    fix_age_with_fda_fallback(p, None)
    check("no brand -> NA", p["Age"], "NA")

    print("\n-- brand aliases + discovery --")
    check("36 canonical brands", len(CANONICAL_BRANDS), 36)
    check("ustekinumab -> STELARA", normalize_brand("ustekinumab"), "STELARA")
    check("UST -> STELARA", normalize_brand("UST"), "STELARA")
    check("Stelara SC -> STELARA", normalize_brand("Stelara SC"), "STELARA")
    check("adalimumab-atto -> AMJEVITA", normalize_brand("adalimumab-atto"), "AMJEVITA")
    check("nonsense -> None", normalize_brand("nonsense"), None)
    text = "Cosentyx, Stelara, ustekinumab and Methotrexate are referenced."
    disc = discover_brands(text)
    check("Cosentyx discovered", "COSENTYX" in disc, True)
    check("Methotrexate filtered out", "METHOTREXATE" in disc, False)
    excl_text = "Humira (adalimumab) is not covered on any BCBSMS formulary."
    check("is_excluded fires", is_excluded_from_formulary(excl_text, "HUMIRA"), True)

    print("\n-- FDA age table --")
    check("STELARA -> >=6", fda_age_for("STELARA"), ">=6")
    check("ENBREL -> >=4", fda_age_for("ENBREL"), ">=4")
    check("TREMFYA -> >=18", fda_age_for("TREMFYA"), ">=18")
    check("unknown -> NA", fda_age_for("NOSUCH"), "NA")
    check("None -> NA", fda_age_for(None), "NA")
    check("'FDA approved age' deferred", is_deferred_to_label("FDA approved age"), True)
    check("'>=18' not deferred", is_deferred_to_label(">=18"), False)

    print("\n-- verifier --")
    src = (
        "The individual is 6 years of age or older and the request is for "
        "Cosentyx, Stelara, or Taltz."
    )
    check(
        "exact substring -> exact",
        verify_citation("6 years of age or older and the request is for Cosentyx", src).mode,
        "exact",
    )
    check(
        "miss -> miss",
        verify_citation("a rheumatologist must sign within 30 days", src).mode,
        "miss",
    )
    check("empty -> skipped", verify_citation("", src).mode, "skipped")
    check("too short -> skipped", verify_citation("yes", src).mode, "skipped")

    print("\n-- no-policy override --")
    excluded = {
        "Age": "NA",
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
    check("is_no_policy on excluded", is_no_policy(excluded), True)
    check("excluded score -> 0", score(excluded), 0)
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
    check("is_no_policy on real policy", is_no_policy(real), False)
    check("real policy scores > 0", score(real) > 0, True)

    print("\n-- FDA parity in _age_delta --")
    check("age >=18 with FDA label >=18 -> 0 (parity)",
          _age_delta(">=18", fda_label_age=">=18"), 0)
    check("age >=18 with FDA label >=6 -> -5 (stricter)",
          _age_delta(">=18", fda_label_age=">=6"), -5)
    check("age >=6 with FDA label >=6 -> 0 (parity)",
          _age_delta(">=6", fda_label_age=">=6"), 0)
    check("age >=4 with FDA label >=4 -> 0 (parity)",
          _age_delta(">=4", fda_label_age=">=4"), 0)
    check("legacy: no FDA context, >=18 -> -5",
          _age_delta(">=18"), -5)
    check("legacy: no FDA context, >=6 -> 0",
          _age_delta(">=6"), 0)
    tremfya_like_row = dict(real)
    tremfya_like_row["Age"] = ">=18"
    br_adult = score_with_breakdown(tremfya_like_row, fda_label_age=">=18")
    br_legacy = score_with_breakdown(tremfya_like_row)
    check("adult-only brand: FDA-parity score > legacy score",
          br_adult["raw_score"] > br_legacy["raw_score"], True)
    check("FDA-parity removes age penalty (delta 0 instead of -5)",
          br_adult["deltas"]["age"], 0)
    br_excluded = score_with_breakdown(real, excluded=True)
    check("excluded=True forces score 0", br_excluded["score"], 0)
    check("excluded=True sets no_policy_override", br_excluded["no_policy_override"], True)
    br_normal = score_with_breakdown(real, excluded=False)
    check("excluded=False keeps real scoring", br_normal["score"] > 0, True)

    print("\n-- multi-indication detection (short PDF) --")
    wellmark_like = (
        "DRUG POLICY\nUstekinumab\nPOLICY\n\n"
        "A) Plaque psoriasis (PsO)\n1. Initial requests:\n   Chart notes ...\n\n"
        "B) Psoriatic arthritis (PsA)\n1. Initial requests:\n   Chart notes ...\n\n"
        "C) Crohn's disease (CD)\n1. Continuation requests:\n   Remission notes\n\n"
        "D) Ulcerative colitis (UC)\n1. Continuation requests:\n   Remission notes\n"
    )
    check("short multi-indication PDF detected",
          _is_multi_indication_clinical_policy(wellmark_like), True)
    pso_block = _find_pso_indication_section(wellmark_like)
    check("PsO section located (case-insensitive + 'A)' prefix)",
          "Plaque psoriasis" in pso_block, True)
    check("PsO section does not contain Crohn's bleed",
          "Crohn" not in pso_block, True)

    # Regression guard: 'a.   Subitem' under 'A.  Plaque Psoriasis' must NOT
    # truncate the PsO section (case-insensitive sibling match would do that).
    tremfya_like = (
        "A.  Plaque Psoriasis\n"
        "1.   Initial Authorization\n"
        "a.   Tremfya will be approved based on all of the following criteria:\n"
        "(1)  Diagnosis of moderate to severe plaque psoriasis\n"
        "(2)  History of failure to methotrexate\n"
        "(4)  Prescribed by or in consultation with a dermatologist\n"
        "Authorization will be issued for 12 months.\n"
        "2.   Reauthorization\n"
        "a.   Documentation of positive clinical response\n"
        "B.  Psoriatic Arthritis (PsA)\n"
        "1.   Initial Authorization\n"
        "C. Ulcerative Colitis (UC)\n"
        "D. Crohn's Disease (CD)\n"
    )
    tremfya_pso = _find_pso_indication_section(tremfya_like)
    check("PsO section extends past 'a.' sub-bullet",
          "Documentation of positive clinical response" in tremfya_pso, True)
    check("PsO section bounded at 'B.' sibling",
          "Psoriatic Arthritis" not in tremfya_pso, True)

    # Express Scripts style: enumerator + name + sentence on same line.
    express_scripts_like = (
        "1. Crohn's Disease.  Approve for the duration noted if patient meets ONE.\n"
        "A) Initial Therapy.  Approve for 6 months.\n"
        "2. Plaque Psoriasis.  Approve for the duration noted if patient meets ONE.\n"
        "A) Initial Therapy.  Approve for 3 months if patient meets ALL.\n"
        "    i. Patient is >= 18 years of age; AND\n"
        "    ii. Patient has tried at least one traditional systemic.\n"
        "B) Patient is Currently Receiving Tremfya.  Approve for 1 year.\n"
        "3. Psoriatic Arthritis.  Approve for the duration noted.\n"
        "A) Initial Therapy.  Approve for 6 months.\n"
        "4. Ulcerative Colitis.  Approve for the duration noted.\n"
    )
    check("Express Scripts multi-indication detected",
          _is_multi_indication_clinical_policy(express_scripts_like), True)
    es_pso = _find_pso_indication_section(express_scripts_like)
    check("Express Scripts PsO section captures 3-month initial",
          "Approve for 3 months" in es_pso, True)
    check("Express Scripts PsO section captures 1-year reauth",
          "Approve for 1 year" in es_pso, True)
    check("Express Scripts PsO does not bleed Psoriatic Arthritis",
          "Psoriatic Arthritis" not in es_pso, True)
    check("Express Scripts PsO does not bleed Crohn's",
          "Crohn" not in es_pso, True)
    single_pso = (
        "TREMFYA Prior Authorization\n\n"
        "Indication: Moderate to severe plaque psoriasis\n"
        "Reference: Crohn's disease guideline AGA 2020.\n"
    )
    check("single-PsO PA policy NOT flagged as multi-indication",
          _is_multi_indication_clinical_policy(single_pso), False)

    wellmark_with_specialty = wellmark_like + (
        "\nPrescriber Specialties (initial approvals only)\n"
        "The medication must be prescribed by or in consultation with one of the following:\n"
        "A. Plaque psoriasis: dermatologist\n"
        "B. Psoriatic arthritis: rheumatologist or dermatologist\n"
        "C. Crohn's disease and ulcerative colitis: gastroenterologist\n"
        "\nCriteria for Initial Approval\n"
    )
    spec_block = _find_prescriber_specialties_section(wellmark_with_specialty)
    check("specialty block located", "dermatologist" in spec_block, True)
    check("specialty block contains PsO mapping",
          "Plaque psoriasis: dermatologist" in spec_block, True)
    check("specialty block bounded before Criteria",
          "Criteria for Initial Approval" not in spec_block, True)

    print("\n-- 2-pass NA-refill helpers --")
    # _bundle_na_fields counts only fields where value == 'NA' exactly.
    sample_bundle = {
        name: {"value": "NA", "evidence": "", "confidence": "low"}
        for name in BUNDLE_PARAM_ORDER
    }
    sample_bundle["Age"] = {"value": ">=18", "evidence": "patients 18+", "confidence": "high"}
    sample_bundle["Reauthorization Required"] = {"value": "No", "evidence": "", "confidence": "low"}
    na_list = _bundle_na_fields(sample_bundle)
    check("NA-field counter ignores non-NA Age",
          "Age" not in na_list, True)
    check("NA-field counter includes default-NA fields",
          "Step Therapy Requirements Documented in Policy" in na_list, True)
    check("NA-field counter excludes 'No' (Reauthorization Required default)",
          "Reauthorization Required" not in na_list, True)
    check("NA-field count is exactly 10 for this bundle",
          len(na_list), 10)
    # Build the refill prompt and check basic structure.
    refill = build_refill_prompt(
        brand="SILIQ",
        na_field_names=["TB Test required", "Quantity Limits"],
        fda_label_age=">=18",
        excluded_hint=False,
        field_labeled_evidence="[Policy] some policy text...",
        previous_values={name: sample_bundle[name]["value"] for name in BUNDLE_PARAM_ORDER},
    )
    check("refill prompt names the brand",
          "SILIQ" in refill, True)
    check("refill prompt lists the NA fields by name",
          "TB Test required" in refill and "Quantity Limits" in refill, True)
    check("refill prompt does NOT re-ask the non-NA Age field",
          "### Age\n" not in refill, True)
    check("refill prompt carries the FDA label clause",
          ">=18" in refill, True)

    print("\n-- formulary book: HCSC/Prime Therapeutics style + catalog gate --")
    # HCSC/Prime Therapeutics formulary uses 'Target Brand Agent' headers
    # instead of 'Products Affected'. Without the broadened detector, SILIQ
    # falls through to Stage B and the PsO clause (offset ~115K) drops out
    # of the 30K page-filter budget.
    hcsc_like = (
        "PRIME THERAPEUTICS BIOLOGIC PROGRAM\n" +
        ("Target Brand Agent(s)\nTarget Generic Agent\n" * 12)
    ) + " " * 100_000  # pad past min_chars threshold
    check("HCSC-style formulary detected",
          _is_formulary_book(hcsc_like), True)
    check("Express Scripts formulary still detected",
          _is_formulary_book("Products Affected\n" * 10 +
                              "Coverage Duration\n" * 6 + " " * 100_000), True)
    # Catalog-only brand window must NOT short-circuit Stage B. Simulate a
    # window that names Siliq with no psoriasis-related content (front-of-book
    # drug catalog table).
    catalog_only_window = (
        "Siliq\nbrodalumab subcutaneous soln prefilled syringe\n"
        "210 MG/1.5ML\nM ; N ; O ; Y\nN\n\n"
        "Sotyktu\ndeucravacitinib tab\n6 MG\nM ; N ; O ; Y\nN\n"
    )
    has_clinical = any(s in catalog_only_window.lower() for s in
                       ("psoriasis", "treatment of ps", "bsa", "conventional agent"))
    check("catalog-only window flagged as missing clinical content",
          has_clinical, False)

    print("\n-- prompt shape --")
    pr = build_bundle_prompt(
        brand="COSENTYX", pdf_text="some policy text",
        brand_context="brand snippet", fda_label_age=">=6", excluded_hint=False,
    )
    check("prompt has BRAND_OF_INTEREST", "BRAND_OF_INTEREST: COSENTYX" in pr, True)
    check("prompt has FDA_LABEL_AGE numerical", "FDA_LABEL_AGE" in pr and ">=6" in pr, True)
    check("prompt has POLICY VERSIONING", "POLICY VERSIONING" in pr, True)
    check("prompt has VALUE CONVENTIONS", "VALUE CONVENTIONS" in pr, True)
    check("prompt has CONFIDENCE guidance", "CONFIDENCE" in pr, True)
    check("prompt schema mentions confidence", '"confidence"' in pr, True)
    check("step-count wording: least-restrictive", "LEAST RESTRICTIVE" in pr, True)
    check("step-count wording: preferred carve-out",
          "Preferred/non-preferred carve-out" in pr, True)
    check("step-count wording: biologic-vs-generic",
          "defaults to GENERIC" in pr or "defaults to generic" in pr, True)
    pr2 = build_bundle_prompt(
        brand="HUMIRA", pdf_text="x", fda_label_age=">=18", excluded_hint=True,
    )
    check("excluded hint appears when set", "DISCOVERY_HINT" in pr2, True)
    # Compact prompt also needs confidence
    prc = build_compact_bundle_prompt(
        brand="STELARA", pdf_text="x", fda_label_age=">=6",
    )
    check("compact prompt has confidence", '"confidence"' in prc, True)

    print("\n-- confidence coercion --")
    check("'high' -> high", _coerce_confidence("high"), "high")
    check("'HIGH' -> high (case)", _coerce_confidence("HIGH"), "high")
    check("'med' -> medium", _coerce_confidence("med"), "medium")
    check("'moderate' -> medium", _coerce_confidence("moderate"), "medium")
    check("'lo' -> low", _coerce_confidence("lo"), "low")
    check("None -> unknown", _coerce_confidence(None), "unknown")
    check("'' -> unknown", _coerce_confidence(""), "unknown")
    check("garbage -> unknown", _coerce_confidence("definitely"), "unknown")

    print("\n-- value validator (NA/No/Yes hallucination guard) --")
    raw = {
        "Age": {"value": "Eighteen", "evidence": "", "confidence": "low"},  # nonsense -> NA
        "Step Therapy Requirements Documented in Policy": {"value": "Yes", "evidence": "", "confidence": "high"},  # hallucinated -> default
        "Number of Steps through Brands": {"value": "two", "evidence": "", "confidence": "medium"},  # word -> default
        "Number of Steps through Generic": {"value": "0", "evidence": "", "confidence": "low"},  # 0 -> NA
        "Step through-Phototherapy": {"value": "Required", "evidence": "", "confidence": "low"},  # invalid -> default
        "TB Test required": {"value": "yes", "evidence": "", "confidence": "high"},  # case fix -> Yes
        "Quantity Limits": {"value": "Yes", "evidence": "", "confidence": "low"},  # invalid verbatim -> default
        "Specialist Types": {"value": "Dermatologist; Rheumatologist", "evidence": "", "confidence": "high"},
        "Initial Authorization Duration(in-months)": {"value": "12 months", "evidence": "", "confidence": "high"},  # strip "months"
        "Reauthorization Duration(in-months)": {"value": "Unspecified", "evidence": "", "confidence": "medium"},
        "Reauthorization Required": {"value": "true", "evidence": "", "confidence": "low"},  # invalid -> default
        "Reauthorization Requirements Documented in Policy": {"value": "Continued response.", "evidence": "", "confidence": "high"},
    }
    out = validate_bundle_values(raw)
    check("validator preserves confidence", out["TB Test required"].get("confidence"), "high")

    # Back-compat: old cached responses (pre-confidence) must coerce cleanly.
    legacy_cached = {
        "params": {
            name: {"value": PARAMS[name].default, "evidence": ""}
            for name in BUNDLE_PARAM_ORDER
        }
    }
    coerced = _coerce_bundle_shape(legacy_cached)
    check("legacy cache: confidence backfilled to 'unknown'",
          coerced["Age"].get("confidence"), "unknown")
    check("legacy cache: bundle still complete",
          len(coerced), len(BUNDLE_PARAM_ORDER))
    check("Age nonsense -> NA", out["Age"]["value"], "NA")
    check("Step Therapy 'Yes' -> NA (default)", out["Step Therapy Requirements Documented in Policy"]["value"], "NA")
    check("Brand count 'two' -> default NA", out["Number of Steps through Brands"]["value"], "NA")
    check("Generic count '0' -> NA", out["Number of Steps through Generic"]["value"], "NA")
    check("Phototherapy 'Required' -> default NA", out["Step through-Phototherapy"]["value"], "NA")
    check("TB lowercase yes -> Yes", out["TB Test required"]["value"], "Yes")
    check("Quantity 'Yes' -> default NA", out["Quantity Limits"]["value"], "NA")
    check("Initial '12 months' -> '12'", out["Initial Authorization Duration(in-months)"]["value"], "12")
    check("Reauth Required 'true' -> No (default)", out["Reauthorization Required"]["value"], "No")

    print("\n-- dynamic brand discovery (extra_brands) --")
    # Brand not in CANONICAL_BRANDS should still be detected when passed via extra_brands.
    text = "The policy covers HUMIRA and ACMEDRUG for plaque psoriasis."
    disc_default = discover_brands(text)
    check("ACMEDRUG NOT discovered without extra_brands",
          "ACMEDRUG" in disc_default, False)
    disc_dyn = discover_brands(text, extra_brands={"ACMEDRUG"})
    check("ACMEDRUG discovered when supplied at runtime",
          "ACMEDRUG" in disc_dyn, True)
    check("aliases_for_brand returns literal for unseen",
          aliases_for_brand("ACMEDRUG"), ["acmedrug"])
    check("aliases_for_brand returns alias set for known",
          "ustekinumab" in aliases_for_brand("STELARA"), True)

    print("\n-- absent brand row --")
    r = absent_brand_row("foo.pdf", "STELARA")
    check("flagged absent", r.get("_absent_in_pdf"), True)
    check("Brand carried", r["Brand"], "STELARA")
    check("Age filled from FDA table", r["Age"], ">=6")
    check("Reauth Required No (all NA)", r["Reauthorization Required"], "No")
    clean = strip_internal_flags(r)
    check("internal flag stripped", "_absent_in_pdf" in clean, False)

    print("\n" + "=" * 60)
    if failures:
        print(f"FAILED: {len(failures)} test(s)")
        for f in failures:
            print(f"  - {f}")
        return len(failures)
    print("ALL TESTS PASSED")
    return 0


# ============================================================================
# Section 13 - CLI entrypoint
# ============================================================================

def _build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main.py",
        description="Payer Policy Intelligence (PsO ADS Track) - extract 12 PA "
                    "parameters + Access Score for each (Filename, Brand) row in "
                    "PA_Business_Rules.xlsx Submissions tab.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--pdf-dir", type=Path, default=None,
                   help="Directory containing the policy PDFs. Default: auto-detect.")
    p.add_argument("--xlsx", type=Path, default=None,
                   help="Path to PA_Business_Rules.xlsx. Default: auto-detect.")
    p.add_argument("--output", type=Path, default=None,
                   help="Output CSV path. Default: <results_dir>/result.csv.")
    p.add_argument("--cache-db", type=Path, default=None,
                   help="Sqlite cache DB path. Default: <cache_dir>/submission.sqlite.")
    p.add_argument("--model", type=str,
                   default=os.environ.get("LLM_MODEL", DEFAULT_MODEL),
                   help=f"LLM model name. Default: {DEFAULT_MODEL} "
                        "(override with LLM_MODEL env var).")
    p.add_argument("--base-url", type=str,
                   default=os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL),
                   help=f"OpenAI-compatible API base URL. Default: {DEFAULT_BASE_URL} "
                        "(override with LLM_BASE_URL env var).")
    p.add_argument("--max-concurrent", type=int, default=MAX_CONCURRENT,
                   help=f"Max concurrent LLM calls (default: {MAX_CONCURRENT}).")
    p.add_argument("--rpm", type=float, default=DEFAULT_RPM,
                   help=f"Token-bucket rate limit, requests per minute (default: {DEFAULT_RPM}).")
    p.add_argument("--quiet", action="store_true", help="Suppress per-row progress logs.")
    p.add_argument("--selftest", action="store_true",
                   help="Run deterministic-only self-tests and exit (no API calls).")
    p.add_argument("--inspect", action="store_true",
                   help="Inspect the Submissions tab and PDF directory; do not call LLM.")
    p.add_argument("--smoke", nargs=2, metavar=("FILENAME", "BRAND"),
                   help="Run pipeline on one (filename, brand) pair end-to-end (requires API key).")
    p.add_argument("--max-rows", type=int, default=None,
                   help="Cap the number of rows processed (for validation runs).")
    p.add_argument("--diverse", action="store_true",
                   help="When --max-rows is set, select rows round-robin across "
                        "brands so rare brands get included.")
    p.add_argument("--max-policy-chars", type=int, default=22_000,
                   help="Cap PDF text fed to the model (default 22000; "
                        "use ~10000 for Llama 3.1 8B free tier's 6K TPM).")
    p.add_argument("--max-context-chars", type=int, default=8_000,
                   help="Cap brand-focused excerpt fed to the model (default 8000).")
    p.add_argument("--compact-prompt", dest="compact_prompt",
                   action="store_const", const=True, default=None,
                   help="Force compact prompt scaffolding (~640 vs ~3300 tokens). "
                        "Default: auto-select based on --model name "
                        "(compact when 8b, full otherwise).")
    p.add_argument("--no-compact-prompt", dest="compact_prompt",
                   action="store_const", const=False,
                   help="Force full prompt scaffolding even when model is 8b.")
    p.add_argument("--no-field-labeled", action="store_true",
                   help="Disable the field-labeled evidence pipeline and fall "
                        "back to the legacy single-block focused excerpt. "
                        "Field-labeled mode is on by default - this flag is for "
                        "A/B comparison.")
    p.add_argument("--auto-discover", action="store_true",
                   help="Auto-discover brand names from each PDF via one LLM "
                        "call instead of relying on the Submissions tab vocabulary. "
                        "Makes the pipeline runnable without a spreadsheet at all.")
    p.add_argument("--refill-na", action="store_true",
                   help="For large PDFs (>=50K chars) where the first pass "
                        "returns >=4 NA-defaulted fields, fire a targeted "
                        "second LLM call re-asking only the NA fields. "
                        "Costs ~1 extra call per low-yield row; cached.")
    p.add_argument("--rescore", type=Path, default=None,
                   help="Path to an existing result.csv. Re-applies apply_all "
                        "+ Access Score computation against the PDFs WITHOUT "
                        "calling the LLM. Use to refresh scores after a "
                        "post-processing fix lands. Writes back in place.")
    return p


def _rescore(csv_path: Path, pdf_dir: Path) -> int:
    """Re-apply apply_all + scoring to an existing result.csv without any LLM
    calls. Reads (Filename, Brand) from the CSV, loads each referenced PDF,
    runs deterministic post-processing on the existing field values, recomputes
    the Access Score, and writes the CSV back in place.

    Use after a post-processing fix lands to refresh the full 79-row CSV in
    seconds instead of re-running 29 LLM calls.
    """
    if not csv_path.exists():
        print(f"--rescore: CSV not found: {csv_path}", file=sys.stderr)
        return 1
    if not pdf_dir.exists():
        print(f"--rescore: PDF directory not found: {pdf_dir}", file=sys.stderr)
        return 1
    with csv_path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or list(SUBMISSION_COLUMNS)
        rows = list(reader)
    pdf_cache: dict[str, PdfDoc] = {}
    changed = 0
    score_delta_count = 0
    pipeline_rows: list[PipelineRow] = []
    for row in rows:
        filename = row.get("Filename", "")
        brand_raw = row.get("Brand", "")
        if not filename or not brand_raw:
            continue
        canonical = normalize_brand(brand_raw) or brand_raw.upper()
        pdf_path = pdf_dir / filename
        if not pdf_path.exists():
            continue  # Skip absent PDFs — those rows live by FDA fallback only.
        if filename not in pdf_cache:
            pdf_cache[filename] = extract_pdf(pdf_path)
        pdf = pdf_cache[filename]
        before_values = {name: row.get(name, "") for name in BUNDLE_PARAM_ORDER}
        before_score = row.get("Access Score", "")
        values = dict(before_values)
        apply_all(values, brand=canonical, pdf_text=pdf.text)
        excluded = is_excluded_from_formulary(pdf.text, canonical)
        breakdown = score_with_breakdown(
            values, excluded=excluded, fda_label_age=fda_age_for(canonical),
        )
        new_score = bucket_score(int(breakdown["score"]))
        if values != before_values:
            changed += 1
        if str(new_score) != str(before_score):
            score_delta_count += 1
        for name in BUNDLE_PARAM_ORDER:
            row[name] = values[name]
        row["Access Score"] = str(new_score)
        pipeline_rows.append(PipelineRow(
            filename=filename,
            brand=canonical,
            values=dict(values),
            access_score=new_score,
            access_breakdown=breakdown,
            excluded_hint=excluded,
        ))
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    diag_path = csv_path.with_suffix(".diagnostics.json")
    _write_diagnostics(pipeline_rows, diag_path)
    print(
        f"--rescore: wrote {len(rows)} rows to {csv_path} "
        f"({changed} value rows changed, {score_delta_count} score rows changed); "
        f"diagnostics -> {diag_path}"
    )
    return 0


def _inspect(pdf_dir: Path, xlsx_path: Path) -> int:
    try:
        submission_rows = load_submission_rows(xlsx_path)
    except Exception as e:
        print(f"Could not read xlsx ({xlsx_path}): {e}", file=sys.stderr)
        return 1
    from collections import Counter
    brand_counts = Counter(r.brand for r in submission_rows)
    file_counts = Counter(r.filename for r in submission_rows)
    print(f"Submissions tab: {len(submission_rows)} rows "
          f"over {len(file_counts)} files, {len(brand_counts)} distinct brands")
    print(f"\nTop brands:")
    for b, n in brand_counts.most_common():
        print(f"  {n:3d}  {b}")
    missing = sorted({fn for fn in file_counts if not (pdf_dir / fn).exists()})
    print(f"\nPDF directory: {pdf_dir}")
    print(f"  files referenced in Submissions tab: {len(file_counts)}")
    print(f"  files MISSING on disk:               {len(missing)}")
    for fn in missing[:10]:
        print(f"    - {fn}")
    if len(missing) > 10:
        print(f"    ... and {len(missing) - 10} more")
    return 0


async def _smoke(filename: str, brand: str, *,
                 pdf_dir: Path, xlsx_path: Path,
                 cache_db: Path, base_url: str, model: str,
                 compact_prompt: bool, max_policy_chars: int,
                 max_context_chars: int) -> int:
    pdf_path = pdf_dir / filename
    if not pdf_path.exists():
        print(f"PDF not found: {pdf_path}", file=sys.stderr)
        return 1
    pdf = extract_pdf(pdf_path)
    api_keys = get_api_keys()
    if not api_keys:
        print("No LLM API key found. Set GROQ_API_KEY (or LLM_API_KEY) env var.", file=sys.stderr)
        return 1
    conn = open_cache(cache_db)
    client = LlmClient(api_keys=api_keys, conn=conn, base_url=base_url, model=model)
    try:
        row = await extract_one_brand(
            client, pdf, brand,
            max_policy_chars=max_policy_chars,
            max_context_chars=max_context_chars,
            compact_prompt=compact_prompt,
        )
    finally:
        conn.close()
    print(json.dumps(
        {
            "filename": row.filename,
            "brand": row.brand,
            "access_score_bucketed": row.access_score,
            "access_score_raw": row.access_breakdown.get("raw_score"),
            "values": row.values,
            "verification": row.verification,
            "stats": vars(client.stats),
        },
        indent=2,
        ensure_ascii=False,
    ))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_argparser().parse_args(argv)

    # Auto-select compact prompt based on model name unless the user explicitly
    # asked for one or the other. Llama 3.1 8B's 14K TPM ceiling needs the
    # compact prompt to fit a full 79-row run; 70B has headroom for the full
    # prompt and the quality is worth the extra tokens.
    if args.compact_prompt is None:
        args.compact_prompt = "8b" in (args.model or "").lower()

    if args.selftest:
        return _selftest()

    pdf_dir = (args.pdf_dir or default_pdf_dir()).resolve()
    xlsx_path = (args.xlsx or default_xlsx_path()).resolve()
    output_path = (args.output or (default_results_dir() / "result.csv")).resolve()
    cache_db = (args.cache_db or (default_cache_dir() / "submission.sqlite")).resolve()

    if args.inspect:
        return _inspect(pdf_dir, xlsx_path)

    if args.rescore is not None:
        return _rescore(args.rescore.resolve(), pdf_dir)

    if args.smoke:
        filename, brand = args.smoke
        return asyncio.run(_smoke(
            filename, brand,
            pdf_dir=pdf_dir, xlsx_path=xlsx_path, cache_db=cache_db,
            base_url=args.base_url, model=args.model,
            compact_prompt=args.compact_prompt,
            max_policy_chars=args.max_policy_chars,
            max_context_chars=args.max_context_chars,
        ))

    if not pdf_dir.exists():
        print(f"PDF directory not found: {pdf_dir}", file=sys.stderr)
        return 1
    if not xlsx_path.exists():
        print(f"Business-rules xlsx not found: {xlsx_path}", file=sys.stderr)
        return 1

    print(f"PDF dir:     {pdf_dir}")
    print(f"xlsx:        {xlsx_path}")
    print(f"Output:      {output_path}")
    print(f"Cache DB:    {cache_db}")
    print(f"LLM:         {args.model}  @  {args.base_url}")
    print(f"Concurrency: {args.max_concurrent}  RPM cap: {args.rpm}")
    print()

    asyncio.run(run_pipeline(
        pdf_dir=pdf_dir,
        xlsx_path=xlsx_path,
        output_path=output_path,
        cache_db=cache_db,
        base_url=args.base_url,
        model=args.model,
        max_concurrent=args.max_concurrent,
        rpm=args.rpm,
        progress=not args.quiet,
        max_rows=args.max_rows,
        diverse=args.diverse,
        max_policy_chars=args.max_policy_chars,
        max_context_chars=args.max_context_chars,
        compact_prompt=args.compact_prompt,
        field_labeled=not args.no_field_labeled,
        auto_discover=args.auto_discover,
        refill_na=args.refill_na,
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
