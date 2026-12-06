"""Check locally whether a PDF already has a usable text layer."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import subprocess
import unicodedata
from xml.etree.ElementTree import ParseError

from pypdfium2 import raw

from alignment import canonical
from pdf_overlay import from_page, image_for


MOJIBAKE = re.compile(r"\(cid:\d+\)|Ã[\u0080-\u00bf]|Â[\u0080-\u00bf]|â[\u0080-\u009f€][^\s]|ï¿½|ðŸ")
USABLE = {"L", "N", "S"}


@dataclass(frozen=True)
class NativeGlyph:
    char: str
    x: float
    y: float


@dataclass
class NativeLayer:
    glyphs: list[NativeGlyph]
    characters: int
    broken: int
    longest_broken_run: int


def is_broken(char):
    return char in {"\ufffd", "\ufffc"} or (not char.isspace() and unicodedata.category(char) in {"Cc", "Cn", "Co", "Cs"})


def read_text_layer(page, geometry):
    glyphs = []
    characters = broken = longest_run = run = 0
    with closing(page.get_textpage()) as text:
        for index in range(text.count_chars()):
            if raw.FPDFText_IsGenerated(text.raw, index) > 0:
                run = 0
                continue
            point = raw.FPDFText_GetUnicode(text.raw, index)
            char = chr(point) if 0 < point <= 0x10FFFF else "\ufffd"
            if char.isspace():
                continue
            characters += 1
            if is_broken(char) or raw.FPDFText_HasUnicodeMapError(text.raw, index) > 0:
                broken += 1
                run += 1
                longest_run = max(longest_run, run)
                continue
            run = 0
            if unicodedata.category(char)[0] not in USABLE:
                continue
            left, top, right, bottom = geometry.to_display(text.get_charbox(index))
            if right > left and bottom > top:
                x, y = (left + right) / 2, (top + bottom) / 2
                if 0 <= x <= geometry.size[0] and 0 <= y <= geometry.size[1]:
                    glyphs.append(NativeGlyph(char, x, y))
        # Includes PDFium-inserted spaces, so mojibake fragments do not span unrelated words.
        broken += sum(len(m.group()) for m in MOJIBAKE.finditer(text.get_text_bounded()))
    return NativeLayer(glyphs, characters, broken, longest_run)


def compact(text):
    return "".join(char for char in canonical(text) if unicodedata.category(char)[0] in USABLE)


def native_text(box, layer):
    left, top, right, bottom = box
    return compact("".join(g.char for g in layer.glyphs if left <= g.x <= right and top <= g.y <= bottom))


def covers_block(box, layer, expected):
    target = compact(expected)
    if not target:
        return False
    observed = native_text(box, layer)
    if target in observed:
        return True
    if len(target) < 12 or not observed:
        return False
    matched = sum(b.size for b in SequenceMatcher(None, target, observed, autojunk=False).get_matching_blocks())
    return matched >= len(target) * 0.88


def region_word_matches(layer, word):
    left, top, right, bottom = word.bbox
    width, height = right - left, bottom - top
    x_margin = min(6, max(2, width * 0.12))
    y_margin = min(5, max(2, height * 0.35))
    captured = native_text((left - x_margin, top - y_margin, right + x_margin, bottom + y_margin), layer)
    expected = compact(word.text)
    return bool(expected and captured and (expected in captured or (
        len(expected) >= 5 and SequenceMatcher(None, expected, captured, autojunk=False).ratio() >= 0.85
    )))


def raster_regions(page, geometry, include_figures):
    width, height = geometry.size
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE]):
        left, top, right, bottom = geometry.to_display(obj.get_bounds())
        left, top, right, bottom = max(0, left), max(0, top), min(width, right), min(height, bottom)
        if right <= left or bottom <= top:
            continue
        page_fraction = (right - left) * (bottom - top) / (width * height)
        if not include_figures and (bottom <= height * 0.10 or top >= height * 0.90):
            continue
        if page_fraction >= (0.005 if include_figures else 0.06):
            yield (left, top, right, bottom), page_fraction


def inspect_page(page, ocr, include_figures=False):
    geometry = from_page(page)
    layer = read_text_layer(page, geometry)
    quality = {"characters": len(layer.glyphs), "unicode_alerts": layer.broken}
    if layer.broken and (layer.characters < 12 or layer.longest_broken_run >= 5
                         or layer.broken / max(1, layer.characters) > 0.025):
        return {"status": "needs_text", "reason": "unreadable_unicode", **quality}
    if not layer.glyphs:
        extrema = image_for(page, dpi=84).getextrema()
        if extrema[1] - extrema[0] <= 2:
            return {"status": "blank", **quality}
        return {"status": "needs_text", "reason": "no_usable_text", **quality}

    regions = list(raster_regions(page, geometry, include_figures))
    # Outlined lettering can coexist with a searchable page number or header.
    if not regions and len(layer.glyphs) < 40:
        path_count = sum(1 for _ in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH]))
        if path_count >= 20:
            regions = [((0, 0, *geometry.size), 1.0)]
    if not regions:
        return {"status": "readable", **quality}
    if not ocr.binary:
        return {"status": "needs_text", "reason": "image_coverage_unverified", **quality}

    image = image_for(page, dpi=220)
    for box, fraction in regions:
        try:
            _, words = ocr.scan(image, geometry.size, box, sparse=True)
        except (OSError, subprocess.SubprocessError, ParseError):
            return {"status": "needs_text", "reason": "image_coverage_unverified", **quality}
        confidence_words = [w for w in words if w.confidence >= 70 and compact(w.text) and (
            len(compact(w.text)) >= 2 or any(ord(c) > 127 and c.isalpha() for c in w.text)
        )]
        total = sum(len(compact(w.text)) for w in confidence_words)
        if not total and fraction >= 0.45:
            return {"status": "needs_text", "reason": "image_coverage_unverified", **quality}
        missing = sum(len(compact(w.text)) for w in confidence_words if not region_word_matches(layer, w))
        if missing and missing >= min(5, total) and missing / total > 0.12:
            return {"status": "needs_text", "reason": "image_text_not_covered", **quality}
    return {"status": "readable", **quality}
