# CLAUDE.md

This file provides guidance to Claude Code when working with code in this repository.

## Project Overview

SoMark Skills — a collection of AI agent skills for document parsing and image OCR, powered by the [SoMark](https://somark.ai) API. Skills are installable via `npx skills add https://github.com/SoMarkAI/skills` and work with Codex, Cursor, Cline, and other agents.

## Repository Structure

```
skills/
  image-parser/                    # OCR skill: extracts text + bounding-box coordinates from images
  somark-document-parser/          # Document parsing skill: PDF/Word/PPT/images → Markdown/JSON
  document-diff/                   # Compare two documents, generate structured diff report
  contract-reviewer/               # Contract risk review with severity ratings
  resume-parser/                   # Resume → structured JSON + candidate assessment
  tender-analyzer/                 # Extract requirements, scoring criteria, checklists from RFPs
  paper-digest/                    # Academic paper → structured research card
  financial-report-analyzer/       # Annual report → financial metrics, risk signals, management commentary
  pitch-screener/                  # VC/angel pre-meeting investment memo (deck parse + web background research)
```

Each skill has `SKILL.md` (frontmatter with name/description/metadata + usage instructions), `_meta.json` (slug + version), a Python script, and `somark_auth.py` (login and API requests, the same file in every skill that calls the API).

## Key Architecture Differences Between Skills

- **image-parser** uses the **sync** SoMark endpoint (`/parse/sync`) and stdlib-only (`urllib`). No external dependencies except `keyring` for the login.
- All other skills use the **async** SoMark endpoint (`/parse/async` + `/parse/async_check` polling) and require `aiohttp`.
- **pitch-screener** additionally uses web search (via available MCP tools) for background research after parsing.

## Running the Scripts

```bash
# Contract reviewer (single file)
python skills/contract-reviewer/contract_reviewer.py -f <contract_file> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# Document diff (two files)
python skills/document-diff/document_diff.py -f1 <original_file> -f2 <new_file> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# Financial report analyzer (single file)
python skills/financial-report-analyzer/financial_report_analyzer.py -f <report_file> -o <output_dir> --output-formats '["markdown", "json", "somarkdown"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# Image parser (single file)
python skills/image-parser/image_parser.py -f <image_path> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# Image parser (directory)
python skills/image-parser/image_parser.py -d <image_dir> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# Paper digest (single file)
python skills/paper-digest/paper_digest.py -f <paper_file> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# Pitch screener (single file)
python skills/pitch-screener/pitch_screener.py -f <pitch_file> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# Resume parser (single file)
python skills/resume-parser/resume_parser.py -f <resume_file> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# SoMark document parser (single file)
python skills/somark-document-parser/somark_parser.py -f <file_path> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# SoMark document parser (directory)
python skills/somark-document-parser/somark_parser.py -d <dir_path> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'

# Tender analyzer (single file)
python skills/tender-analyzer/tender_analyzer.py -f <tender_file> -o <output_dir> --output-formats '["markdown", "json"]' --element-formats '{"image": "url", "formula": "latex", "table": "html", "cs": "image"}' --feature-config '{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_title_level_recognition": false, "enable_inline_image": true, "enable_table_image": true, "enable_image_understanding": true, "keep_header_footer": false}'
```

The scripts need a SoMark login (`python skills/somark-document-parser/somark_auth.py login`) or the `SOMARK_API_KEY` environment variable. They exit with code 3 when there is neither.

## Login and API requests

`somark_auth.py` holds the browser login (the same flow as `somark login` in the SoMark CLI) and sends every API request. Skills are installed one by one, so each has a copy:

- Edit only `skills/somark-document-parser/somark_auth.py`, then run `python scripts/sync_auth.py`. `python scripts/sync_auth.py --check` and the tests fail when a copy differs.
- Tokens live only in the system credential store. Never write one to a file, a log, an environment variable or an argument, and never add a plaintext fallback.
- A request carries one credential: a Bearer token or the `api_key` form field. Send requests through `Connection.post` (aiohttp) or `Connection.request` (urllib) instead of calling the API directly.
- The token goes only to the API address that the login returned, and redirects are not followed.
- One address and one key, like the CLI's `base_url` and `api_key`: the address is `--base-url`, else `SOMARK_BASE_URL`, else the one saved by `somark_auth.py use oxr|private --url`; the key is `SOMARK_API_KEY` and is never written to a file. The address decides the tier: none or official is `api`, `free-oxr.somark.cn`/`.ai` is `oxr` (no credential), anything else is private. The login goes only to its own address. An address given in `--base-url` gets `SOMARK_API_KEY` unless the key is set up with an address elsewhere. Switching tiers or sites ends the login and freezes the current values of `SOMARK_API_KEY` and `SOMARK_BASE_URL` until they change; `use api`, login and logout remove the saved address.
- Call `connection.check_upload(file_path)` before uploading a file. It refuses files over the free tier's limits (10 MB, 20 pages, 8 formats) and does nothing on the other tiers.

Tests: `python -m unittest discover tests` (needs `aiohttp` and the dependencies of pdf-text-layer-restoration).

## Conventions

- SKILL.md frontmatter uses the `metadata.openclaw` schema: emoji, `requires.anyBins`, and `primaryEnv`. Do not add `requires.env: SOMARK_API_KEY`: it would hide the skill from users who log in.
- Error messages and CLI output in the Python scripts are in Chinese. `somark_auth.py` follows the language of the machine, like the SoMark CLI.
- The skill name in SKILL.md frontmatter must match the directory name (e.g., `name: image-parser` for `skills/image-parser/`).
