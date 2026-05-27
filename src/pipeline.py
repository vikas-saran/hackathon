"""Pipeline orchestrator: PDFs -> discover brands -> bundle extract -> verify -> postprocess -> score -> CSV.

Per-PDF flow:
    1. PyMuPDF text extraction (OCR fallback deferred — all 70 sample PDFs are digital).
    2. discover_brands(pdf_text): every canonical brand mentioned.
    3. For each brand: build per-brand context block + bundle prompt; call Gemini once;
       parse {param: {value, evidence}}; verify each evidence citation against pdf_text.
    4. Postprocess (FDA-age fallback, reauth-required derivation, etc.).
    5. Access Score.

Daily-quota awareness: if QuotaExhausted is raised mid-run, we write whatever
rows we've produced and surface a 'resume tomorrow' message. The sqlite cache
makes resuming idempotent.
"""

from __future__ import annotations

import asyncio
import csv
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl

from src.access_score import score_with_breakdown
from src.brand_aliases import (
    CONVENTIONAL_AGENTS,
    brand_context_block,
    discover_brands,
    is_excluded_from_formulary,
    normalize_brand,
)
from src.fda_age_table import fda_age_for
from src.gemini_client import GeminiClient
from src.pdf_ingest import PdfDoc, extract_pdf
from src.postprocess import absent_brand_row, apply_all, strip_internal_flags
from src.prompts import (
    BUNDLE_PARAM_ORDER,
    PARAMS,
    SUBMISSION_COLUMNS,
    build_bundle_prompt,
)
from src.rate_limiter import QuotaExhausted
from src.runtime import business_rules_path, data_dir, open_cache, results_dir
from src.verifier import verify_bundle


@dataclass
class SubmissionRow:
    filename: str
    brand: str


@dataclass
class PipelineRow:
    """One output row + per-field diagnostics that live alongside but get
    stripped before CSV write."""
    filename: str
    brand: str
    values: dict[str, str]
    citations: dict[str, dict[str, str]] = field(default_factory=dict)
    verification: dict[str, str] = field(default_factory=dict)  # field -> mode
    access_score: int = 0
    access_breakdown: dict[str, Any] = field(default_factory=dict)
    absent_in_pdf: bool = False
    excluded_hint: bool = False

    def as_csv_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"Filename": self.filename, "Brand": self.brand}
        d.update(self.values)
        d["Access Score"] = self.access_score
        return {col: d.get(col, "") for col in SUBMISSION_COLUMNS}


def load_submission_rows(xlsx_path: Path | None = None) -> list[SubmissionRow]:
    p = xlsx_path or business_rules_path()
    wb = openpyxl.load_workbook(str(p), data_only=True)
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
    client: GeminiClient,
    pdf: PdfDoc,
    brand: str,
) -> PipelineRow:
    """Bundle-call extraction for one (file, brand)."""
    canonical = normalize_brand(brand) or brand.upper()
    excluded = is_excluded_from_formulary(pdf.text, canonical)
    context = brand_context_block(pdf.text, canonical)

    prompt = build_bundle_prompt(
        brand=canonical,
        pdf_text=pdf.text,
        brand_context=context,
        fda_label_age=fda_age_for(canonical),
        excluded_hint=excluded,
    )

    bundle = await client.extract_bundle(
        file_id=pdf.file_id,
        brand=canonical,
        prompt=prompt,
    )

    verification = verify_bundle(bundle, pdf.text)

    values = {name: bundle[name]["value"] for name in BUNDLE_PARAM_ORDER}
    apply_all(values, brand=canonical)

    breakdown = score_with_breakdown(values)
    return PipelineRow(
        filename=pdf.file_id,
        brand=canonical,
        values=values,
        citations=bundle,
        verification={name: v.mode for name, v in verification.items()},
        access_score=int(breakdown["score"]),
        access_breakdown=breakdown,
        absent_in_pdf=False,
        excluded_hint=excluded,
    )


async def run_pipeline_for_files(
    filenames: list[str],
    *,
    pdf_dir: Path | None = None,
    output_path: Path | None = None,
    progress: bool = True,
    extra_required_rows: list[SubmissionRow] | None = None,
    skip_conventional: bool = True,
) -> Path:
    """End-to-end: for each filename, discover brands -> bundle extract -> CSV.

    `extra_required_rows`: Submissions-tab rows that MUST appear in output even
    if discovery missed them (they get the absent-brand-row treatment).
    """
    pdf_dir = pdf_dir or data_dir()
    output_path = output_path or (results_dir() / "result.csv")

    from src.runtime import get_api_key

    conn = open_cache()
    client = GeminiClient(api_key=get_api_key(), conn=conn)

    output_rows: list[PipelineRow] = []
    quota_hit = False

    required_by_file: dict[str, set[str]] = {}
    if extra_required_rows:
        for r in extra_required_rows:
            required_by_file.setdefault(r.filename, set()).add(
                (normalize_brand(r.brand) or r.brand.upper())
            )

    try:
        for fidx, fname in enumerate(filenames, start=1):
            pdf_path = pdf_dir / fname
            if not pdf_path.exists():
                if progress:
                    print(f"[{fidx}/{len(filenames)}] SKIP missing: {fname}")
                continue
            pdf = extract_pdf(pdf_path)
            discovered = set(discover_brands(pdf.text))
            if skip_conventional:
                discovered -= CONVENTIONAL_AGENTS

            required = required_by_file.get(fname, set())
            brands_to_emit = sorted(discovered | required)

            if progress:
                print(
                    f"[{fidx}/{len(filenames)}] {fname}  "
                    f"discovered={len(discovered)} required={len(required)} -> "
                    f"{len(brands_to_emit)} rows"
                )

            for brand in brands_to_emit:
                try:
                    if brand not in discovered:
                        d = absent_brand_row(fname, brand)
                        breakdown = score_with_breakdown(strip_internal_flags(d))
                        row = PipelineRow(
                            filename=fname,
                            brand=brand,
                            values={k: v for k, v in d.items()
                                    if k not in ("Filename", "Brand")
                                    and not k.startswith("_")},
                            citations={},
                            verification={},
                            access_score=int(breakdown["score"]),
                            access_breakdown=breakdown,
                            absent_in_pdf=True,
                        )
                    else:
                        row = await extract_one_brand(client, pdf, brand)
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
                except QuotaExhausted:
                    print(
                        "\n*** Gemini daily quota exhausted. "
                        f"Wrote {len(output_rows)} rows so far. Re-run tomorrow to resume "
                        "(the sqlite cache makes resume idempotent).\n"
                    )
                    quota_hit = True
                    break
            if quota_hit:
                break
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


def _verify_summary(verification: dict[str, str]) -> str:
    if not verification:
        return "-"
    counts: dict[str, int] = {}
    for mode in verification.values():
        counts[mode] = counts.get(mode, 0) + 1
    parts = [f"{k[0]}{v}" for k, v in sorted(counts.items())]
    return "".join(parts)


def write_result_csv(rows: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SUBMISSION_COLUMNS)
        writer.writeheader()
        for r in rows:
            writer.writerow({col: r.get(col, "") for col in SUBMISSION_COLUMNS})


def _write_diagnostics(rows: list[PipelineRow], path: Path) -> None:
    import json as _json
    payload = [
        {
            "filename": r.filename,
            "brand": r.brand,
            "absent_in_pdf": r.absent_in_pdf,
            "excluded_hint": r.excluded_hint,
            "access_score": r.access_score,
            "access_deltas": r.access_breakdown.get("deltas", {}),
            "verification": r.verification,
            "citations": {
                k: {"value": v.get("value", ""), "evidence": v.get("evidence", "")[:240]}
                for k, v in r.citations.items()
            },
        }
        for r in rows
    ]
    path.write_text(_json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# CLI entrypoints
# ---------------------------------------------------------------------------


async def smoke_one_file(filename: str) -> None:
    out = results_dir() / f"smoke_{Path(filename).stem}.csv"
    await run_pipeline_for_files(
        [filename],
        output_path=out,
        progress=True,
        extra_required_rows=None,
    )


async def run_full_submission() -> None:
    rows = load_submission_rows()
    filenames = sorted({r.filename for r in rows})
    await run_pipeline_for_files(
        filenames,
        output_path=results_dir() / "result.csv",
        extra_required_rows=rows,
        progress=True,
    )


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 2 and sys.argv[1].endswith(".pdf"):
        asyncio.run(smoke_one_file(sys.argv[1]))
    elif len(sys.argv) >= 2 and sys.argv[1] == "--full":
        asyncio.run(run_full_submission())
    else:
        rows = load_submission_rows()
        from collections import Counter
        c = Counter(r.brand for r in rows)
        fn_counts = Counter(r.filename for r in rows)
        multi = {fn: n for fn, n in fn_counts.items() if n > 1}
        print(f"Submissions: {len(rows)} rows over {len(fn_counts)} files")
        print(f"Brand breakdown (submission): {dict(c.most_common())}")
        print(f"Multi-brand files in submission: {len(multi)}")
        print()
        print("Usage:")
        print("  python -m src.pipeline <filename.pdf>   # discover-and-run for one PDF")
        print("  python -m src.pipeline --full           # full 70-PDF run")
