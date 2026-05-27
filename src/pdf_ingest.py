"""PDF text extraction with image-only fallback signaling.

PyMuPDF handles most PA policy PDFs cleanly. For the rare image-only PDF,
we report has_text=False so the caller can upload the binary to Gemini directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import fitz  # PyMuPDF


MIN_TEXT_CHARS_PER_PAGE = 50


@dataclass
class PdfDoc:
    file_id: str
    path: Path
    text: str
    page_count: int
    char_count: int
    has_text: bool

    def is_image_only(self) -> bool:
        return not self.has_text


def extract_pdf(path: str | Path) -> PdfDoc:
    p = Path(path)
    file_id = p.name
    doc = fitz.open(str(p))
    try:
        pages_text: list[str] = []
        for page in doc:
            pages_text.append(page.get_text("text") or "")
        joined = "\n\f\n".join(pages_text).strip()
        page_count = doc.page_count
    finally:
        doc.close()

    char_count = len(joined)
    has_text = char_count >= MIN_TEXT_CHARS_PER_PAGE * max(1, page_count // 4 or 1)
    return PdfDoc(
        file_id=file_id,
        path=p,
        text=joined,
        page_count=page_count,
        char_count=char_count,
        has_text=has_text,
    )


def extract_all(directory: str | Path) -> list[PdfDoc]:
    d = Path(directory)
    docs: list[PdfDoc] = []
    for p in sorted(d.glob("*.pdf")):
        docs.append(extract_pdf(p))
    return docs


if __name__ == "__main__":
    import sys
    from src.runtime import data_dir

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else data_dir()
    if target.is_file():
        d = extract_pdf(target)
        print(f"{d.file_id}: {d.page_count} pages, {d.char_count} chars, has_text={d.has_text}")
        print(d.text[:500])
    else:
        docs = extract_all(target)
        no_text = [d for d in docs if not d.has_text]
        total_chars = sum(d.char_count for d in docs)
        print(f"Scanned {len(docs)} PDFs in {target}")
        print(f"  total characters: {total_chars:,}")
        print(f"  image-only (need fallback): {len(no_text)}")
        for d in no_text:
            print(f"    - {d.file_id} ({d.page_count} pages)")
        # Print stats on a sample
        sizes = sorted(d.char_count for d in docs)
        if sizes:
            print(f"  char-count distribution: min={sizes[0]} median={sizes[len(sizes)//2]} max={sizes[-1]}")
