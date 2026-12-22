"""Read image regions from existing PDF page contents without decoding the images."""

from __future__ import annotations

from dataclasses import dataclass, field

from pypdf import Transformation
from pypdf.generic import ContentStream


@dataclass
class PageObjects:
    images: list[tuple[float, float, float, float]] = field(default_factory=list)
    paths: int = 0


PAINT_PATH = {b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"}


def transformed_bounds(transform, box):
    x0, y0, x1, y1 = box
    points = [transform.apply_on(p) for p in ((x0, y0), (x0, y1), (x1, y0), (x1, y1))]
    return (min(p[0] for p in points), min(p[1] for p in points),
            max(p[0] for p in points), max(p[1] for p in points))


def intersect(a, b):
    box = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return box if box[0] < box[2] and box[1] < box[3] else None


def page_objects(page, bounds):
    """Count painted paths and locate images in page and form streams."""
    output = PageObjects()
    contents = page.get_contents()
    if contents is not None:
        scan_stream(contents, page.get("/Resources", {}), Transformation(), bounds, output, set())
    return output


def scan_stream(contents, resources, transform, bounds, output, active):
    stack = []
    xobjects = resources.get_object().get("/XObject") if resources else None
    for operands, operator in contents.operations:
        if operator == b"q":
            stack.append(transform)
        elif operator == b"Q" and stack:
            transform = stack.pop()
        elif operator == b"cm" and len(operands) == 6:
            transform = Transformation(tuple(map(float, operands))).transform(transform)
        elif operator in PAINT_PATH:
            output.paths += 1
        elif operator == b"INLINE IMAGE":
            box = intersect(transformed_bounds(transform, (0, 0, 1, 1)), bounds)
            if box:
                output.images.append(box)
        elif operator == b"Do" and operands and xobjects:
            ref = xobjects.get_object().get(operands[0])
            if ref is None:
                continue
            obj = ref.get_object()
            if obj.get("/Subtype") == "/Image":
                box = intersect(transformed_bounds(transform, (0, 0, 1, 1)), bounds)
                if box:
                    output.images.append(box)
            elif obj.get("/Subtype") == "/Form" and id(obj) not in active and len(active) < 15:
                form_matrix = obj.get("/Matrix", (1, 0, 0, 1, 0, 0))
                form_transform = Transformation(tuple(map(float, form_matrix))).transform(transform)
                form_box = obj.get("/BBox")
                clip = intersect(transformed_bounds(form_transform, form_box), bounds) if form_box else bounds
                if clip:
                    stream = ContentStream(obj, contents.pdf)
                    scan_stream(stream, obj.get("/Resources", resources), form_transform, clip,
                                output, active | {id(obj)})
