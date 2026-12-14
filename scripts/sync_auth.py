"""Copy somark_auth.py from somark-document-parser into every other skill that calls the SoMark API.

    python scripts/sync_auth.py            copy
    python scripts/sync_auth.py --check    only report copies that differ; exit code 1 when there are any
"""

import sys
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[1] / "skills"
SOURCE = SKILLS / "somark-document-parser" / "somark_auth.py"
COPIES = [
    SKILLS / folder / "somark_auth.py"
    for folder in (
        "contract-reviewer",
        "document-diff",
        "financial-report-analyzer",
        "get-catalog-tree/scripts",
        "image-parser",
        "paper-digest",
        "pitch-screener",
        "resume-parser",
        "tender-analyzer",
    )
]


def outdated() -> list[Path]:
    source = SOURCE.read_text(encoding="utf-8")
    return [copy for copy in COPIES if not copy.exists() or copy.read_text(encoding="utf-8") != source]


def main() -> int:
    check = "--check" in sys.argv[1:]
    copies = outdated()
    for copy in copies:
        if not check:
            copy.write_text(SOURCE.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        print(f"{'differs' if check else 'updated'}: {copy.relative_to(SKILLS.parent).as_posix()}")
    if not copies:
        print("all copies are up to date")
    return 1 if check and copies else 0


if __name__ == "__main__":
    sys.exit(main())
