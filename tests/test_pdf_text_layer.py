# /// script
# requires-python = ">=3.10"
# dependencies = ["pypdf>=6.21,<7", "sopdf>=0.2,<0.3", "pillow>=10,<13", "fonttools>=4.60,<5", "pylatexenc==2.10"]
# ///
"""Offline regression tests for the shipped skill."""

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import sopdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NumberObject

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "pdf-text-layer-restoration" / "scripts"))

from add_text_layer import add_page, parse_source, run, verify
from alignment import Glyph, LocalOCR, Placement, align
from pdf_overlay import Geometry, array, dictionary, from_page, name, stream, write_overlay
from word_tracing import trace_spans
from page_objects import page_objects
from somark_content import content_regions, inline_text, read_pages, table_layout
from text_preflight import inspect_page


class SkillTests(unittest.TestCase):
    def test_unicode_formula_table_and_currency(self):
        self.assertEqual(inline_text(r"At $\lambda \approx 2$ then $10 and $20."),
                         "At λ ≈ 2 then $10 and $20.")
        fraction = content_regions({"type":"equation", "format":"latex",
                                    "content":r"\frac{a+b}{c} \neq 5\qquad(44)"})
        self.assertEqual(fraction, [["(a+b)/(c) ≠ 5 (44)"]])
        mathml = content_regions({"type":"formula","format":"mathml",
                                  "content":"<math><mfrac><mi>x</mi><mn>2</mn></mfrac></math>"})
        self.assertEqual(mathml, [["(x)/(2)"]])
        self.assertEqual(content_regions({"type":"table","format":"html","content":
                         r"<table><tr><td>&#177;5</td><td>$\lambda$</td></tr></table>"}), [["±5", "λ"]])

    def test_table_grid_preserves_headers_spans_and_empty_cells(self):
        layout = table_layout({
            "type": "table", "format": "html",
            "content": '<table><thead><tr><th rowspan="2" scope="col">Measure</th>'
                       '<th colspan="2">Results</th></tr><tr><th>A</th><th>B</th></tr></thead>'
                       '<tbody><tr><td>Power</td><td></td><td>1321</td></tr></tbody></table>',
        })
        self.assertEqual(layout.columns, 3)
        self.assertEqual(layout.text_rows, [["Measure", "Results"], ["A", "B"], ["Power", "", "1321"]])
        self.assertEqual([(cell.row, cell.column, cell.rowspan, cell.colspan, cell.header)
                          for cell in layout.rows[0]], [(0, 0, 2, 1, True), (0, 1, 1, 2, True)])
        self.assertEqual([cell.column for cell in layout.rows[1]], [1, 2])
        self.assertEqual(layout.rows[2][1].text, "")
        markdown = table_layout({"type":"table","format":"markdown",
                                 "content": r"| Code | Amount |" + "\n|---|---:|\n" + r"| A\|B | 1321 |"})
        self.assertEqual(markdown.text_rows, [["Code", "Amount"], ["A|B", "1321"]])
        self.assertTrue(all(cell.header for cell in markdown.rows[0]))

    def test_table_pdf_links_cells_to_text_and_preserves_previous_tags(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "scan.pdf"
            first, second = base / "tagged.pdf", base / "tagged-twice.pdf"
            fixture_pdf(source, raster=True, words="")
            record = {"page_size": {"w": 200, "h": 180}, "blocks": [
                {"type": "table", "format": "html", "bbox": [10, 20, 180, 95],
                 "content": '<table><tr><th rowspan="2" scope="col">Measure</th>'
                            '<th colspan="2">Results</th></tr><tr><td></td><td>1321</td></tr></table>'},
            ]}
            with sopdf.open(source) as doc:
                geo = from_page(PdfReader(source).pages[0])
                _, placements, report = add_page(doc[0], geo, record, LocalOCR("eng", "block"), False)
            plans = {0:(geo, placements)}
            write_overlay(source, first, plans, blocks={0: report})
            verify(source, first, plans)
            write_overlay(first, second, plans, blocks={0: report})
            verify(first, second, plans)

            for output, count in ((first, 1), (second, 2)):
                reader = PdfReader(output)
                root = reader.root_object["/StructTreeRoot"]
                tables = root["/K"]["/K"]
                self.assertEqual(len(tables), count)
                page = reader.pages[0]
                parent_key, parents = root["/ParentTree"]["/Nums"]
                self.assertEqual(page["/StructParents"], parent_key)
                markers = [operands[1]["/MCID"] for operands, operator in page.get_contents().operations if operator == b"BDC"]
                self.assertEqual(markers, list(range(count * 4)))
                self.assertEqual(len(parents.get_object()), count * 4)
                for index, ref in enumerate(tables):
                    table = ref.get_object()
                    self.assertEqual(table["/S"], "/Table")
                    rows = [item.get_object() for item in table["/K"]]
                    self.assertEqual([row["/S"] for row in rows], ["/TR", "/TR"])
                    header, merged = [cell.get_object() for cell in rows[0]["/K"]]
                    empty, value = [cell.get_object() for cell in rows[1]["/K"]]
                    self.assertEqual((header["/S"], header["/A"]["/RowSpan"], header["/A"]["/Scope"]),
                                     ("/TH", 2, "/Column"))
                    self.assertEqual(merged["/A"]["/ColSpan"], 2)
                    self.assertEqual(empty["/S"], "/TD")
                    self.assertEqual(empty["/K"], index * 4 + 2)
                    self.assertEqual(value["/K"], index * 4 + 3)
                    self.assertEqual(parents.get_object()[value["/K"]], rows[1]["/K"][1])
                reader.close()

    def test_same_value_keeps_separate_occurrences(self):
        expected = "A 12,800.00 B 12,800.00"
        glyphs = [Glyph(char,(i*4,5,i*4+3,12),0) for i,char in enumerate(expected) if char != " "]
        placements = align([[expected]], (0,0,100,20), glyphs, [])
        amounts = [p for p in placements if p.text == "12,800.00"]
        self.assertEqual([p.offset for p in amounts], [2,14])
        self.assertTrue(all(p.precision == "ocr" for p in amounts))
        self.assertLess(amounts[0].bbox[2], amounts[1].bbox[0])

    def test_missing_duplicate_is_not_reported_as_a_measured_occurrence(self):
        text = "First 500, second 500"
        measured = "First 500 second"
        glyphs = [Glyph(c, (i*4,5,i*4+3,12),0) for i,c in enumerate(measured) if c != " "]
        words = [Glyph("500", (24,5,35,12),0)]
        hits = align([[text]], (0,0,100,20), glyphs, words)
        self.assertEqual([hit.precision for hit in hits if hit.text.startswith("500")][-1], "block")

    def test_official_parser_cli_preserves_page_and_content_options(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parser_script = root / "somark_parser.py"
            parser_script.touch()
            metadata = root / "_meta.json"
            source = root / "results_index.pdf"
            source.write_bytes(b"original PDF")
            wrapped = {"data": {"result": {"outputs": {"json": records()}}}}

            supports_tracing = False

            def invoke(command, **options):
                self.assertEqual(command[:2], [sys.executable, str(parser_script.resolve())])
                parser_input = Path(command[command.index("-f") + 1])
                self.assertEqual(parser_input.read_bytes(), source.read_bytes())
                self.assertNotEqual(parser_input.stem, "results_index")
                self.assertEqual(json.loads(command[command.index("--output-formats") + 1]), ["json"])
                elements = json.loads(command[command.index("--element-formats") + 1])
                self.assertEqual(elements, {"image": "none", "formula": "latex", "table": "html"})
                features = json.loads(command[command.index("--feature-config") + 1])
                self.assertFalse(features["enable_text_cross_page"])
                self.assertFalse(features["enable_table_cross_page"])
                self.assertTrue(features["keep_header_footer"])
                self.assertEqual(features.get("enable_word_tracing", False), supports_tracing)
                output = Path(command[command.index("-o") + 1])
                output.mkdir()
                (output / "results_index.json").write_text("{}", encoding="utf-8")
                (output / f"{parser_input.stem}.json").write_text(json.dumps(wrapped), encoding="utf-8")
                return SimpleNamespace(returncode=0)

            with patch.dict("os.environ", {"SOMARK_API_KEY": "test-key"}), \
                    patch("add_text_layer.subprocess.run", side_effect=invoke) as parser:
                self.assertEqual(parse_source(source, parser_script), wrapped)
                metadata.write_text('{"slug":"somark-document-parser","version":"1.2.0"}')
                supports_tracing = True
                self.assertEqual(parse_source(source, parser_script), wrapped)
                supports_tracing = False
                self.assertEqual(parse_source(source, parser_script, word_tracing=False), wrapped)
            self.assertEqual(parser.call_count, 3)

    def test_table_amounts_keep_full_and_partial_search_and_tags(self):
        amount = "17,794.89"
        content = "<table><tr><th>Balance</th></tr>" + f"<tr><td>${amount}$</td></tr>" * 2 + "</table>"
        chars = []
        boxes = []
        widths = (4, 6, 2, 4, 6, 5, 2, 6, 5)
        for start_x, y, start in zip((32, 94), (55, 96),
                                     (content.index(amount), content.rindex(amount))):
            x = start_x
            row = []
            for i, width in enumerate(widths):
                char_box = [x, y, x + width, y + 9]
                row.append(char_box)
                chars.append([start + i, start + i + 1, *char_box])
                x += width + (0.6 if i % 2 else 1.1)
            boxes.append(row)
        record = {"page_size": {"w": 200, "h": 180}, "blocks": [
            {"type": "table", "format": "html", "bbox": [10, 18, 175, 118],
             "content": content, "chars": chars},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / "scan.pdf"
            target = original.with_name("traced.pdf")
            fixture_pdf(original, raster=True, words="")
            with PdfReader(original) as source, sopdf.open(original) as document:
                geometry = from_page(source.pages[0])
                _, placements, blocks = add_page(document[0], geometry, record, LocalOCR("eng", "block"), False)
            traced = [item for item in blocks[0]["ranges"] if item["text"] == amount]
            self.assertEqual([item["position_granularity"] for item in traced], ["character", "character"])
            self.assertNotEqual(traced[0]["source_ranges_utf16"], traced[1]["source_ranges_utf16"])
            plans = {0: (geometry, placements)}
            write_overlay(original, target, plans, blocks={0: blocks})
            verify(original, target, plans)
            with sopdf.open(target) as restored:
                page = restored[0]
                for query, first, last in ((amount, 0, 8), ("794", 3, 5)):
                    hits = sorted(page.search(query), key=lambda rect: -rect.y1)
                    self.assertEqual(len(hits), 2)
                    for bbox, row in zip(hits, boxes):
                        self.assertAlmostEqual(bbox.x0, row[first][0], delta=0.2)
                        self.assertAlmostEqual(bbox.x1, row[last][2], delta=0.2)
                        self.assertEqual(page.get_text(rect=bbox), query)
            with PdfReader(target) as restored:
                self.assertIn("/StructTreeRoot", restored.root_object)
                self.assertIn("/StructParents", restored.pages[0])

    def test_tracing_uses_utf16_offsets_and_rejects_split_surrogate(self):
        block = {"type": "text", "content": "A😀中",
                 "chars": [[1, 2, 10, 8, 16, 20], [3, 4, 35, 8, 45, 20]]}
        spans = trace_spans(block, block["content"], Geometry((0, 0, 100, 100), 0), (100, 100))
        self.assertEqual([(span.start, span.end, span.source_start) for span in spans], [(2, 3, 3)])

    def test_wrapped_json_checks_identity(self):
        sample = {"data":{"result":{"source_sha256":"abc",
                  "outputs":{"json":{"pages":[{"page_num":0,"blocks":[]}]}}}}}
        self.assertEqual(set(read_pages(sample, Path("in.pdf"), 1, "abc")), {0})
        with self.assertRaisesRegex(ValueError, "checksum"):
            read_pages(sample, Path("in.pdf"), 1, "def")

    def test_unicode_and_pdf_geometry_at_four_rotations(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = [Path(directory) / filename for filename in ("source.pdf", "searchable.pdf")]
            writer = PdfWriter()
            for rotation in (0,90,180,270):
                page = writer.add_blank_page(width=320, height=280)
                page.cropbox.lower_left = (20,30)
                page.cropbox.upper_right = (300,260)
                page.rotate(rotation)
            writer.add_outline_item("Preserved bookmark", 0)
            with source.open("wb") as handle:
                writer.write(handle)
            source_pdf = PdfReader(source)
            expected = {
                index: (from_page(page), [Placement("例子 𠮷 λ≈3", (40,60,140,74), "block", 0)])
                for index, page in enumerate(source_pdf.pages)
            }
            source_pdf.close()
            self.assertTrue(write_overlay(source, output, expected))
            verify(source, output, expected)
            self.assertTrue(output.read_bytes().startswith(source.read_bytes()))
            with sopdf.open(output) as pdf:
                for number in range(len(pdf)):
                    page = pdf[number]
                    geometry = expected[number][0]
                    restored = page.get_text(rect=sopdf.Rect(*geometry.to_pdf((38, 57, 142, 77))))
                    self.assertIn("例子 𠮷 λ≈3", restored)
                    hits = page.search("例子")
                    self.assertTrue(hits)
                    left, top, right, bottom = geometry.to_display(tuple(hits[0]))
                    self.assertTrue(38 < left < right < 142 and 57 < top < bottom < 77)
            self.assertEqual(PdfReader(output).outline[0].title, "Preserved bookmark")

    def test_image_inside_form_has_transformed_clipped_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "form-with-image.pdf"
            writer = PdfWriter()
            page = writer.add_blank_page(width=200, height=180)
            image = writer._add_object(stream(b"\0", Type=name("XObject"), Subtype=name("Image"),
                                               Width=NumberObject(1), Height=NumberObject(1),
                                               ColorSpace=name("DeviceGray"), BitsPerComponent=NumberObject(8)))
            form = writer._add_object(stream(b"q 30 0 0 25 2 3 cm /Im Do Q",
                                              Type=name("XObject"), Subtype=name("Form"),
                                              BBox=array([0,0,22,25]), Matrix=array([1,0,0,1,10,7]),
                                              Resources=dictionary(XObject=dictionary(Im=image))))
            page[name("Resources")] = dictionary(XObject=dictionary(Fm=form))
            page[name("Contents")] = writer._add_object(stream(b"q 2 0 0 2 40 20 cm /Fm Do Q"))
            with path.open("wb") as file:
                writer.write(file)
            structure = PdfReader(path).pages[0]
            self.assertEqual(page_objects(structure, from_page(structure).bbox).images, [(64,40,104,84)])

    def test_mixed_page_preserves_native_block_and_fills_other_region(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "mixed.pdf"
            writer = PdfWriter()
            page = writer.add_blank_page(width=200, height=180)
            font = dictionary(Type=name("Font"), Subtype=name("Type1"), BaseFont=name("Helvetica"))
            page[name("Resources")] = dictionary(Font=dictionary(F1=writer._add_object(font)))
            page[name("Contents")] = writer._add_object(stream(b"BT /F1 12 Tf 20 145 Td (Native text) Tj ET"))
            with source.open("wb") as handle:
                writer.write(handle)
            record = {"page_size":{"w":200,"h":180},"blocks":[
                {"idx":1,"type":"text","bbox":[16,17,90,42],"content":"Native text"},
                {"idx":2,"type":"text","bbox":[16,80,90,102],"content":"Scanned text"},
            ]}
            with sopdf.open(source) as doc:
                geometry = from_page(PdfReader(source).pages[0])
                _, items, report = add_page(doc[0], geometry, record, LocalOCR("eng", "block"), False)
            self.assertEqual([block["status"] for block in report], ["native", "added"])
            self.assertEqual([item.text for item in items], ["Scanned text"])


def fixture_pdf(path, *, pages=1, raster=False, words="Original text layer"):
    writer = PdfWriter()
    for index in range(pages):
        page = writer.add_blank_page(width=200, height=180)
        instructions = []
        resources = dictionary()
        if raster:
            pixels = bytes(25 if 12 <= y < 45 and 8 <= x <= 32 else 255
                           for y in range(70) for x in range(50))
            image = writer._add_object(stream(pixels, Type=name("XObject"), Subtype=name("Image"),
                                             Width=NumberObject(50), Height=NumberObject(70),
                                             ColorSpace=name("DeviceGray"), BitsPerComponent=NumberObject(8)))
            resources[name("XObject")] = dictionary(Im=image)
            instructions.append("q 175 0 0 135 10 10 cm /Im Do Q")
        if words and index == 0:
            font = writer._add_object(dictionary(Type=name("Font"), Subtype=name("Type1"), BaseFont=name("Helvetica")))
            resources[name("Font")] = dictionary(F1=font)
            instructions.append(f"BT /F1 12 Tf 20 145 Td ({words}) Tj ET")
        page[name("Resources")] = resources
        page[name("Contents")] = writer._add_object(stream("\n".join(instructions).encode("ascii")))
    with path.open("wb") as handle:
        writer.write(handle)


def arguments(path, **overrides):
    defaults = dict(source=path, json=None, output=None, report=None, geometry="block", ocr_lang="eng",
                    image_ocr=False, force_parse=False, parser_script=None)
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def records():
    return {"pages": [{"page_num": 0, "page_size": {"w": 200, "h": 180}, "blocks": [
        {"idx": 1, "type": "text", "bbox": [20, 75, 155, 95], "content": "Recovered PDF words"},
    ]}]}


class PreflightTests(unittest.TestCase):
    def test_native_pdf_skips_api_even_when_output_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            original, output, report = [base / name for name in ("native.pdf", "present.pdf", "report.json")]
            fixture_pdf(original)
            output.write_bytes(b"preserve this output")
            with patch("add_text_layer.parse_source", side_effect=AssertionError("unexpected SoMark request")):
                result, code = run(arguments(original, output=output, report=report, geometry="ocr", ocr_lang="missing_lang"))
            self.assertEqual((result["status"], code), ("already_searchable", 0))
            self.assertEqual(result["output"], str(original.resolve()))
            self.assertFalse(json.loads(report.read_text())["somark_used"])
            self.assertEqual(output.read_bytes(), b"preserve this output")

    def test_single_native_page_and_blank_page_skip(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "native-with-blank.pdf"
            fixture_pdf(source, pages=2)
            with patch("add_text_layer.parse_source", side_effect=AssertionError("unexpected SoMark request")):
                result, code = run(arguments(source))
            self.assertEqual((result["status"], code), ("already_searchable", 0))
            self.assertEqual([p["status"] for p in result["preflight"]], ["readable", "blank"])

    def test_mixed_folder_only_parses_needed_pdfs_and_reports_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            fixture_pdf(base / "a_native.pdf")
            fixture_pdf(base / "b_scan.PDF", raster=True, words="")
            fixture_pdf(base / "c_partial.pdf", raster=True, words="Native header")
            blank = base / "hidden-original"
            fixture_pdf(blank, raster=True, words="")
            geometry = from_page(PdfReader(blank).pages[0])
            write_overlay(blank, base / "d_broken.pdf", {0:(geometry, [
                Placement("������", (20,75,151,95), "block", 0),
            ])})
            (base / "e_invalid.pdf").write_text("invalid PDF", encoding="utf-8")
            (base / "skip.txt").write_text("ignored", encoding="utf-8")
            with patch("add_text_layer.parse_source", return_value=records()) as parse:
                result, code = run(arguments(base))
            self.assertEqual(code, 1)
            self.assertEqual([call.args[0].name for call in parse.call_args_list],
                             ["b_scan.PDF", "c_partial.pdf", "d_broken.pdf"])
            self.assertEqual(result["summary"], {"already_searchable": 1, "generated": 3, "failed": 1})
            self.assertEqual(result["files"][3]["preflight"][0]["reason"], "unreadable_unicode")
            self.assertEqual(result["files"][2]["preflight"][0]["reason"], "image_coverage_unverified")
            for result_file in result["files"][1:4]:
                self.assertIn("Recovered PDF words", PdfReader(result_file["output"]).pages[0].extract_text())
            self.assertEqual(json.loads(Path(result["report"]).read_text())["summary"], result["summary"])

    def test_scan_validation_checks_word_identity_and_position(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "scan-with-layer.pdf"
            fixture_pdf(source, raster=True, words="Searchable copy")
            with sopdf.open(source) as pdf:
                page = pdf[0]
                structure = PdfReader(source).pages[0]
                words = [Glyph("Searchable", (20, 27, 83, 37), 0, 96), Glyph("copy", (84, 27, 122, 37), 0, 96)]
                ocr = SimpleNamespace(binary=True, scan=lambda *a, **kw: ([], words))
                self.assertEqual(inspect_page(page, structure, ocr)["status"], "readable")
                words.append(Glyph("Missing", (25, 87, 85, 97), 1, 99))
                words.append(Glyph("paragraph", (89, 87, 161, 97), 1, 99))
                self.assertEqual(inspect_page(page, structure, ocr)["reason"], "image_text_not_covered")


if __name__ == "__main__":
    unittest.main()
