# SoMark Skills

[中文](./README.zh-CN.md)

> Official [SoMark](https://somark.ai) skills collection for document parsing, image OCR, and intelligent extraction — built for AI agent workflows.

## Install

```bash
npx skills add https://github.com/SoMarkAI/skills
```

Works with Claude Code, Cursor, Cline, OpenCode, and [40+ other agents](https://skills.sh).

---

## Skills

| Skill                         | Description                                                                                                                                                            |
| ----------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **somark-document-parser**    | Parse PDFs, Word, PowerPoint, and images into structured Markdown, JSON                                                                                                |
| **pdf-online**                | Parse a document once with SoMark and publish it as an editable Feishu, DingTalk, or Notion document, spreadsheet, table, or database                                  |
| **PDF Text Layer Restoration** | Add a searchable Unicode text layer to scanned PDFs while preserving the original appearance |
| **image-parser**              | Core image OCR capability that returns text with precise coordinates (OCR + location awareness)                                                                        |
| **illustrations-local-storage** | Persist remote SoMark Markdown images as sequentially named local JPEG files with rewritten Markdown references                                                       |
| **get-catalog-tree**          | Extract a document's heading hierarchy as a reusable nested catalog JSON, preserving page and source-block references                                                  |
| **document-diff**             | Compare two documents and generate a structured diff report showing changes, additions, and deletions                                                                  |
| **contract-reviewer**         | Review contracts for risks, unfair clauses, missing provisions, and key obligations with severity ratings                                                              |
| **resume-parser**             | Parse resumes and CVs into structured JSON profiles with opinionated candidate assessment                                                                              |
| **tender-analyzer**           | Extract qualification requirements, scoring criteria, deadlines, and submission checklists from procurement documents                                                  |
| **paper-digest**              | Deeply analyze academic papers into structured research cards covering methods, results, and contributions                                                             |
| **financial-report-analyzer** | Extract financial metrics, risk signals, and management commentary from annual reports and earnings releases                                                           |
| **pitch-screener**            | Screen startup pitch decks from a VC/angel investor perspective — parses the deck, runs background research via web search, and produces a pre-meeting investment memo |

---

## What it does

When you share a document with your AI agent, SoMark parses it into structured Markdown, JSON that the agent can actually reason over — not just OCR'd text, but proper headings, tables, formulas, and layout.

The image-parser skill goes further: it returns every text block with its exact pixel coordinates on the original image, enabling field extraction, region location, and document automation.

**Supported input formats**

| File type | Extensions | Skills |
| --- | --- | --- |
| PDF | PDF | All parsing skills except `image-parser` |
| Word | DOC, DOCX | All parsing skills except `image-parser` and `pitch-screener` |
| PowerPoint | PPT, PPTX | `somark-document-parser`, `get-catalog-tree`, `document-diff`, `pitch-screener` |
| Excel | XLS, XLSX, XLSM | `get-catalog-tree` only |
| Common images | PNG, JPG, JPEG, BMP, TIFF, WEBP, HEIC, HEIF, GIF | All parsing skills |
| Other images | JP2, DIB, PPM, PGM, PBM, XPM, TGA, DDS, XBM | `somark-document-parser`, `get-catalog-tree` |

These formats apply to the 10 skills that call the SoMark API directly. On the free tier, the scripts accept only PDF, PNG, JPG, JPEG, BMP, TIFF, and WEBP, subject to each skill’s restrictions. For TIFF images, use the `.tiff` extension.

**Example triggers:**

- "Parse this PDF for me"
- "Publish this PDF to Feishu, DingTalk, or Notion as an editable document"
- "Extract the key clauses from this contract"
- "Review this contract for risks"
- "Parse this resume and give me a candidate assessment"
- "Analyze this annual report"
- "Summarize the paper I just uploaded"
- "What changed between these two documents?"
- "Analyze this tender document — what are the qualification requirements?"
- "Convert this document to Markdown"
- "Extract the catalog tree from this document"
- "Turn this SoMark JSON into a nested document outline"
- "What does this image say?"
- "Extract all text with bounding boxes from this image"
- "Find the invoice amount and its position on the page"

---

## Optional parsing features

Both are off by default, and your agent turns them on only when you ask. Most documents need neither.

| Feature | Ask for it when | What to say | What changes |
| --- | --- | --- | --- |
| Page rotation (`enable_page_rotate`) | Scanned or photographed pages are sideways or upside down, or the parsed text comes out garbled or in the wrong order | "The pages are upside down, turn on page rotation" | Pages are turned upright before parsing. Coordinates still refer to the original page |
| Word tracing (`enable_word_tracing`) | You need the position of individual characters, for example to highlight a word in the original or jump to it | "Parse this with word tracing" | The saved JSON file gets the coordinates of each character and becomes several times larger |

- Mention sideways pages before parsing: parsing the same file again uses quota again.
- Available in `somark-document-parser`, `image-parser`, `document-diff`, `contract-reviewer`, `resume-parser`, `tender-analyzer`, `paper-digest`, `financial-report-analyzer`, `pitch-screener`.
- The free tier does not support them: they are ignored and the document is parsed as usual. Use the official API.
- A private deployment has to support these features itself.

---

## Setup

Log in once per machine. The login covers every skill, and the skill guides you through it on first use: it opens the SoMark page in your browser, you choose a project and approve.

To log in yourself, run this in the directory of any installed skill that has a `somark_auth.py`:

```bash
pip install keyring
python somark_auth.py login --region cn       # mainland China (somark.cn)
python somark_auth.py login --region global   # outside mainland China (somark.ai)
```

`python somark_auth.py usage` shows remaining pages and usage per project, `python somark_auth.py status` shows the login in use, and `python somark_auth.py logout` revokes it. The login is kept in the system credential store (Windows Credential Manager, macOS Keychain, Secret Service), never in a file.

**Without a browser or a credential store**, such as in containers and CI, create an API key at [somark.cn](https://somark.cn) or [somark.ai](https://somark.ai) and set it as the environment variable `SOMARK_API_KEY`, in your terminal or in your agent's settings. When a login and a key are both present, the one configured later is used.

**Private deployments.** Set the trusted HTTPS endpoint with `python somark_auth.py use private --url https://your-host/api/v1` or `SOMARK_BASE_URL` before parsing. A one-off `--base-url` cannot select a new private server. Set the deployment's key in `SOMARK_PRIVATE_API_KEY` after switching. If the server requires no key, leave both key variables unset. Keep `SOMARK_API_KEY` for the official API only. HTTP is limited to loopback for development. Requests do not follow redirects. The maximum parsing response size is 128 MiB.

**Free quota:** SoMark offers a free tier:
- Mainland China (中国大陆): Visit the [purchase page](https://somark.cn/workbench/purchase)
- Outside mainland China: Visit the [purchase page](https://somark.ai/studio/purchase)

Follow the instructions there to claim it.

---

## Why SoMark

Most agents struggle with documents because raw PDF/image data loses structure. SoMark preserves:

- **Heading hierarchy** — agents can understand document sections correctly
- **Tables** — fully reconstructed instead of flattened into plain text
- **Formulas and diagrams** — converted to LaTeX or described accurately
- **Multi-column layouts** — reading order is preserved

The result: your agent gives accurate, context-aware answers instead of hallucinating from garbled text.

---

## Limits

| Constraint      | Limit     |
| --------------- | --------- |
| Max file size   | 200 MB    |
| Max pages       | 300 pages |
| QPS per account | 4         |

---

## License

MIT
