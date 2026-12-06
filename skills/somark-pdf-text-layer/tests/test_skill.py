# /// script
# requires-python = ">=3.10"
# dependencies = ["pypdf>=6.21,<7", "pypdfium2>=5.15,<6", "pillow>=10,<13", "fonttools>=4.60,<5", "pylatexenc==2.10"]
# ///
"""Offline regression tests for the shipped skill."""

from pathlib import Path
import sys
import tempfile
import unittest

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from add_text_layer import add_page, native_boxes, verify
from alignment import Glyph, LocalOCR, Placement, align
from pdf_overlay import dictionary, from_page, name, stream, write_overlay
from somark_content import content_regions, inline_text, read_pages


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
            doc = pdfium.PdfDocument(source)
            expected = {}
            for number in range(len(doc)):
                page = doc[number]
                geometry = from_page(page)
                expected[number] = geometry, [Placement("例子 𠮷 λ≈3", (40,60,140,74), "block", 0)]
                page.close()
            doc.close()
            self.assertTrue(write_overlay(source, output, expected))
            verify(source, output, expected)
            self.assertTrue(output.read_bytes().startswith(source.read_bytes()))
            pdf = pdfium.PdfDocument(output)
            for number in range(len(pdf)):
                page = pdf[number]
                text = page.get_textpage()
                self.assertIn("例子 𠮷 λ≈3", text.get_text_bounded())
                boxes = native_boxes(page, from_page(page))
                self.assertTrue(all(38 < x < 142 and 57 < y < 77 for x,y in boxes))
                text.close()
                page.close()
            pdf.close()
            self.assertEqual(PdfReader(output).outline[0].title, "Preserved bookmark")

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
            doc = pdfium.PdfDocument(source)
            page = doc[0]
            record = {"page_size":{"w":200,"h":180},"blocks":[
                {"idx":1,"type":"text","bbox":[16,17,90,42],"content":"Native text"},
                {"idx":2,"type":"text","bbox":[16,80,90,102],"content":"Scanned text"},
            ]}
            _, items, report = add_page(page, record, LocalOCR("eng", "block"), False)
            self.assertEqual([block["status"] for block in report], ["native", "added"])
            self.assertEqual([item.text for item in items], ["Scanned text"])
            page.close()
            doc.close()


if __name__ == "__main__":
    unittest.main()
