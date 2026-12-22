"""Prefer verified SoMark positions while retaining existing fallback text."""

from bisect import bisect_left
from collections import Counter
from dataclasses import replace
import re

from alignment import TOKEN, Placement, rough_lines, table_placements, union


AMOUNT = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.[0-9]{2}")


def locate_tokens(rows, box, layout, spans):
    """Return fully traced logical tokens and the total number of tokens."""
    starts = {span.start: span for span in spans}
    cells = table_placements(layout, box) if layout else rough_lines(rows, box)
    matches = {}
    total = 0
    for cell in cells:
        for token in TOKEN.finditer(cell.text):
            total += 1
            offset = cell.offset + token.start()
            end = cell.offset + token.end()
            cursor = offset
            segments = []
            raw_ranges = []
            while cursor < end and (span := starts.get(cursor)) and cursor < span.end <= end:
                text = cell.text[cursor - cell.offset:span.end - cell.offset]
                if segments and segments[-1][1] == span.bbox:
                    segments[-1] = (segments[-1][0] + text, span.bbox)
                else:
                    segments.append((text, span.bbox))
                raw_ranges.append((span.source_start, span.source_end))
                cursor = span.end
            if cursor != end or not same_line(segments):
                continue
            placement = Placement(token.group(), union(b for _, b in segments), "somark", offset,
                                  segments=tuple(segments))
            matches[offset] = (placement, raw_ranges)

    # One source box reused for independent tokens provides no reliable separation.
    counts = Counter(p.bbox for p, _ in matches.values())
    return {offset: item for offset, item in matches.items() if counts[item[0].bbox] == 1}, total


def same_line(segments):
    if not segments:
        return False
    boxes = [box for _, box in segments]
    shortest = min(box[3] - box[1] for box in boxes)
    if min(box[3] for box in boxes) - max(box[1] for box in boxes) < shortest / 2:
        return False
    return all(left[0] < right[0] and left[2] < right[2]
               for left, right in zip(boxes, boxes[1:]))


def refine_amount(placement, glyphs):
    """Tighten an API-identified amount using a unique exact local OCR match."""
    if not AMOUNT.fullmatch(placement.text) or any(len(text) != 1 for text, _ in placement.segments):
        return placement
    candidates = []
    count = len(placement.text)
    for start in range(len(glyphs) - count + 1):
        run = glyphs[start:start + count]
        if any(len(glyph.text) != 1 or glyph.line != run[0].line for glyph in run):
            continue
        if "".join(glyph.text for glyph in run) != placement.text:
            continue
        bounds = union(glyph.bbox for glyph in run)
        x0, y0, x1, y1 = placement.bbox
        coverage = min(x1, bounds[2]) - max(x0, bounds[0])
        vertical = min(y1, bounds[3]) - max(y0, bounds[1])
        if coverage >= (x1 - x0) * 0.75 and vertical >= (y1 - y0) * 0.5:
            candidates.append(run)
    if len(candidates) != 1:
        return placement
    local = tuple((glyph.text, glyph.bbox) for glyph in candidates[0])
    if not same_line(local):
        # OCR sometimes encloses the preceding digit in the next glyph box.
        # Positive, ordered right edges still distinguish those two glyphs.
        ordered = [local[0]]
        for text, (left, top, right, bottom) in local[1:]:
            previous = ordered[-1][1]
            if left <= previous[0] < previous[2] < right:
                left = previous[2]
            ordered.append((text, (left, top, right, bottom)))
        local = tuple(ordered)
    if not same_line(local):
        # Overlapping OCR glyph boxes are common in photocopies. The outer
        # digits can still tighten a word without moving any interior glyph.
        local = (local[0], *placement.segments[1:-1], local[-1])
    if not same_line(local):
        return placement
    return replace(placement, bbox=union(box for _, box in local), segments=local)


def merge_positions(fallback, traced):
    """Replace traced text in reading order and preserve all unmatched text."""
    offsets = sorted(traced)
    positions = []
    for original in fallback:
        end = original.offset + len(original.text)
        cursor = original.offset
        for offset in offsets[bisect_left(offsets, cursor):bisect_left(offsets, end)]:
            match = traced[offset][0]
            stop = offset + len(match.text)
            if stop > end or original.text[offset - original.offset:stop - original.offset] != match.text:
                continue
            gap = fallback_segment(original, cursor, offset)
            if gap:
                positions.append(gap)
            positions.append(match)
            cursor = stop
        if cursor == original.offset:
            positions.append(original)
        elif gap := fallback_segment(original, cursor, end):
            positions.append(gap)
    return positions


def fallback_segment(original, start, end):
    start, end = start - original.offset, end - original.offset
    fragment = original.text[start:end]
    text = fragment.strip()
    if not text:
        return None
    start += len(fragment) - len(fragment.lstrip())
    end = start + len(text)
    x0, y0, x1, y1 = original.bbox
    step = (x1 - x0) / len(original.text)
    return replace(original, text=text, bbox=(x0 + step * start, y0, x0 + step * end, y1),
                   offset=original.offset + start, segments=(), precision="block")
