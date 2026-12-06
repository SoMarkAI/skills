# Position report

Request a report with `--report path.json`. `schema_version` is 1. `source_sha256` identifies the original bytes. Use that value before applying highlights to a PDF.

- `preflight` lists the local text-layer decision for each input page. `somark_used` records whether that file used the API. `status: already_searchable` returns the original PDF and has no newly added ranges.
- `pages[].page_num` and `blocks[].position` are zero-based PDF page and original block-array positions. `block_idx` also records the SoMark block ID if present. `size` is the displayed page size in PDF points.
- `bbox` is `[left, top, right, bottom]` in PDF points measured from the top left of the **displayed, cropped, rotated page**. Scale by viewer width and height to draw the box.
- Each added block has `ranges` in semantic order, with `text`, `offset`, `bbox`, and `precision`. Offset is measured in Unicode code points of the block’s `text` field, with one separator between rows and cells. Treat it as an occurrence identifier within this normalized block, not a source JSON UTF-16 offset.
- For a structured table, `blocks[].table` contains `columns` and `rows`. Each cell records its zero-based `row` and `column`, normalized `text` and `offset`, `rowspan`, `colspan`, `header`, and source `scope` when present. Empty cells remain in their rows. A covered grid position under a merged cell is represented by the span of its owning cell.
- `ocr` comes from local OCR matched within the SoMark block. The box may cover a word or token. Matching errors remain possible on poor scans. `block` estimates position from the block or adjacent text. Use it for a coarse page or block highlight. `figure_ocr` comes directly from the local OCR of an image region.
- `status: native` indicates existing PDF text in the region. `status: skipped` includes the reason. `formula_source` preserves the parsed formula representation when an independent formula is added.
- For an audit UI, store `source_sha256 + page_num + position + offset` for the chosen occurrence. A duplicate string on the same page can have distinct range offsets and boxes. Prefer ranges with measured positioning. Use multiple boxes for an excerpt crossing lines.

A report describes generated positions and coverage. It does not certify OCR accuracy or replace visual review of critical figures.
