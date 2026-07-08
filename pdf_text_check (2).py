#!/usr/bin/env python3
"""
pdf_text_check.py
==================

Scans a folder of PDFs with pdfminer.six, finds pages that have:
  - NO extractable text at all (e.g. scanned image-only pages), or
  - text that is present but rendered at a very small font size
    (often invisible/decorative text, watermarks, or junk),

while explicitly ignoring images (LTFigure/LTImage) since those are not text.

For every flagged page, it stamps an invisible text layer onto that page
(text render mode 3 = invisible, so nothing visually changes) containing
a marker string. Because this adds a real text object to the page's content
stream, a second pdfminer pass will now detect text on that page.

Usage
-----
    python pdf_text_check.py /path/to/folder
    python pdf_text_check.py /path/to/folder --min-font-size 5 --out-dir /path/to/output
    python pdf_text_check.py /path/to/folder --marker "Page {page} - no text detected"
    python pdf_text_check.py /path/to/folder --report-only   # just print findings, don't patch

Dependencies
------------
    pip install pdfminer.six pypdf reportlab
"""

import argparse
import io
import json
import os
import sys
from dataclasses import dataclass, field
from typing import List

from pdfminer.high_level import extract_pages
from pdfminer.layout import LTChar, LTTextContainer, LAParams

from pypdf import PdfReader, PdfWriter

from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

@dataclass
class PageResult:
    page_number: int          # 1-indexed
    char_count: int
    avg_font_size: float
    max_font_size: float
    status: str                # "ok" | "no_text" | "small_text"


@dataclass
class PdfResult:
    path: str
    num_pages: int
    pages: List[PageResult] = field(default_factory=list)

    @property
    def flagged_pages(self) -> List[PageResult]:
        return [p for p in self.pages if p.status != "ok"]


def analyze_pdf(path: str, min_font_size: float = 5.0, min_char_count: int = 10) -> PdfResult:
    """
    Walk every page of a PDF with pdfminer and classify it.

    Only LTChar objects (actual glyphs) contribute to the text/font-size
    stats. LTFigure / LTImage / LTLine / LTRect / LTCurve elements are
    simply not LTTextContainer instances and are skipped automatically, so
    embedded images and vector illustrations (e.g. infographics drawn with
    paths) can never be mistaken for text.

    A page counts as having "no real text" if either:
      - it has zero characters at all, or
      - it has fewer than `min_char_count` characters. This catches pages
        that technically contain a character or two (e.g. just a page
        number / folio like "38") but are otherwise pure vector art or
        an image, and would otherwise slip through as "ok" just because
        that stray page number happens to be a normal font size.
    """
    laparams = LAParams()
    result = PdfResult(path=path, num_pages=0)

    for page_idx, page_layout in enumerate(extract_pages(path, laparams=laparams), start=1):
        char_sizes = []
        char_count = 0

        def walk(element):
            nonlocal char_count
            if isinstance(element, LTChar):
                # Ignore pure whitespace glyphs (spaces still have size,
                # but they don't indicate "readable text" on their own;
                # we still count them, real body text will dominate anyway)
                char_count += 1
                char_sizes.append(element.size)
            elif isinstance(element, LTTextContainer):
                for child in element:
                    walk(child)
            elif hasattr(element, "__iter__"):
                # Containers like LTTextLine, LTTextBoxHorizontal etc.
                # LTFigure/LTImage are deliberately NOT recursed into as "text"
                if not element.__class__.__name__.startswith(("LTFigure", "LTImage")):
                    try:
                        for child in element:
                            walk(child)
                    except TypeError:
                        pass

        for element in page_layout:
            walk(element)

        if char_count == 0:
            status = "no_text"
            avg_size = 0.0
            max_size = 0.0
        else:
            avg_size = sum(char_sizes) / len(char_sizes)
            max_size = max(char_sizes)
            if char_count < min_char_count:
                # Only a handful of characters (e.g. a stray page number) -
                # treat as having no real text, regardless of its font size.
                status = "no_text"
            elif max_size < min_font_size:
                status = "small_text"
            else:
                status = "ok"

        result.pages.append(
            PageResult(
                page_number=page_idx,
                char_count=char_count,
                avg_font_size=round(avg_size, 2),
                max_font_size=round(max_size, 2),
                status=status,
            )
        )

    result.num_pages = len(result.pages)
    return result


# --------------------------------------------------------------------------
# Patching (adds an invisible text layer to flagged pages)
# --------------------------------------------------------------------------

def make_text_overlay(page_width: float, page_height: float, text: str,
                       visible: bool = True, font_size: float = 10) -> "io.BytesIO":
    """
    Build a single-page PDF (in memory) the same size as the target page,
    containing `text`.

    - visible=True (default): normal filled text (Tr 0), drawn in a strip
      at the bottom of the page. This is a real text object in the content
      stream (so pdfminer/any text extractor detects it), AND it's actually
      rendered as pixels, so an OCR engine run on a rasterized version of
      the page will also read it.
    - visible=False: invisible text-render-mode (Tr 3) - real text object
      in the content stream, detected by pdfminer, but draws nothing, so
      OCR (which only sees pixels) will NOT catch it.
    """
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_width, page_height))

    textobject = c.beginText()
    textobject.setTextRenderMode(0 if visible else 3)
    textobject.setFont("Helvetica", font_size)
    textobject.setFillColorRGB(0, 0, 0)
    textobject.setTextOrigin(20, 15)  # bottom-left margin strip
    textobject.textLine(text)
    c.drawText(textobject)

    c.showPage()
    c.save()
    buf.seek(0)
    return buf


def patch_pdf(pdf_result: PdfResult, out_path: str, marker_template: str,
              visible: bool = True, font_size: float = 10) -> None:
    """
    Rewrite the PDF, adding a marker text layer to every flagged page.
    All other pages are copied through unchanged.
    """
    reader = PdfReader(pdf_result.path)
    writer = PdfWriter()

    flagged_by_page = {p.page_number: p for p in pdf_result.flagged_pages}

    for i, page in enumerate(reader.pages, start=1):
        if i in flagged_by_page:
            width = float(page.mediabox.width)
            height = float(page.mediabox.height)
            marker_text = marker_template.format(page=i)
            overlay_buf = make_text_overlay(width, height, marker_text,
                                             visible=visible, font_size=font_size)
            overlay_reader = PdfReader(overlay_buf)
            page.merge_page(overlay_reader.pages[0])
        writer.add_page(page)

    with open(out_path, "wb") as f:
        writer.write(f)


# --------------------------------------------------------------------------
# CLI / orchestration
# --------------------------------------------------------------------------

def find_pdfs(folder: str) -> List[str]:
    return sorted(
        os.path.join(folder, fn)
        for fn in os.listdir(folder)
        if fn.lower().endswith(".pdf")
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", help="Folder containing PDF files to scan")
    parser.add_argument("--min-font-size", type=float, default=5.0,
                         help="Font sizes (pt) at or below this are considered 'very small text' (default: 5.0)")
    parser.add_argument("--min-char-count", type=int, default=10,
                         help="Pages with fewer than this many characters are treated as having no real "
                              "text, even if a stray page number or similar is present at normal font "
                              "size (default: 10)")
    parser.add_argument("--out-dir", default=None,
                         help="Where to write patched PDFs (default: <folder>/patched)")
    parser.add_argument("--marker", default="[No extractable text detected on page {page}]",
                         help="Marker text template stamped on flagged pages. Use {page} for the page number.")
    parser.add_argument("--invisible", action="store_true",
                         help="Make the stamped text invisible (Tr 3). Default is visible, "
                              "so it's readable both by text extractors AND by OCR run on the page image.")
    parser.add_argument("--font-size", type=float, default=10,
                         help="Font size (pt) of the stamped marker text (default: 10)")
    parser.add_argument("--report-only", action="store_true",
                         help="Only print/save the findings, don't create patched PDFs")
    parser.add_argument("--report-json", default=None,
                         help="Optional path to save the full analysis as JSON")
    args = parser.parse_args()

    pdf_paths = find_pdfs(args.folder)
    if not pdf_paths:
        print(f"No PDF files found in {args.folder}")
        sys.exit(1)

    out_dir = args.out_dir or os.path.join(args.folder, "patched")
    if not args.report_only:
        os.makedirs(out_dir, exist_ok=True)

    all_results = []
    print(f"Scanning {len(pdf_paths)} PDF(s) in {args.folder}\n")

    for path in pdf_paths:
        fname = os.path.basename(path)
        try:
            result = analyze_pdf(path, min_font_size=args.min_font_size, min_char_count=args.min_char_count)
        except Exception as e:
            print(f"[ERROR] {fname}: failed to parse ({e})")
            continue

        all_results.append(result)
        flagged = result.flagged_pages

        print(f"{fname}  ({result.num_pages} pages)")
        if not flagged:
            print("  -> all pages have normal text\n")
            continue

        for p in flagged:
            if p.status == "no_text" and p.char_count == 0:
                reason = "no text at all"
            elif p.status == "no_text":
                reason = f"only {p.char_count} char(s) - likely just a page number/folio, not real content"
            else:
                reason = f"text present but max font size {p.max_font_size}pt < {args.min_font_size}pt"
            print(f"  - page {p.page_number}: {p.status}  ({reason}, {p.char_count} chars)")
        print()

        if not args.report_only:
            out_path = os.path.join(out_dir, fname)
            patch_pdf(result, out_path, args.marker,
                      visible=not args.invisible, font_size=args.font_size)
            print(f"  -> patched copy written to {out_path}\n")

    if args.report_json:
        serializable = [
            {
                "path": r.path,
                "num_pages": r.num_pages,
                "pages": [p.__dict__ for p in r.pages],
            }
            for r in all_results
        ]
        with open(args.report_json, "w") as f:
            json.dump(serializable, f, indent=2)
        print(f"Full report saved to {args.report_json}")

    # Quick sanity check: re-run pdfminer on the patched files to confirm
    if not args.report_only:
        print("Verifying patched files are now detected as having text...")
        for r in all_results:
            if not r.flagged_pages:
                continue
            out_path = os.path.join(out_dir, os.path.basename(r.path))
            verify = analyze_pdf(out_path, min_font_size=args.min_font_size, min_char_count=args.min_char_count)
            still_bad = [p for p in verify.flagged_pages if p.status == "no_text"]
            fname = os.path.basename(out_path)
            if still_bad:
                print(f"  [!] {fname}: pages still with no text: {[p.page_number for p in still_bad]}")
            else:
                print(f"  [ok] {fname}: previously flagged pages now contain detectable text")


if __name__ == "__main__":
    main()
