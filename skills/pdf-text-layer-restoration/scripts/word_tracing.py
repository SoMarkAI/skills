"""Map SoMark raw UTF-16 trace ranges to the recovered PDF text."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from html import unescape
import math
import re

from somark_content import INLINE_MATH, MARKDOWN_LINK, TEXT_TYPES, TableParser, latex_text


SourceSpan = tuple[int, int] | None
LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"


@dataclass(frozen=True)
class TraceSpan:
    start: int
    end: int
    bbox: tuple[float, float, float, float]
    source_start: int
    source_end: int


def _utf16_boundaries(content):
    boundaries = {0: 0}
    offset = 0
    for end, char in enumerate(content, 1):
        offset += 2 if ord(char) > 0xFFFF else 1
        boundaries[offset] = end
    return boundaries


def _rewrite(text, origins, pattern, replacement):
    parts, mapped, cursor = [], [], 0
    for match in re.finditer(pattern, text):
        parts.append(text[cursor:match.start()])
        mapped.extend(origins[cursor:match.start()])
        value, positions = replacement(match)
        parts.append(value)
        mapped.extend(positions)
        cursor = match.end()
    parts.append(text[cursor:])
    mapped.extend(origins[cursor:])
    return "".join(parts), mapped


def _combine(origins):
    """Return the full source span only when every contributing range is adjacent."""
    if not origins or origins[0] is None:
        return None
    first = previous = origins[0]
    for origin in origins[1:]:
        if origin == previous:
            continue
        if origin is None or previous[1] != origin[0]:
            return None
        previous = origin
    return first[0], previous[1]


def _inline_mapping(text, origins, *, markdown=False):
    def mark_formula(match):
        group = 1 if match[1] is not None else 2
        literal = match[group]
        value = latex_text(literal)
        # SoMark also wraps unchanged table amounts such as $17,794.89$.
        if value == literal:
            return value, origins[match.start(group):match.end(group)]
        # LaTeX can reorder characters, so its output has no positional mapping.
        return value, [None] * len(value)

    text, origins = _rewrite(text, origins, INLINE_MATH, mark_formula)
    if markdown:
        for pattern, group in (
            (MARKDOWN_LINK, 1),
            (r"(\*\*|__|~~|\x60)(.+?)\1", 2),
            (r"(?m)^\s{0,3}#{1,6}\s+", None),
        ):
            def preserve_group(match):
                if group is None:
                    return "", []
                return match[group], origins[match.start(group):match.end(group)]

            text, origins = _rewrite(text, origins, pattern, preserve_group)

    parts, mapped, spaces = [], [], []
    for char, origin in zip(text, origins):
        if char.isspace():
            if parts:
                spaces.append(origin)
        elif char.isprintable():
            if spaces:
                parts.append(" ")
                mapped.append(_combine(spaces))
                spaces.clear()
            parts.append(char)
            mapped.append(origin)
    return "".join(parts), mapped


class _LocatedTable(TableParser):
    """Collect each cell's text outside tags and retain the raw offsets of entities."""

    def __init__(self, source):
        super().__init__()
        self.convert_charrefs = False
        self.source = source
        self.line_starts = [0, *(match.end() for match in re.finditer("\n", source))]
        self.origins: list[SourceSpan] = []
        self.cells = []

    def end_cell(self):
        if self.cell is not None:
            self.cells.append(_inline_mapping("".join(self.cell), self.origins))
            self.origins = []
        super().end_cell()

    def handle_starttag(self, tag, attrs):
        cell = self.cell
        size = len(cell) if cell is not None else 0
        super().handle_starttag(tag, attrs)
        if cell is not None and self.cell is cell:
            self.origins.extend([None] * (len(cell) - size))

    def _offset(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def handle_data(self, data):
        if self.cell is not None and not self.hidden:
            start = self._offset()
            self.cell.append(data)
            if not self.source.startswith(data, start):
                self.origins.extend([None] * len(data))
            else:
                self.origins.extend((index, index + 1) for index in range(start, start + len(data)))

    def _reference(self, token):
        if self.cell is not None and not self.hidden:
            start = self._offset()
            end = start + len(token)
            if self.source.startswith(";", end):
                end += 1
            value = unescape(self.source[start:end])
            self.cell.append(value)
            self.origins.extend([(start, end)] * len(value))

    def handle_entityref(self, name):
        self._reference("&" + name)

    def handle_charref(self, name):
        self._reference("&#" + name)


def _content_origins(content, expected, kind, format_name, layout):
    if layout is not None:
        if format_name != "html" and not re.match(r"\s*<table\b", content, flags=re.I):
            return []
        table = _LocatedTable(content)
        table.feed(content)
        table.close()
        table.end_row()
        cells = [cell for row in layout.rows for cell in row]
        if len(cells) != len(table.cells) or any(
            cell.text != found or expected[cell.offset:cell.offset + len(found)] != found
            for cell, (found, _) in zip(cells, table.cells)
        ):
            return []
        origins = [None] * len(expected)
        for cell, (_, mapping) in zip(cells, table.cells):
            origins[cell.offset:cell.offset + len(mapping)] = mapping
        return origins

    if kind not in TEXT_TYPES:
        return []
    position, parts, origins = 0, [], []
    for source_line in content.splitlines(keepends=True):
        line = source_line.rstrip(LINE_BREAKS)
        line_origins = [(i, i + 1) for i in range(position, position + len(line))]
        position += len(source_line)
        text, mapping = _inline_mapping(line, line_origins, markdown=format_name in {"md", "markdown"})
        if text:
            if parts:
                origins.append(None)
            parts.append(text)
            origins.extend(mapping)
    return origins if " ".join(parts) == expected else []


def trace_spans(block, expected, geometry, scale, layout=None):
    """Return non-overlapping source-backed spans in normalized text order."""
    content, entries = block.get("content"), block.get("chars")
    if not isinstance(content, str) or not isinstance(entries, list) or not entries:
        return []
    kind, format_name = (str(block.get(key, "")).casefold() for key in ("type", "format"))
    origins = _content_origins(content, expected, kind, format_name, layout)
    if not origins:
        return []
    boundaries = _utf16_boundaries(content)
    starts, ends = {}, {}
    for index, origin in enumerate(origins):
        if origin is not None:
            starts.setdefault(origin[0], index)
            ends[origin[1]] = index + 1

    candidates = defaultdict(set)
    for entry in entries:
        if not isinstance(entry, (list, tuple)) or len(entry) != 6:
            continue
        source_start, source_end, *coords = entry
        if type(source_start) is not int or type(source_end) is not int or not all(
            type(value) in {int, float} for value in coords
        ):
            continue
        source_from, source_to = boundaries.get(source_start), boundaries.get(source_end)
        start, end = starts.get(source_from), ends.get(source_to)
        if (start is None or end is None or start >= end or expected[start:end].isspace()
                or _combine(origins[start:end]) != (source_from, source_to)):
            continue
        try:
            if not all(map(math.isfinite, coords)):
                continue
            x0, y0, x1, y1 = geometry.from_somark(scale, coords)
        except (OverflowError, ValueError):
            continue
        if x0 < x1 and y0 < y1:
            candidates[start, end].add(TraceSpan(start, end, (x0, y0, x1, y1), source_start, source_end))

    result, covered = [], set()
    # Prefer finer spans, leaving conflicting boxes for the regular fallback.
    for start, end in sorted(candidates, key=lambda pair: (pair[1] - pair[0], pair[0])):
        alternatives = candidates[start, end]
        indices = range(start, end)
        if len(alternatives) == 1 and covered.isdisjoint(indices):
            result.append(next(iter(alternatives)))
            covered.update(indices)
    return sorted(result, key=lambda span: span.start)
