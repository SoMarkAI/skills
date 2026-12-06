"""Translate public SoMark blocks into text suitable for PDF extraction."""

from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
import re
from pathlib import Path
from xml.etree import ElementTree

from pylatexenc.latex2text import LatexNodes2Text, MacroTextSpec, get_default_latex_context_db


TEXT_TYPES = set(
    "text title header footer footnote sider sidebar cate cate_item code choice blank "
    "reference figure_caption table_caption caption list list_item page_number algorithm".split()
)
FORMULA_TYPES = {"equation", "formula", "cs_equation"}
FIGURE_TYPES = {"figure", "image", "chart", "picture"}
INLINE_MATH = re.compile(r"(?<!\\)\$(?![\s$])([^$\n]+?)(?<![\s\\])\$(?![0-9$])|\\\((.+?)\\\)")
MARKDOWN_LINK = re.compile(r"!?\[([^\]\n]*)\]\([^\n)]*\)")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_pages(payload, source, num_pages, source_hash):
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        payload = payload["data"]
    if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
        payload = payload["result"]
    expected_hash = payload.get("source_sha256") if isinstance(payload, dict) else None
    if isinstance(payload, dict) and isinstance(payload.get("outputs"), dict):
        payload = payload["outputs"].get("json")
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict) or not isinstance(payload.get("pages"), list):
        raise ValueError("SoMark JSON must contain a pages array")
    expected_hash = expected_hash or payload.get("source_sha256")
    if expected_hash and expected_hash != source_hash:
        raise ValueError(f"SoMark source checksum does not match {source.name}")
    pages = {}
    for page in payload["pages"]:
        number = page.get("page_num") if isinstance(page, dict) else None
        if type(number) is not int or number < 0 or number in pages:
            raise ValueError("SoMark JSON has a missing, invalid, or duplicate page number")
        blocks = page.get("blocks")
        if not isinstance(blocks, list) or not all(isinstance(block, dict) for block in blocks):
            raise ValueError(f"Page {number + 1} has an invalid blocks array")
        if page.get("merge_content_from_pre_page") or any(b.get("merge_content_from_pre_page") for b in blocks):
            raise ValueError("Parse again with text and table cross-page merging disabled")
        pages[number] = page
    if set(pages) != set(range(num_pages)):
        raise ValueError("SoMark page numbers do not match the input PDF")
    return pages


def _fraction(node, l2tobj):
    arguments = node.nodeargd.argnlist
    numerator, denominator = [l2tobj.nodelist_to_text(group.nodelist) for group in arguments[:2]]
    return f"({numerator})/({denominator})"


def _math_converter():
    context = get_default_latex_context_db()
    context.add_context_category("somark-pdf", macros=[
        MacroTextSpec(name, simplify_repl=_fraction) for name in ("frac", "dfrac", "tfrac")
    ], prepend=True)
    return LatexNodes2Text(latex_context=context, math_mode="text")


MATH_CONVERTER = _math_converter()


def latex_text(value):
    try:
        value = re.sub(r"([_^])\{([^{}]+)\}", r"\1(\2)", value)
        result = MATH_CONVERTER.latex_to_text(value)
        result = re.sub(r"\s*([≈≠≤≥≫≪∼≃±×÷=])\s*", r" \1 ", result)
    except (AttributeError, IndexError, TypeError, ValueError):
        return clean(value)
    return clean(result) or clean(value)


def mathml_text(value):
    def render(node):
        terms = [render(child) for child in node]
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "semantics" and terms:
            return terms[0]
        if tag in {"annotation", "annotation-xml"}:
            return ""
        if tag == "mfrac" and len(terms) == 2:
            return f"({terms[0]})/({terms[1]})"
        if tag in {"msub", "msup", "msubsup"} and len(terms) >= 2:
            suffixes = {"msub": "_", "msup": "^", "msubsup": "_^"}[tag]
            return terms[0] + "".join(f"{operator}({term})" for operator, term in zip(suffixes, terms[1:]))
        if tag == "msqrt":
            return f"√({''.join(terms)})"
        return (node.text or "").strip() + "".join(terms)
    try:
        return clean(render(ElementTree.fromstring(value)))
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid formula MathML") from exc


def clean(text):
    return " ".join("".join(c for c in text if c.isprintable() or c.isspace()).split())


def inline_text(text, *, markdown=False):
    text = INLINE_MATH.sub(lambda match: latex_text(match[1] or match[2]), text)
    if markdown:
        text = MARKDOWN_LINK.sub(r"\1", text)
        text = re.sub(r"(\*\*|__|~~|\x60)(.+?)\1", r"\2", text)
        text = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", text)
    return clean(text)


class TableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = []
        elif tag in {"br", "p"} and self.cell is not None:
            self.cell.append(" ")
        elif tag in {"style", "script"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.cell is not None:
            self.row.append(inline_text("".join(self.cell)))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        elif tag in {"style", "script"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if self.cell is not None and not self.hidden:
            self.cell.append(data)


def table_rows(value, fmt):
    if fmt == "html" or re.match(r"\s*<table\b", value, flags=re.I):
        table = TableParser()
        table.feed(value)
        table.close()
        return [row for row in table.rows if any(row)]
    if fmt in {"md", "markdown"} or (fmt in {"text", "plain", ""} and "|" in value):
        result = []
        for line in value.splitlines():
            cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
            if all(re.fullmatch(r"\s*:?-+:?\s*", cell) for cell in cells):
                continue
            if any(cell.strip() for cell in cells):
                result.append([inline_text(cell.replace(r"\|", "|"), markdown=True) for cell in cells])
        return result
    if fmt in {"text", "plain", ""}:
        return [[inline_text(line)] for line in value.splitlines() if line.strip()]
    return []


def content_regions(block):
    kind = str(block.get("type", "")).casefold()
    fmt = str(block.get("format", "")).casefold()
    content = block.get("content")
    if not isinstance(content, str) or not content.strip():
        return []
    if kind == "table":
        return table_rows(content, fmt)
    if kind in FORMULA_TYPES:
        if fmt == "mathml":
            text = mathml_text(content)
        elif fmt in {"latex", "tex"}:
            text = latex_text(content.removeprefix("$$").removesuffix("$$"))
        elif fmt in {"ascii", "text", "plain", ""}:
            text = inline_text(content)
        else:
            return []
        return [[text]] if text else []
    if kind in TEXT_TYPES:
        lines = [inline_text(line, markdown=fmt in {"markdown", "md"}) for line in content.splitlines()]
        return [[line] for line in lines if line]
    return []
