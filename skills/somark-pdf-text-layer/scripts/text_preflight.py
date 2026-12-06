"""Check locally whether a PDF already has a usable text layer."""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import subprocess
import unicodedata
from xml.etree.ElementTree import ParseError

from sopdf import Page, Rect

from alignment import canonical
from pdf_overlay import Geometry, from_page, image_for
from page_objects import intersect, page_objects


MOJIBAKE = re.compile(r"\(cid:\d+\)|Ã[\u0080-\u00bf]|Â[\u0080-\u00bf]|â[\u0080-\u009f€][^\s]|ï¿½|ðŸ")
USABLE = {"L", "N", "S"}


@dataclass(frozen=True)
class NativeLayer:
    page: Page
    geometry: Geometry
    readable: int
    characters: int
    broken: int
    longest_broken_run: int


def is_broken(char):
    return char in {"\ufffd", "\ufffc"} or (not char.isspace() and unicodedata.category(char) in {"Cc", "Cn", "Co", "Cs"})


def read_text_layer(page, geometry):
    text = page.get_text(rect=Rect(*geometry.bbox))
    readable = characters = broken = longest_run = run = 0
    for char in text:
        if char.isspace():
            continue
        characters += 1
        if is_broken(char):
            broken += 1
            run += 1
            longest_run = max(longest_run, run)
            continue
        run = 0
        if unicodedata.category(char)[0] in USABLE:
            readable += 1
    broken += sum(len(m.group()) for m in MOJIBAKE.finditer(text))
    return NativeLayer(page, geometry, readable, characters, broken, longest_run)


def compact(text):
    return "".join(char for char in canonical(text) if unicodedata.category(char)[0] in USABLE)


def native_text(box, layer):
    if not layer.readable:
        return ""
    bounds = intersect(layer.geometry.to_pdf(box), layer.geometry.bbox)
    if not bounds:
        return ""
    return compact(layer.page.get_text(rect=Rect(*bounds)))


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


def raster_regions(images, geometry, include_figures):
    width, height = geometry.size
    for image_bounds in images:
        left, top, right, bottom = geometry.to_display(image_bounds)
        left, top, right, bottom = max(0, left), max(0, top), min(width, right), min(height, bottom)
        if right <= left or bottom <= top:
            continue
        page_fraction = (right - left) * (bottom - top) / (width * height)
        if not include_figures and (bottom <= height * 0.10 or top >= height * 0.90):
            continue
        if page_fraction >= (0.005 if include_figures else 0.06):
            yield (left, top, right, bottom), page_fraction


def inspect_page(page, pdf_page, ocr, include_figures=False):
    geometry = from_page(pdf_page)
    layer = read_text_layer(page, geometry)
    quality = {"characters": layer.readable, "unicode_alerts": layer.broken}
    if layer.broken and (layer.characters < 12 or layer.longest_broken_run >= 5
                         or layer.broken / max(1, layer.characters) > 0.025):
        return {"status": "needs_text", "reason": "unreadable_unicode", **quality}
    if not layer.readable:
        extrema = image_for(page, dpi=84).getextrema()
        if extrema[1] - extrema[0] <= 2:
            return {"status": "blank", **quality}
        return {"status": "needs_text", "reason": "no_usable_text", **quality}

    objects = page_objects(pdf_page, geometry.bbox)
    regions = list(raster_regions(objects.images, geometry, include_figures))
    # Outlined lettering can coexist with a searchable page number or header.
    if not regions and layer.readable < 40 and objects.paths >= 20:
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
