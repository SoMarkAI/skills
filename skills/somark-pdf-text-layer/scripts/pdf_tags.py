"""Link restored text to the PDF reading order and table structure tree."""

from __future__ import annotations

from dataclasses import dataclass

from pypdf.generic import ArrayObject, BooleanObject, DictionaryObject, IndirectObject, NumberObject

from pdf_overlay import dictionary, name


SCOPES = {"row": "Row", "rowgroup": "Row", "col": "Column", "colgroup": "Column"}


@dataclass(frozen=True)
class MarkedRun:
    start: int
    end: int
    role: str
    mcid: int


def children(node):
    raw_value = node.get("/K")
    if raw_value is None:
        return ArrayObject()
    value = raw_value.get_object()
    if isinstance(value, ArrayObject):
        return ArrayObject(value)
    return ArrayObject([raw_value])


def number_tree_entries(reference, visited=None):
    if reference is None:
        return {}
    if visited is None:
        visited = set()
    node = reference.get_object()
    if not isinstance(node, DictionaryObject) or id(node) in visited:
        return {}
    visited.add(id(node))
    direct = node.get("/Nums", ArrayObject()).get_object()
    entries = {int(direct[i]): direct[i + 1] for i in range(0, len(direct) - 1, 2)}
    for child in node.get("/Kids", ArrayObject()).get_object():
        entries.update(number_tree_entries(child, visited))
    return entries


class StructureWriter:
    """Preserve existing tag references and append the restored content."""

    def __init__(self, writer):
        self.writer = writer
        catalog = writer.root_object
        existing = catalog.get("/StructTreeRoot")
        if existing and isinstance(existing.get_object(), DictionaryObject):
            self.root = self.reference(existing)
        else:
            self.root = writer._add_object(dictionary(Type=name("StructTreeRoot")))
            catalog[name("StructTreeRoot")] = self.root
        root = self.root.get_object()
        self.entries = number_tree_entries(root.get("/ParentTree"))
        self.next_key = max(max(self.entries, default=-1) + 1, int(root.get("/ParentTreeNextKey", 0)))
        root_children = children(root)
        first = root_children[0].get_object() if len(root_children) == 1 else None
        if isinstance(first, DictionaryObject) and first.get("/S") == "/Document":
            self.container = self.reference(root_children[0])
            root[name("K")] = self.container
        elif not root_children:
            self.container = self.element("Document", self.root)
            root[name("K")] = self.container
        else:
            self.container = self.root
        self.items = children(self.container.get_object())
        marks = catalog.get("/MarkInfo")
        marks = DictionaryObject(marks.get_object()) if marks and isinstance(marks.get_object(), DictionaryObject) else DictionaryObject()
        marks[name("Marked")] = BooleanObject(True)
        catalog[name("MarkInfo")] = marks

    def reference(self, value):
        if isinstance(value, IndirectObject):
            return value
        return self.writer._add_object(value)

    def element(self, role, parent, page=None):
        value = dictionary(Type=name("StructElem"), S=name(role), P=parent)
        if page is not None:
            value[name("Pg")] = page
        return self.writer._add_object(value)

    def page(self, page, blocks):
        page_ref = page.indirect_reference
        old_key = page.get("/StructParents")
        parent_entry = self.entries.get(old_key)
        old_items = parent_entry.get_object() if parent_entry is not None else None
        if isinstance(old_items, ArrayObject):
            key = int(old_key)
            marked_contents = ArrayObject(old_items)
        else:
            key = self.next_key
            self.next_key += 1
            page[name("StructParents")] = NumberObject(key)
            marked_contents = ArrayObject()
        runs = []
        cursor = 0

        def mark(node, role, start, end):
            mcid = len(marked_contents)
            marked_contents.append(node)
            node.get_object()[name("K")] = NumberObject(mcid)
            runs.append(MarkedRun(start, end, role, mcid))

        for block in blocks:
            ranges = block.get("ranges")
            if not ranges:
                continue
            table = block.get("table")
            if table:
                table_ref, table_runs = self.table(page_ref, table, ranges, cursor, mark)
                self.items.append(table_ref)
                if table_runs != len(ranges):
                    raise RuntimeError("Table placement has no matching source cell")
            else:
                role = "Formula" if "formula_source" in block else "P"
                block_ref = self.element(role, self.container, page_ref)
                mark(block_ref, role, cursor, cursor + len(ranges))
                self.items.append(block_ref)
            cursor += len(ranges)
        if runs:
            self.entries[key] = self.writer._add_object(marked_contents)
        return runs, cursor

    def table(self, page_ref, table, ranges, start, mark):
        table_ref = self.element("Table", self.container, page_ref)
        row_refs = ArrayObject()
        position = 0
        for row in table["rows"]:
            row_ref = self.element("TR", table_ref, page_ref)
            cell_refs = ArrayObject()
            for cell in row:
                role = "TH" if cell["header"] else "TD"
                cell_ref = self.element(role, row_ref, page_ref)
                attrs = dictionary(O=name("Table"))
                for key, field in (("RowSpan", "rowspan"), ("ColSpan", "colspan")):
                    if cell[field] > 1:
                        attrs[name(key)] = NumberObject(cell[field])
                scope = SCOPES.get(cell["scope"])
                if role == "TH" and scope:
                    attrs[name("Scope")] = name(scope)
                if len(attrs) > 1:
                    cell_ref.get_object()[name("A")] = attrs
                first = position
                end_offset = cell["offset"] + len(cell["text"])
                while position < len(ranges) and cell["offset"] <= ranges[position]["offset"] < end_offset:
                    position += 1
                mark(cell_ref, role, start + first, start + position)
                cell_refs.append(cell_ref)
            row_ref.get_object()[name("K")] = cell_refs
            row_refs.append(row_ref)
        table_ref.get_object()[name("K")] = row_refs
        return table_ref, position

    def finish(self):
        self.container.get_object()[name("K")] = self.items
        pairs = ArrayObject()
        for key, value in sorted(self.entries.items()):
            pairs.extend((NumberObject(key), value))
        root = self.root.get_object()
        root[name("ParentTree")] = self.writer._add_object(dictionary(Nums=pairs))
        root[name("ParentTreeNextKey")] = NumberObject(self.next_key)
