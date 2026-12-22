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
    "somark_auth.py": "f03ab81e7c07d0fc97131fbc6723c2cf71202dccb478e6d80e42718f933c8217",
    "SKILL.md": "890227f2a1f6954ae733116e4749660586e3be7069790592e6ddc89eecfc02c5",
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
