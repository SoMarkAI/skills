"""Append Unicode text at PDF render mode 3, leaving original content intact."""

from __future__ import annotations

from collections import defaultdict
from io import BytesIO
import math
from dataclasses import dataclass
import unicodedata

from fontTools.fontBuilder import FontBuilder
from PIL import Image
from fontTools.pens.ttGlyphPen import TTGlyphPen
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject,
)

from alignment import Box, Placement
from page_objects import intersect


def dictionary(**values):
    return DictionaryObject({NameObject("/" + key): value for key, value in values.items()})


def name(value):
    return NameObject("/" + value)


def array(values):
    return ArrayObject(NumberObject(value) for value in values)


def stream(data, **values):
    result = DecodedStreamObject()
    result.set_data(data)
    result.update(dictionary(**values))
    return result.flate_encode()


@dataclass(frozen=True)
class Geometry:
    bbox: Box
    rotation: int

    @property
    def size(self):
        l, b, r, t = self.bbox
        return (t - b, r - l) if self.rotation % 180 else (r - l, t - b)

    @property
    def matrix(self):
        l, b, r, t = self.bbox
        return {
            0: (1, 0, 0, 1, l, b),
            90: (0, 1, -1, 0, r, b),
            180: (-1, 0, 0, -1, r, t),
            270: (0, -1, 1, 0, l, t),
        }[self.rotation]

    def to_display(self, box):
        l, b, r, t = self.bbox
        x0, y0, x1, y1 = box
        return {
            0: (x0 - l, t - y1, x1 - l, t - y0),
            90: (y0 - b, x0 - l, y1 - b, x1 - l),
            180: (r - x1, y0 - b, r - x0, y1 - b),
            270: (t - y1, r - x1, t - y0, r - x0),
        }[self.rotation]

    def to_pdf(self, box):
        a, b, c, d, e, f = self.matrix
        height = self.size[1]
        points = [(a*x + c*(height-y) + e, b*x + d*(height-y) + f)
                  for x in (box[0], box[2]) for y in (box[1], box[3])]
        return (min(x for x, _ in points), min(y for _, y in points),
                max(x for x, _ in points), max(y for _, y in points))

    def from_somark(self, size, box):
        sx, sy = self.size[0] / size[0], self.size[1] / size[1]
        values = [v * (sx, sy)[i % 2] for i, v in enumerate(box)]
        x0, y0, x1, y1 = values
        w, h = self.size
        if min(x0, y0) < -2 or x1 > w + 2 or y1 > h + 2 or x0 >= x1 or y0 >= y1:
            raise ValueError("block is outside the PDF display bounds")
        return max(0.0, x0), max(0.0, y0), min(w, x1), min(h, y1)


def from_page(page):
    media = tuple(map(float, page.mediabox))
    crop = tuple(map(float, page.cropbox))
    return Geometry(intersect(media, crop) or media, page.rotation % 360)


def image_for(page, rgb=False, dpi=300):
    with Image.open(BytesIO(page.render(dpi=dpi))) as image:
        return image.convert("RGB" if rgb else "L")


def width(codepoint):
    # Standard proportional advances improve Latin selection inside each fitted word.
    char = chr(codepoint)
    if unicodedata.category(char) in {"Mn", "Me"}:
        return 0
    if char in " ilI.,:;'!|":
        return 270
    if char in "mwMW@%":
        return 850
    if codepoint >= 0x2E80:
        return 1000
    return 560


@dataclass(frozen=True, order=True)
class FontGlyph:
    codepoint: int
    advance: int
    right: int
    bottom: int = -180
    top: int = 820


def standard_glyph(codepoint):
    advance = width(codepoint)
    return FontGlyph(codepoint, advance, max(1, advance))


def positioned_glyphs(placement):
    """Fit glyph outlines to measured boxes and advances to consecutive origins."""
    segments = placement.segments
    if not segments or "".join(text for text, _ in segments) != placement.text:
        return ()
    if max(box[1] for _, box in segments) >= min(box[3] for _, box in segments):
        return ()

    origin, top, _, bottom = placement.bbox
    size = max(0.5, bottom - top)
    baseline = top + size * 0.82
    scale = 1000 / size
    measurements = []
    for text, (x0, y0, x1, y1) in segments:
        advances = [width(ord(char)) for char in text]
        if not advances or min(advances) <= 0 or x1 <= x0:
            return ()
        step = (x1 - x0) / sum(advances)
        low = round((baseline - y1) * scale)
        high = round((baseline - y0) * scale)
        if high <= low:
            return ()
        position = x0
        for char, advance in zip(text, advances):
            left = round((position - origin) * scale)
            position += advance * step
            right = round((position - origin) * scale)
            measurements.append((ord(char), left, right, low, high))

    if measurements[0][1] != 0:
        return ()
    glyphs = []
    for i, (codepoint, left, right, low, high) in enumerate(measurements):
        next_left = measurements[i + 1][1] if i + 1 < len(measurements) else right
        advance = next_left - left
        ink_width = right - left
        # TrueType outlines and advance widths have finite integer ranges.
        if not 0 < advance <= 32767 or not 0 < ink_width <= 32767:
            return ()
        glyphs.append(FontGlyph(codepoint, advance, ink_width, low, high))
    return tuple(glyphs)


def make_font(writer, unique):
    """Use an embedded, generated metrics font and explicit Unicode maps."""
    glyph_order = [".notdef"] + [f"g{index}" for index in range(1, len(unique) + 1)]
    name_map = {glyph.codepoint: label for glyph, label in zip(unique, glyph_order[1:])}
    glyph_ids = {glyph: index for index, glyph in enumerate(unique, 1)}
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(glyph_order)
    builder.setupCharacterMap(name_map)
    missing = FontGlyph(0, 500, 500)
    advances = [glyph.advance for glyph in unique]
    glyphs = {}
    for label, glyph in zip(glyph_order, (missing, *unique)):
        # Glyph ink excludes the gap to the next origin. Keeping both in one text
        # show lets readers find a complete amount and highlight any substring.
        pen = TTGlyphPen(None)
        pen.moveTo((0, glyph.bottom))
        pen.lineTo((0, glyph.top))
        pen.lineTo((glyph.right, glyph.top))
        pen.lineTo((glyph.right, glyph.bottom))
        pen.closePath()
        glyphs[label] = pen.glyph()
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics(dict(zip(glyph_order, [(500, 0)] + [(v, 0) for v in advances])))
    builder.setupHorizontalHeader(ascent=820, descent=-180)
    builder.setupNameTable({"familyName":"SoMark Invisible Text", "styleName":"Regular",
                            "uniqueFontIdentifier":"SoMark Invisible Text Regular", "psName":"SoMarkInvisibleText"})
    builder.setupOS2(sTypoAscender=820, sTypoDescender=-180, usWinAscent=820, usWinDescent=180)
    builder.setupPost()
    font_buffer = BytesIO()
    builder.save(font_buffer)
    font_data = font_buffer.getvalue()
    font_file = writer._add_object(stream(font_data, Length1=NumberObject(len(font_data))))
    descriptor = writer._add_object(dictionary(
        Type=name("FontDescriptor"), FontName=name("SoMarkInvisibleText"), Flags=NumberObject(4),
        FontBBox=array([
            0, min(-180, *(glyph.bottom for glyph in unique)),
            max(1000, *(glyph.right for glyph in unique)),
            max(820, *(glyph.top for glyph in unique)),
        ]), ItalicAngle=NumberObject(0), Ascent=NumberObject(820),
        Descent=NumberObject(-180), CapHeight=NumberObject(820), StemV=NumberObject(80), FontFile2=font_file,
    ))
    cid_info = dictionary(Registry=TextStringObject("Adobe"), Ordering=TextStringObject("Identity"),
                          Supplement=NumberObject(0))
    cid_font = writer._add_object(dictionary(
        Type=name("Font"), Subtype=name("CIDFontType2"), BaseFont=name("SoMarkInvisibleText"),
        CIDSystemInfo=cid_info, FontDescriptor=descriptor, CIDToGIDMap=name("Identity"),
        W=ArrayObject([NumberObject(1), array(advances)]),
    ))
    cmap = [
        "/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /SoMarkUnicode def", "/CMapType 2 def",
        "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange",
    ]
    entries = list(glyph_ids.items())
    for i in range(0, len(entries), 100):
        chunk = entries[i:i + 100]
        cmap.append(f"{len(chunk)} beginbfchar")
        cmap.extend(f"<{gid:04x}> <{chr(glyph.codepoint).encode('utf-16-be').hex()}>" for glyph, gid in chunk)
        cmap.append("endbfchar")
    cmap.extend(["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"])
    to_unicode = writer._add_object(stream("\n".join(cmap).encode("ascii")))
    font = writer._add_object(dictionary(
        Type=name("Font"), Subtype=name("Type0"), BaseFont=name("SoMarkInvisibleText"), Encoding=name("Identity-H"),
        DescendantFonts=ArrayObject([cid_font]), ToUnicode=to_unicode,
    ))
    return glyph_ids, font


def command(p: Placement, page_height, glyph_ids, resource, space_after, positioned=()):
    x0, y0, x1, y1 = p.bbox
    size = max(0.5, y1 - y0)
    baseline = page_height - (y0 + size * 0.82)
    glyphs = positioned or tuple(standard_glyph(ord(char)) for char in p.text)
    advance = max(270, sum(glyph.advance for glyph in glyphs)) / 1000
    scale = 100 if positioned else (x1 - x0) / (size * advance) * 100
    if space_after:
        glyphs = (*glyphs, standard_glyph(32))
    hex_text = "".join(f"{glyph_ids[glyph]:04x}" for glyph in glyphs)
    return f"BT /{resource} {size:.5f} Tf 3 Tr {scale:.5f} Tz 1 0 0 1 {x0:.5f} {baseline:.5f} Tm <{hex_text}> Tj ET"


def write_overlay(source, output, plans, *, blocks=None):
    writer = PdfWriter(source, incremental=True)
    points = sorted({ord(char) for _, placements in plans.values() for item in placements for char in item.text})
    if not points:
        return False
    fallback_glyphs = {standard_glyph(codepoint) for codepoint in {32, *points}}
    page_glyphs = {
        index: [positioned_glyphs(placement) for placement in placements]
        for index, (_, placements) in plans.items()
    }
    all_glyphs = fallback_glyphs.union(glyph for page in page_glyphs.values() for item in page for glyph in item)
    shared_font = make_font(writer, sorted(all_glyphs)) if len(all_glyphs) <= 64000 else None
    tagger = None
    if blocks and any(block.get("table") and block.get("ranges") for items in blocks.values() for block in items):
        from pdf_tags import StructureWriter
        tagger = StructureWriter(writer)
    for index, (geometry, placements) in plans.items():
        positioned = page_glyphs[index]
        if shared_font is None:
            glyphs = {standard_glyph(ord(char)) for item in placements for char in item.text}
            glyphs.add(standard_glyph(32))
            glyphs.update(glyph for item in positioned for glyph in item)
            if len(glyphs) > 64000:
                raise ValueError("Too many distinct glyph shapes for one page of the PDF text layer")
            glyph_ids, font = make_font(writer, sorted(glyphs))
        else:
            glyph_ids, font = shared_font
        page = writer.pages[index]
        resources = DictionaryObject(page.get("/Resources", DictionaryObject()).get_object())
        fonts = DictionaryObject(resources.get("/Font", DictionaryObject()).get_object())
        resource = "SoMarkText"
        while name(resource) in fonts:
            resource += "L"
        fonts[name(resource)] = font
        resources[name("Font")] = fonts
        page[name("Resources")] = resources
        matrix = " ".join(f"{value:.5f}" for value in geometry.matrix)
        commands = [f"q {matrix} cm"]
        head = defaultdict(list)
        ends = set()
        if tagger is not None:
            runs, count = tagger.page(page, blocks.get(index, ()))
            if count != len(placements):
                raise RuntimeError("PDF structure does not cover restored text")
            for run in runs:
                head[run.start].append(run)
                if run.start < run.end:
                    ends.add(run.end - 1)
        for position, (p, next_item) in enumerate(zip(placements, [*placements[1:], None])):
            for run in head[position]:
                commands.append(f"/{run.role} << /MCID {run.mcid} >> BDC")
                if run.start == run.end:
                    commands.append("EMC")
            space_after = bool(next_item and next_item.offset == p.offset + len(p.text) + 1
                               and next_item.bbox[0] >= p.bbox[2]
                               and min(p.bbox[3], next_item.bbox[3]) > max(p.bbox[1], next_item.bbox[1]))
            commands.append(command(p, geometry.size[1], glyph_ids, resource, space_after, positioned[position]))
            if position in ends:
                commands.append("EMC")
        for run in head[len(placements)]:
            commands.append(f"/{run.role} << /MCID {run.mcid} >> BDC EMC")
        commands.append("Q")
        addition = writer._add_object(stream(("\n".join(commands) + "\n").encode("ascii")))
        contents = page.get("/Contents")
        existing = contents.get_object() if contents is not None else None
        # Isolate the original graphic state so its clipping and transforms cannot affect the layer.
        prefix = writer._add_object(stream(b"q\n"))
        suffix = writer._add_object(stream(b"Q\n"))
        items = list(existing) if isinstance(existing, ArrayObject) else [page.raw_get("/Contents")] if existing is not None else []
        page[name("Contents")] = writer._add_object(ArrayObject([prefix, *items, suffix, addition]))
    if tagger is not None:
        tagger.finish()
    with output.open("wb") as handle:
        writer.write(handle)
    writer.close()
    return True


def coordinate_size(record, geometry):
    try:
        size = (float(record["page_size"]["w"]), float(record["page_size"]["h"]))
        if min(size) <= 0 or not all(map(math.isfinite, size)):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("SoMark JSON is missing a valid page size") from exc
    if abs(geometry.size[0] * size[1] / (geometry.size[1] * size[0]) - 1) > 0.02:
        raise ValueError("SoMark page size differs from the displayed PDF page")
    return size
