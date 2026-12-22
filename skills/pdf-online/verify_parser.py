"""Compare the installed parser with the reviewed files shipped alongside this release.

This is a local integrity check, not a signature. Run it from a trusted PDF Online
installation with python -I. Never import or execute the files being checked.
"""

import argparse
import hashlib
from pathlib import Path


# SoMarkAI/skills, skills/somark-document-parser 1.2.1 (LF line endings).
EXPECTED = {
    "somark_parser.py": "53c4e7c0272f92585c74e3186ca660e5ee1dff18ae43d9146ffacf62105d09bc",
    "somark_auth.py": "ccd4b1947dcc9ee6d039c112916da40dbf6dc1f4f7bd6fad1e2e006a90660db2",
    "SKILL.md": "f4de32dfa89e5bf6be9f2061c1794c54c1ed455f1a61b5b7e9ab6ecea29ebb88",
}


def verify(directory: Path) -> None:
    for name, expected in EXPECTED.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError(f"无法验证解析器文件 {name}")
        content = path.read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError(f"解析器文件 {name} 与已核验版本不一致，请核对安装来源及版本。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parser_dir", type=Path)
    args = parser.parse_args()
    try:
        verify(args.parser_dir)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print("解析器脚本与使用说明和 SoMark 官方 1.2.1 版一致。")
