"""Match SoMark output ranges to character boxes measured on the page image."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from io import BytesIO
import math
import os
import re
import shutil
import subprocess
import unicodedata
from xml.etree import ElementTree


Box = tuple[float, float, float, float]
TOKEN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]|[^\s\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+")
BBOX = re.compile(r"(?:x_bboxes|bbox) (\d+) (\d+) (\d+) (\d+)")
WORD_CONFIDENCE = re.compile(r"x_wconf (\d+(?:\.\d+)?)")
NUMBER = re.compile(r"^[+−-]?\d[\d,.]*(?:[eE][+−-]?\d+)?$")
NUMBER_OCR = re.compile(r"^[+\-]?[\dIlO,.]+(?:[eE][+\-]?[\dIlO]+)?$")
NUMBER_ALIASES = str.maketrans({"I": "1", "l": "1", "O": "0"})
NORMALIZE = str.maketrans({"−": "-", "–": "-", "’": "'", "“": '"', "”": '"' })


@dataclass(frozen=True)
class Glyph:
    text: str
    bbox: Box
    line: int
    confidence: float = 0


@dataclass(frozen=True)
class Placement:
    text: str
    bbox: Box
    precision: str
    offset: int
    segments: tuple[tuple[str, Box], ...] = ()


def union(boxes):
    boxes = list(boxes)
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def canonical(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).translate(NORMALIZE).casefold() if not c.isspace())


class LocalOCR:
    def __init__(self, language, mode):
        self.binary = shutil.which("tesseract") if mode != "block" else None
        self.language = language
        self.note = "not requested" if mode == "block" else None
        if not self.binary and mode != "block":
            self.note = "Tesseract is unavailable"
        if self.binary:
            try:
                result = subprocess.run([self.binary, "--list-langs"], check=True,
                                        capture_output=True, timeout=15, text=True)
                installed = set(result.stdout.splitlines()[1:])
                missing = set(language.split("+")) - installed
                if missing:
                    self.note = f"Tesseract languages unavailable: {', '.join(sorted(missing))}"
                    self.binary = None
            except (OSError, subprocess.SubprocessError) as exc:
                self.note = f"Local OCR failed its dependency check: {exc}"
                self.binary = None
        if self.note and mode == "ocr":
            raise ValueError(self.note)

    def scan(self, image, size, box, *, sparse=False, single_line=False):
        sx, sy = image.width / size[0], image.height / size[1]
        bounds = (max(0, math.floor(box[0] * sx)), max(0, math.floor(box[1] * sy)),
                  min(image.width, math.ceil(box[2] * sx)), min(image.height, math.ceil(box[3] * sy)))
        if bounds[2] - bounds[0] < 4 or bounds[3] - bounds[1] < 4:
            return [], []
        png = BytesIO()
        image.crop(bounds).save(png, format="PNG")
        dpi = str(round(min(sx, sy) * 72))
        page_mode = "7" if single_line else "11" if sparse else "6"
        args = [self.binary, "stdin", "stdout", "-l", self.language, "--dpi", dpi,
                "--psm", page_mode, "-c", "hocr_char_boxes=1",
                "-c", "tessedit_create_hocr=1"]
        result = subprocess.run(args, input=png.getvalue(), check=True, capture_output=True,
                                timeout=35, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
        return read_hocr(result.stdout, bounds[:2], (sx, sy))


def read_hocr(raw, origin, scale):
    result, words = [], []
    tree = ElementTree.fromstring(raw)
    lines = {"ocr_line", "ocr_textfloat", "ocr_header", "ocr_caption"}
    for line_number, line in enumerate(e for e in tree.iter() if e.get("class") in lines):
        for word in (e for e in line.iter() if e.get("class") == "ocrx_word"):
            glyphs = []
            for item in word.iter():
                if item.get("class") != "ocrx_cinfo" or not item.text:
                    continue
                match = BBOX.search(item.get("title", ""))
                if match:
                    box = tuple((int(v) + origin[i % 2]) / scale[i % 2]
                                for i, v in enumerate(match.groups()))
                    if box[2] > box[0] and box[3] > box[1]:
                        glyphs.append(Glyph(item.text, box, line_number))
            if glyphs:
                result.extend(glyphs)
                conf = WORD_CONFIDENCE.search(word.get("title", ""))
                words.append(Glyph("".join(g.text for g in glyphs), union(g.bbox for g in glyphs),
                                   line_number, float(conf[1]) if conf else 0))
    return result, words


def rough_lines(rows, box, *, grid=False):
    result = []
    row_count = len(rows)
    offset = 0
    height = (box[3] - box[1]) / row_count
    for i, row in enumerate(rows):
        y0, y1 = box[1] + height * i, box[1] + height * (i + 1)
        width = (box[2] - box[0]) / len(row)
        for j, cell in enumerate(row):
            if cell:
                x0, x1 = (box[0] + width * j, box[0] + width * (j + 1)) if grid else (box[0], box[2])
                result.append(Placement(cell, (x0, y0, x1, y1), "block", offset))
            offset += len(cell) + 1
    return result


def paragraph_fallback(rows, box):
    if len(rows) != 1 or len(rows[0][0]) < 60:
        return rough_lines(rows, box)
    text = rows[0][0]
    count = round(math.sqrt(len(text) * 0.45 * (box[3] - box[1]) / (box[2] - box[0])))
    if count < 2 or " " not in text:
        return rough_lines(rows, box)
    lines = []
    start = 0
    for step in range(1, count):
        end = text.find(" ", round(len(text) * step / count), len(text) - 1)
        if end < start:
            continue
        lines.append(text[start:end].strip())
        start = end + 1
    if start < len(text):
        lines.append(text[start:].strip())
    return rough_lines([[line] for line in lines if line], box)


def table_placements(layout, box):
    if not layout.columns:
        return []
    x0, y0, x1, y1 = box
    cell_width, cell_height = (x1 - x0) / layout.columns, (y1 - y0) / len(layout.rows)
    return [
        Placement(cell.text, (
            x0 + cell.column * cell_width, y0 + cell.row * cell_height,
            x0 + (cell.column + cell.colspan) * cell_width, y0 + (cell.row + cell.rowspan) * cell_height,
        ), "block", cell.offset)
        for row in layout.rows for cell in row if cell.text
    ]


def align(rows, box, glyphs, words, *, table=False, layout=None):
    """Return source text in reading order with measured or estimated positions."""
    rough = table_placements(layout, box) if layout else rough_lines(rows, box, grid=table)
    if not glyphs or not rough:
        return rough if table else paragraph_fallback(rows, box)
    target = []
    approx = []
    for cell in rough:
        for match in TOKEN.finditer(cell.text):
            width = cell.bbox[2] - cell.bbox[0]
            fraction = match.start() / len(cell.text)
            right = match.end() / len(cell.text)
            fallback = (cell.bbox[0] + width * fraction, cell.bbox[1],
                        cell.bbox[0] + width * right, cell.bbox[3])
            target.append((match.group(), cell.offset + match.start()))
            approx.append(fallback)
    expected = "".join(canonical(t) for t, _ in target)
    observed, observed_boxes = [], []
    for glyph in glyphs:
        value = canonical(glyph.text)
        observed.extend(value)
        observed_boxes.extend([glyph] * len(value))
    numeric_words = defaultdict(list)
    for word in words:
        normalized_word = canonical(word.text)
        if NUMBER.fullmatch(normalized_word):
            numeric_words[normalized_word].append(word)
    numeric_counts = Counter(canonical(token) for token, _ in target if NUMBER.fullmatch(token))
    matched = {}
    for i, j, size in SequenceMatcher(None, expected, observed, autojunk=False).get_matching_blocks():
        matched.update((i + k, j + k) for k in range(size))
    results = []
    cursor = 0
    for token_index, (token, offset) in enumerate(target):
        normalized = canonical(token)
        start = cursor
        cursor += len(normalized)
        indices = [matched.get(k) for k in range(start, cursor)]
        measured = strict_box(indices, observed_boxes) if normalized else None
        if NUMBER.fullmatch(token):
            candidates = numeric_words[normalized]
            if (measured is not None and candidates
                    and (len(candidates) != numeric_counts[normalized]
                         or all(candidate.bbox != measured for candidate in candidates))):
                measured = None
            if measured is None and table and not candidates:
                measured = unique_number(token, target, words, indices, observed_boxes)
        results.append(Placement(token, measured or approx[token_index], "ocr" if measured else "block", offset))
    if not any(p.precision == "ocr" for p in results):
        return rough if table else paragraph_fallback(rows, box)
    return estimated_gaps(results, box, table)


def strict_box(indices, glyphs):
    if not indices or None in indices or indices != list(range(indices[0], indices[0] + len(indices))):
        return None
    units = [glyphs[i] for i in indices]
    if len({unit.line for unit in units}) != 1:
        return None
    return union(unit.bbox for unit in units)


def unique_number(token, target, words, indices, glyphs):
    # Only resolve OCR confusables for values unique on both sides. Duplicates use reading order.
    if sum(value == token for value, _ in target) != 1:
        return None
    candidates = [word for word in words if NUMBER_OCR.fullmatch(word.text)
                  and canonical(word.text.translate(NUMBER_ALIASES)) == canonical(token)]
    if len(candidates) != 1:
        return None
    anchors = [glyphs[i] for i in indices if i is not None]
    if not anchors or any(anchor.line != candidates[0].line for anchor in anchors):
        return None
    return candidates[0].bbox


def estimated_gaps(items, block, table):
    """Constrain unresolved text near surrounding verified content when possible."""
    anchors = [i for i, item in enumerate(items) if item.precision == "ocr"]
    result = []
    index = 0
    anchor_index = 0
    for next_anchor in anchors + [len(items)]:
        if next_anchor > index:
            pending = items[index:next_anchor]
            if table:
                result.extend(pending)
            else:
                left = items[anchors[anchor_index - 1]] if anchor_index else None
                right = items[next_anchor] if next_anchor < len(items) else None
                result.extend(interpolate(pending, left, right, block))
        if next_anchor < len(items):
            result.append(items[next_anchor])
        index = next_anchor + 1
        anchor_index += 1
    return result


def interpolate(pending, left, right, block):
    reference = right or left
    if reference is None:
        return pending
    y0, y1 = reference.bbox[1], reference.bbox[3]
    height = y1 - y0
    same_line = left and right and abs(left.bbox[3] - right.bbox[3]) < height * 0.65
    if same_line and right.bbox[0] > left.bbox[2]:
        x0, x1 = left.bbox[2], right.bbox[0]
    elif right is not None:
        x1 = right.bbox[0]
        x0 = max(block[0], x1 - height * sum(len(p.text) for p in pending) / 2)
    else:
        x0 = left.bbox[2]
        x1 = min(block[2], x0 + height * sum(len(p.text) for p in pending) / 2)
    if x1 <= x0:
        return pending
    total = sum(len(p.text) for p in pending)
    sizes = [len(p.text) * (x1 - x0) / total for p in pending]
    estimated = []
    for item, width in zip(pending, sizes):
        estimated.append(Placement(item.text, (x0, y0, x0 + width, y1), "block", item.offset))
        x0 += width
    return estimated
