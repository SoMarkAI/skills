#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pypdf>=6.21,<7",
#   "sopdf>=0.2,<0.3",
#   "pillow>=10,<13",
#   "fonttools>=4.60,<5",
#   "pylatexenc==2.10",
#   "aiohttp>=3.9,<4",
#   "keyring>=25",
# ]
# ///
"""Add a searchable Unicode text layer to a PDF using public SoMark data."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, closing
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

import sopdf
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from alignment import LocalOCR, Placement, align, rough_lines
from pdf_overlay import coordinate_size, from_page, image_for, write_overlay
from somark_content import FIGURE_TYPES, FORMULA_TYPES, TEXT_TYPES, clean, content_regions, read_pages, sha256, table_layout
from text_preflight import covers_block, inspect_page, read_text_layer, region_word_matches
from trace_layout import AMOUNT, locate_tokens, merge_positions, refine_amount
from word_tracing import trace_spans

# The parser's exit code when there is no SoMark login (EXIT_LOGIN_REQUIRED in its somark_auth.py).
EXIT_LOGIN_REQUIRED = 3


def supports_word_tracing(parser_script):
    try:
        metadata = json.loads(parser_script.with_name("_meta.json").read_text(encoding="utf-8"))
        version = tuple(int(part) for part in metadata["version"].split("."))
        return metadata["slug"] == "somark-document-parser" and len(version) == 3 and version >= (1, 2, 0)
    except (KeyError, TypeError, ValueError, AttributeError, OSError):
        return False


def parse_source(source, parser_script, *, word_tracing=True):
    if parser_script is None:
        skills_dir = Path(__file__).resolve().parents[2]
        parser_script = skills_dir / "somark-document-parser" / "somark_parser.py"
    if not parser_script.is_file():
        raise ValueError(
            "Install the official somark-document-parser Skill alongside this Skill, "
            "or pass its somark_parser.py path with --parser-script"
        )
    parser_script = parser_script.resolve()

    elements = {"image": "none", "formula": "latex", "table": "html"}
    features = {
        "enable_text_cross_page": False, "enable_table_cross_page": False,
        "enable_inline_image": False, "enable_table_image": False,
        "enable_image_understanding": False, "keep_header_footer": True,
    }
    if word_tracing and supports_word_tracing(parser_script):
        features["enable_word_tracing"] = True
    with tempfile.TemporaryDirectory(prefix="somark-pdf-parser-") as directory:
        output = Path(directory) / "output"
        parser_input = source
        if source.stem.casefold() == "results_index":
            # The official parser uses this stem for its own run index.
            parser_input = Path(directory) / "source.pdf"
            shutil.copyfile(source, parser_input)
        command = [
            sys.executable, str(parser_script),
            "-f", str(parser_input), "-o", str(output),
            "--output-formats", '["json"]',
            "--element-formats", json.dumps(elements),
            "--feature-config", json.dumps(features),
        ]
        try:
            result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=2100, check=False)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("SoMark parsing timed out after 35 minutes. Retry or supply JSON for this PDF.") from exc
        if result.returncode == EXIT_LOGIN_REQUIRED:
            login_script = parser_script.with_name("somark_auth.py")
            raise ValueError(
                f'Log in to SoMark first: "{sys.executable}" "{login_script}" login\n'
                "Or provide a matching SoMark JSON file"
            )
        if result.returncode:
            raise ValueError("SoMark parsing failed. Check the SoMark login, regional API address, and input PDF")
        parsed = output / f"{parser_input.stem}.json"
        if not parsed.is_file():
            raise ValueError("No JSON output. Check --parser-script or supply the SoMark JSON for this PDF.")
        return json.loads(parsed.read_text(encoding="utf-8-sig"))


def source_info(source):
    if source.is_encrypted:
        raise ValueError("This PDF is encrypted. Provide an unencrypted copy.")
    pages = len(source.pages)
    if not pages:
        raise ValueError("The PDF has no pages")
    signed = any(field.get("/FT") == "/Sig" and field.get("/V") is not None
                 for field in (source.get_fields() or {}).values())
    return pages, signed


def normalized_bbox(block, geometry, somark_size):
    bbox = block.get("bbox")
    if not isinstance(bbox, list) or len(bbox) != 4 or not all(
        type(value) in (int, float) and math.isfinite(value) for value in bbox
    ):
        raise ValueError("missing or invalid SoMark bbox")
    return geometry.from_somark(somark_size, bbox)


def figure_words(words):
    offset = 0
    items = []
    for word in words:
        text = clean(word.text)
        if text and any(char.isalnum() for char in text):
            items.append(Placement(text, word.bbox, "figure_ocr", offset))
            offset += len(text) + 1
    return items


def add_page(page, geometry, record, ocr, include_figures, *, word_tracing=True):
    scale = coordinate_size(record, geometry)
    orientation = record.get("orientation")
    trace_source_page = orientation is None or (
        isinstance(orientation, dict) and orientation.get("bbox_space") == "source_page"
    )
    native = read_text_layer(page, geometry)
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
            layout = table_layout(block) if table else None
            if layout is not None:
                report["table"] = {"columns": layout.columns,
                                   "rows": [[asdict(cell) for cell in row] for row in layout.rows]}
            rows = layout.text_rows if layout is not None else content_regions(block)
            box = normalized_bbox(block, geometry, scale)
        except ValueError as exc:
            report.update(status="skipped", reason=str(exc))
            continue
        if not rows and not figure:
            report.update(status="skipped", reason="no usable text or structured representation")
            continue
        expected = " ".join(cell for row in rows for cell in row)
        if covers_block(box, native, expected):
            report.update(status="native", bbox=box)
            continue
        traced, total = {}, 0
        if word_tracing and trace_source_page and not (figure or formula) and block.get("chars"):
            spans = trace_spans(block, expected, geometry, scale, layout)
            if spans:
                traced, total = locate_tokens(rows, box, layout, spans)
        tightened = set()
        if ocr.binary:
            for offset, (placement, raw_ranges) in traced.items():
                if not AMOUNT.fullmatch(placement.text) or len(placement.segments) != len(placement.text):
                    continue
                if image is None:
                    image = image_for(page)
                left, top, right, bottom = placement.bbox
                margin = (bottom - top) / 3
                region = left - margin, top, right + margin, bottom
                try:
                    local_glyphs, _ = ocr.scan(image, geometry.size, region, single_line=True)
                except (OSError, subprocess.SubprocessError, ParseError):
                    continue
                refined = refine_amount(placement, local_glyphs)
                if refined != placement:
                    traced[offset] = refined, raw_ranges
                    tightened.add(offset)
        fully_traced = bool(traced) and len(traced) == total
        glyphs, words = [], []
        if ocr.binary and not formula and not fully_traced:
            if image is None:
                image = image_for(page)
            try:
                glyphs, words = ocr.scan(image, geometry.size, box, sparse=figure)
            except (OSError, subprocess.SubprocessError, ParseError) as exc:
                report["ocr_warning"] = f"Local OCR failed for this block: {type(exc).__name__}"
        if figure:
            items = figure_words(w for w in words if not region_word_matches(native, w))
        elif formula:
            items = rough_lines(rows, box)
            report["formula_source"] = {"format": block.get("format"), "content": block.get("content")}
        elif fully_traced:
            items = [placement for placement, _ in traced.values()]
        else:
            items = align(rows, box, glyphs, words, table=table, layout=layout)
            if traced:
                items = merge_positions(items, traced)
        if not items:
            report.update(status="skipped", bbox=box, reason="no recoverable image text")
            continue
        block_text = expected if not figure else " ".join(p.text for p in items)
        ranges = []
        for item in items:
            result = asdict(item)
            if item.precision == "somark":
                result["source_ranges_utf16"] = traced[item.offset][1]
                result["position_granularity"] = (
                    "character" if all(len(text) == 1 for text, _ in item.segments) else "range"
                )
                if item.offset in tightened:
                    result["position_source"] = "somark_and_local_ocr"
            if not item.segments:
                result.pop("segments")
            ranges.append(result)
        report.update(status="added", bbox=box, text=block_text, ranges=ranges)
        placements.extend(items)
    return geometry, placements, reports


def verify(source, output, plans):
    with sopdf.open(source) as before, sopdf.open(output) as after, \
            closing(PdfReader(source)) as original_structure, closing(PdfReader(output)) as written_structure:
        if len(before) != len(after):
            raise RuntimeError("PDF page count changed")
        for number in range(len(before)):
            if from_page(original_structure.pages[number]) != from_page(written_structure.pages[number]):
                raise RuntimeError(f"Page {number + 1} changed its geometry")
            a, b = image_for(before[number], rgb=True, dpi=144), image_for(after[number], rgb=True, dpi=144)
            if a.size != b.size or a.tobytes() != b.tobytes():
                raise RuntimeError(f"Page {number + 1} changed its appearance")
            if number in plans:
                expected = "".join(item.text for item in plans[number][1])
                extracted = written_structure.pages[number].extract_text() or ""
                if not "".join(extracted.split()).endswith("".join(expected.split())):
                    raise RuntimeError(f"Page {number + 1} failed Unicode text verification")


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


def check_output(path):
    if path.exists() or path.is_symlink():
        raise ValueError(f"Output already exists: {path}. Choose a new filename to preserve the existing file.")
    if not path.parent.is_dir():
        raise ValueError(f"Create the output directory before retrying: {path.parent}")


def save_results(source, target, plans, report, report_data):
    with ExitStack() as staging:
        staged = {}
        if plans:
            directory = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix=".somark-", dir=target.parent)))
            pending = directory / target.name
            blocks = {p["page_num"]: p["blocks"] for p in report_data["pages"]}
            write_overlay(source, pending, plans, blocks=blocks)
            verify(source, pending, plans)
            staged[target] = pending
        if report:
            directory = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix=".somark-", dir=report.parent)))
            pending_report = directory / report.name
            pending_report.write_text(json.dumps(report_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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


def convert(source, target, report, args, ocr):
    if report:
        check_output(report)
        if target == report:
            raise ValueError("Report and PDF must use different paths")
    original_hash = sha256(source)
    checks, report_pages = [], []
    plans = {}
    summary = Counter()
    used_somark = False
    with closing(PdfReader(source)) as structure:
        num_pages, signed = source_info(structure)
        with sopdf.open(source) as rendered:
            for number in range(num_pages):
                result = inspect_page(rendered[number], structure.pages[number], ocr, args.image_ocr)
                checks.append({"page_num": number, **result})

            if not args.force_parse and all(check["status"] != "needs_text" for check in checks):
                status, result_path = "already_searchable", source
            else:
                if signed:
                    raise ValueError("Adding a text layer changes the signed revision. Supply an unsigned copy")
                check_output(target)
                if (args.geometry == "ocr" or args.image_ocr) and not ocr.binary:
                    raise ValueError(f"Local OCR is required: {ocr.note}")
                used_somark = args.json is None
                payload = (parse_source(source, args.parser_script, word_tracing=args.geometry == "auto") if used_somark
                           else json.loads(args.json.read_text(encoding="utf-8-sig")))
                records = read_pages(payload, source, num_pages, original_hash)
                for check in checks:
                    number = check["page_num"]
                    geometry = from_page(structure.pages[number])
                    if check["status"] == "blank" or (check["status"] == "readable" and not args.force_parse):
                        placements, blocks = [], []
                    else:
                        _, placements, blocks = add_page(
                            rendered[number], geometry, records[number], ocr, args.image_ocr,
                            word_tracing=args.geometry == "auto",
                        )
                    if placements:
                        plans[number] = geometry, placements
                    report_pages.append({"page_num": number, "size": geometry.size, "blocks": blocks})
                    summary.update(b["status"] for b in blocks)
                    summary.update(p.precision for p in placements)
                    summary["structured_tables"] += sum(b["status"] == "added" and "table" in b for b in blocks)
                status, result_path = ("generated", target) if plans else ("no_text_added", None)

    if sha256(source) != original_hash:
        raise RuntimeError("Source PDF changed during processing. Run again with a stable file")
    summary["native_pages"] = sum(check["status"] == "readable" for check in checks)
    report_data = {
        "schema_version": 1, "source": source.name, "source_sha256": original_hash,
        "coordinate_space": "displayed PDF page, top-left origin, PDF points",
        "range_offsets": "zero-based Unicode code-point offsets into normalized block text; rows and cells use one separator",
        "pdf": result_path.name if result_path else None, "status": status, "somark_used": used_somark,
        "ocr_note": ocr.note, "preflight": checks, "summary": dict(summary), "pages": report_pages,
    }
    save_results(source, target, plans, report, report_data)
    return {
        "source": str(source), "status": status, "somark_used": used_somark, "preflight": checks,
        "output": str(result_path) if result_path else None, "report": str(report) if report else None,
        "pages_added": len(plans), "summary": dict(summary), "ocr_note": ocr.note,
    }


EXPECTED_ERRORS = (OSError, ValueError, RuntimeError, PdfReadError)


def error_message(exc):
    message = str(exc)
    if key := os.environ.get("SOMARK_API_KEY"):
        message = message.replace(key, "[redacted]")
    return message


def batch(source, args, ocr):
    if args.json:
        raise ValueError("To use an existing SoMark JSON file, specify the matching PDF instead of a folder.")
    sources = sorted((item for item in source.iterdir() if item.is_file() and item.suffix.casefold() == ".pdf"),
                     key=lambda item: (item.name.casefold(), item.name))
    if not sources:
        raise ValueError("No PDFs found in the input folder. Subfolders are not scanned.")
    destination = args.output.resolve() if args.output else source / "searchable-pdfs"
    if destination == source:
        raise ValueError("Use --output to choose a different folder for batch results.")
    destination.mkdir(parents=True, exist_ok=True)
    report = args.report.absolute() if args.report else destination / "somark-batch.json"
    if args.report:
        check_output(report)
    else:
        index = 1
        while report.exists() or report.is_symlink():
            index += 1
            report = destination / f"somark-batch.{index}.json"
    if report.suffix.casefold() != ".json":
        raise ValueError("The batch report must have a .json extension")
    outcomes = []
    allocated = set()
    for original in sources:
        suffix = ""
        index = 1
        while (target := destination / f"{original.stem}{suffix}.searchable.pdf").name.casefold() in allocated:
            index += 1
            suffix = f"-{index}"
        allocated.add(target.name.casefold())
        try:
            outcomes.append(convert(original, target, None, args, ocr))
        except EXPECTED_ERRORS as exc:
            outcomes.append({"source": str(original), "status": "failed", "error": error_message(exc)})
    summary = dict(Counter(item["status"] for item in outcomes))
    result = {"input_folder": str(source), "output_folder": str(destination), "report": str(report),
              "summary": summary, "files": outcomes}
    save_results(source, None, {}, report, result)
    return result, int(summary.get("failed", 0) > 0)


def run(args):
    source = args.source.resolve(strict=True)
    # A complete native PDF needs neither remote parsing nor a local OCR dependency.
    ocr = LocalOCR(args.ocr_lang, "block" if args.geometry == "block" else "auto")
    if source.is_dir():
        return batch(source, args, ocr)
    if not source.is_file() or source.suffix.casefold() != ".pdf":
        raise ValueError("Supply a PDF file or a folder containing PDFs")
    target = (args.output or source.with_name(f"{source.stem}.searchable.pdf")).absolute()
    report = args.report.absolute() if args.report else None
    return convert(source, target, report, args, ocr), 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Original PDF or a folder of PDFs")
    parser.add_argument("json", type=Path, nargs="?", help="Existing SoMark JSON for this PDF")
    parser.add_argument("--parser-script", type=Path,
                        help="Path to somark_parser.py from the installed somark-document-parser Skill")
    parser.add_argument("-o", "--output", type=Path, help="New PDF for a single file, or output directory for a batch")
    parser.add_argument("--report", type=Path, help="Position report for one PDF, or batch manifest path")
    parser.add_argument("--geometry", choices=["auto", "ocr", "block"], default="auto",
                        help="auto (default) prefers SoMark tracing with local fallback. "
                             "ocr requires Tesseract. block uses block positions.")
    parser.add_argument("--ocr-lang", default="eng", help="Installed Tesseract language codes, e.g. chi_sim+eng (default: eng)")
    parser.add_argument("--image-ocr", action="store_true", help="Also OCR text inside figure regions locally")
    parser.add_argument("--force-parse", action="store_true", help="Continue even when the original text layer passes preflight")
    args = parser.parse_args()
    try:
        result, exit_code = run(args)
    except EXPECTED_ERRORS as exc:
        parser.exit(1, f"Error: {error_message(exc)}\n")
    print(json.dumps(result, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
