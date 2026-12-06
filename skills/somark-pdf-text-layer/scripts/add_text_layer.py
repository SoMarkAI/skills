#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pypdf>=6.21,<7",
#   "pypdfium2>=5.15,<6",
#   "pillow>=10,<13",
#   "fonttools>=4.60,<5",
#   "pylatexenc==2.10",
#   "somark==0.1.0",
# ]
# ///
"""Add a searchable Unicode text layer to a PDF using public SoMark data."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
import errno
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from xml.etree.ElementTree import ParseError

import pypdfium2 as pdfium
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from alignment import LocalOCR, Placement, align, rough_lines
from pdf_overlay import coordinate_size, from_page, write_overlay
from somark_content import FIGURE_TYPES, FORMULA_TYPES, TEXT_TYPES, clean, content_regions, read_pages, sha256


def parse_source(source):
    if not os.environ.get("SOMARK_API_KEY"):
        raise ValueError("Set SOMARK_API_KEY locally, or provide a matching SoMark JSON file")
    from somark import SoMark, SoMarkError
    features = {
        "enable_text_cross_page": False, "enable_table_cross_page": False,
        "enable_inline_image": False, "enable_table_image": False,
        "enable_image_understanding": False, "keep_header_footer": True,
    }
    try:
        with SoMark(max_retries=0, timeout=120) as client:
            task = client.parser.create(str(source), formats=["json"],
                                        element_formats={"image": "none", "formula": "latex", "table": "html"},
                                        extract_config=features)
            print(f"SoMark task submitted: {task.id}", file=sys.stderr, flush=True)
            response = task.wait(timeout=1800)
    except SoMarkError as exc:
        raise ValueError(f"SoMark parsing failed: {exc}") from exc
    if not response.json_output:
        raise ValueError("SoMark completed without JSON output")
    return response.json_output


def source_document(path):
    source = PdfReader(path)
    if source.is_encrypted:
        raise ValueError("Encrypted PDF inputs are unsupported")
    signature = any(field.get("/FT") == "/Sig" and field.get("/V") is not None
                    for field in (source.get_fields() or {}).values())
    if signature:
        raise ValueError("Adding a text layer changes the signed revision. Supply an unsigned copy")
    if not len(source.pages):
        raise ValueError("The PDF has no pages")
    return source


def native_boxes(page, geometry):
    text = page.get_textpage()
    try:
        boxes = []
        for index in range(text.count_chars()):
            codepoint = pdfium.raw.FPDFText_GetUnicode(text.raw, index)
            if 0 < codepoint <= 0x10FFFF and chr(codepoint).isalnum():
                box = geometry.to_display(text.get_charbox(index))
                boxes.append(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2))
        return boxes
    finally:
        text.close()


def normalized_bbox(block, geometry, somark_size):
    bbox = block.get("bbox")
    if not isinstance(bbox, list) or len(bbox) != 4 or not all(
        type(value) in (int, float) and math.isfinite(value) for value in bbox
    ):
        raise ValueError("missing or invalid SoMark bbox")
    return geometry.from_somark(somark_size, bbox)


def has_native_text(box, native):
    return any(box[0] <= x <= box[2] and box[1] <= y <= box[3] for x, y in native)


def image_for(page, rgb=False, dpi=300):
    bitmap = page.render(scale=dpi / 72, grayscale=not rgb)
    try:
        return bitmap.to_pil().copy()
    finally:
        bitmap.close()


def figure_words(words):
    offset = 0
    items = []
    for word in words:
        text = clean(word.text)
        if text and any(char.isalnum() for char in text):
            items.append(Placement(text, word.bbox, "figure_ocr", offset))
            offset += len(text) + 1
    return items


def add_page(page, record, ocr, include_figures):
    geometry = from_page(page)
    scale = coordinate_size(record, geometry)
    native = native_boxes(page, geometry)
    placements, reports = [], []
    image = None
    for i, block in enumerate(record["blocks"]):
        kind = str(block.get("type", "")).casefold()
        formula = kind in FORMULA_TYPES
        figure = kind in FIGURE_TYPES
        table = kind == "table"
        report = {"block_idx": block.get("idx", i), "position": i, "type": kind}
        if not (table or formula or kind in TEXT_TYPES or (figure and include_figures)):
            continue
        reports.append(report)
        try:
            rows = content_regions(block)
            box = normalized_bbox(block, geometry, scale)
        except ValueError as exc:
            report.update(status="skipped", reason=str(exc))
            continue
        if not rows and not figure:
            report.update(status="skipped", reason="no usable text or structured representation")
            continue
        if has_native_text(box, native):
            report.update(status="native", bbox=box)
            continue
        glyphs, words = [], []
        if ocr.binary and (figure or not formula):
            if image is None:
                image = image_for(page)
            try:
                glyphs, words = ocr.scan(image, geometry.size, box, sparse=figure)
            except (OSError, subprocess.SubprocessError, ParseError) as exc:
                report["ocr_warning"] = f"Local OCR failed for this block: {type(exc).__name__}"
        if figure:
            items = figure_words(words)
        elif formula:
            items = rough_lines(rows, box)
            report["formula_source"] = {"format": block.get("format"), "content": block.get("content")}
        else:
            items = align(rows, box, glyphs, words, table=table)
        if not items:
            report.update(status="skipped", bbox=box, reason="no recoverable image text")
            continue
        block_text = " ".join(cell for row in rows for cell in row) if not figure else " ".join(p.text for p in items)
        report.update(status="added", bbox=box, text=block_text, ranges=[asdict(item) for item in items])
        placements.extend(items)
    return geometry, placements, reports


def verify(source, output, plans):
    rendered_source, rendered_output = pdfium.PdfDocument(source), pdfium.PdfDocument(output)
    writer_check = PdfReader(output)
    try:
        if len(rendered_source) != len(rendered_output):
            raise RuntimeError("PDF page count changed")
        for number in range(len(rendered_source)):
            a, b = rendered_source[number], rendered_output[number]
            try:
                if from_page(a) != from_page(b) or image_for(a, rgb=True, dpi=144).tobytes() != image_for(b, rgb=True, dpi=144).tobytes():
                    raise RuntimeError(f"Page {number + 1} changed its appearance or geometry")
                if number in plans:
                    expected = "".join(item.text for item in plans[number][1])
                    extracted = writer_check.pages[number].extract_text() or ""
                    strip_spaces = lambda value: "".join(value.split())
                    if not strip_spaces(extracted).endswith(strip_spaces(expected)):
                        raise RuntimeError(f"Page {number + 1} failed Unicode text verification")
            finally:
                a.close()
                b.close()
    finally:
        rendered_source.close()
        rendered_output.close()
        writer_check.close()


def publish(pending, target):
    # Prefer atomic installation. Some removable or network volumes lack hard links.
    try:
        os.link(pending, target)
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.EXDEV}:
            raise
        with pending.open("rb") as source, target.open("xb") as output:
            try:
                shutil.copyfileobj(source, output)
            except OSError:
                output.close()
                target.unlink()
                raise
    status = target.stat()
    return status.st_dev, status.st_ino


def run(args):
    source = args.source.resolve(strict=True)
    target = (args.output or source.with_name(f"{source.stem}.searchable.pdf")).absolute()
    report = args.report.absolute() if args.report else None
    outputs = [target, report] if report else [target]
    if len(set(outputs)) != len(outputs):
        raise ValueError("Report and PDF must use different paths")
    for path in outputs:
        if path.exists() or path.is_symlink():
            raise ValueError(f"Output already exists: {path}")
        if not path.parent.is_dir():
            raise ValueError(f"Output directory does not exist: {path.parent}")
    document = source_document(source)
    ocr = LocalOCR(args.ocr_lang, args.geometry)
    if args.image_ocr and not ocr.binary:
        raise ValueError("--image-ocr needs a working local Tesseract installation and language data")
    original_hash = sha256(source)
    payload = json.loads(args.json.read_text(encoding="utf-8-sig")) if args.json else parse_source(source)
    records = read_pages(payload, source, len(document.pages), original_hash)
    document.close()
    rendered = pdfium.PdfDocument(source)
    report_pages = []
    plans = {}
    summary = Counter()
    try:
        for number in range(len(records)):
            record = records[number]
            page = rendered[number]
            try:
                geometry, placements, blocks = add_page(page, record, ocr, args.image_ocr)
            finally:
                page.close()
            if placements:
                plans[number] = geometry, placements
            report_pages.append({"page_num": number, "size": geometry.size, "blocks": blocks})
            summary.update(b["status"] for b in blocks)
            summary.update(p.precision for p in placements)
    finally:
        rendered.close()
    if sha256(source) != original_hash:
        raise RuntimeError("Source PDF changed during processing. Run again with a stable file")

    with ExitStack() as staging:
        staged = {}
        if plans:
            directory = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix=".somark-", dir=target.parent)))
            pending = directory / target.name
            write_overlay(source, pending, plans)
            verify(source, pending, plans)
            staged[target] = pending
        if report:
            directory = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix=".somark-", dir=report.parent)))
            pending_report = directory / report.name
            payload = {
                "schema_version": 1, "source": source.name, "source_sha256": original_hash,
                "coordinate_space": "displayed PDF page, top-left origin, PDF points",
                "range_offsets": "zero-based Unicode code-point offsets into normalized block text; rows and cells use one separator",
                "pdf": target.name if plans else None, "ocr_note": ocr.note,
                "summary": dict(summary), "pages": report_pages,
            }
            pending_report.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            staged[report] = pending_report
        published = {}
        try:
            for destination, pending in staged.items():
                published[destination] = publish(pending, destination)
        except OSError:
            for path, identity in published.items():
                if path.exists():
                    status = path.stat()
                    if (status.st_dev, status.st_ino) == identity:
                        path.unlink()
            raise
    print(json.dumps({"output": str(target) if plans else None, "report": str(report) if report else None,
                      "pages_added": len(plans), "summary": dict(summary), "ocr_note": ocr.note}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Original PDF")
    parser.add_argument("json", type=Path, nargs="?", help="Existing SoMark JSON for this PDF")
    parser.add_argument("-o", "--output", type=Path, help="New PDF (default: <source>.searchable.pdf)")
    parser.add_argument("--report", type=Path, help="Save the positioning and compatibility report as JSON")
    parser.add_argument("--geometry", choices=["auto", "ocr", "block"], default="auto",
                        help="Use OCR when available, require the OCR dependency, or rely on block positions")
    parser.add_argument("--ocr-lang", default="eng", help="Tesseract installed language codes, e.g. chi_sim+eng")
    parser.add_argument("--image-ocr", action="store_true", help="Also OCR text inside figure regions locally")
    args = parser.parse_args()
    try:
        run(args)
    except (OSError, ValueError, RuntimeError, PdfReadError, pdfium.PdfiumError) as exc:
        message = str(exc)
        if key := os.environ.get("SOMARK_API_KEY"):
            message = message.replace(key, "[redacted]")
        parser.exit(1, f"Error: {message}\n")


if __name__ == "__main__":
    main()
