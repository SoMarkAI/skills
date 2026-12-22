# Position report

Request a report with `--report path.json`. `schema_version` is 1. `source_sha256` identifies the original bytes. Use that value before applying highlights to a PDF.

- `preflight` lists the local text-layer decision for each input page. `somark_used` records whether that file used the API. `status: already_searchable` returns the original PDF and has no newly added ranges.
- `pages[].page_num` and `blocks[].position` are zero-based PDF page and original block-array positions. `block_idx` also records the SoMark block ID if present. `size` is the displayed page size in PDF points.
- `bbox` is `[left, top, right, bottom]` in PDF points measured from the top left of the **displayed, cropped, rotated page**. Scale by viewer width and height to draw the box.
- Each added block has `ranges` in semantic order, with `text`, `offset`, `bbox`, and `precision`. The `offset` counts Unicode code points in the normalized block’s `text` field, with one separator between rows and cells. It identifies an occurrence within that block.
- For a structured table, `blocks[].table` contains `columns` and `rows`. Each cell records its zero-based `row` and `column`, normalized `text` and `offset`, `rowspan`, `colspan`, `header`, and source `scope` when present. Empty cells remain in their rows. A covered grid position under a merged cell is represented by the span of its owning cell.
- `precision: somark` identifies a range positioned from SoMark tracing. Its `segments` are ordered `[text, bbox]` pairs in the report's PDF coordinate space. `position_granularity` is `character` when all segments cover one Unicode code point each, or `range` when a segment covers multiple code points. Use the relevant segment boxes to highlight part of a word or amount.
- `source_ranges_utf16` lists the half-open `[start, end]` offsets for the matched spans in the original SoMark block `content`. They count UTF-16 code units. Adjacent spans with the same box can share a single output segment. When local OCR matches a traced amount exactly and supplies tighter boxes, `position_source: somark_and_local_ocr` identifies that refinement.
- `ocr` comes from local OCR matched within the SoMark block. The box may cover a word or token. Matching errors remain possible on poor scans. `block` estimates position from the block or adjacent text. Use it for a coarse page or block highlight. `figure_ocr` comes directly from the local OCR of an image region.
- `status: native` indicates existing PDF text in the region. `status: skipped` includes the reason. `formula_source` preserves the parsed formula representation when an independent formula is added.
- For an audit UI, store `source_sha256 + page_num + position + offset` for the chosen occurrence. A duplicate string on the same page can have distinct range offsets and boxes. Prefer ranges with measured positioning. Use multiple boxes for an excerpt crossing lines.

A report describes generated positions and coverage. It does not certify OCR accuracy or replace visual review of critical figures.
