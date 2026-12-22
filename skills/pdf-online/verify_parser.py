"""Compare the installed parser with the reviewed files shipped alongside this release.

This is a local integrity check, not a signature. Run it from a trusted PDF Online
installation with python -I. Never import or execute the files being checked.
"""

import argparse
import hashlib
from pathlib import Path


# SoMarkAI/skills, skills/somark-document-parser 1.2.1 (LF line endings).
EXPECTED = {
    "somark_parser.py": "f96f295319ec3f96d3bcb735283db396b03d08e5d4637f972b3c4200a9a8d416",
    "somark_auth.py": "65f1fab1c23577e5f6c84eca1bbd6c04596dd91a26dc1f3e3a75f2288aa1aa17",
    "SKILL.md": "bc5570f803482b6a933187b4bcd046dccd52d8bda5fcdebf64fd0ac4949832b2",
}


def verify(directory: Path) -> None:
    for name, expected in EXPECTED.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError(f"无法验证解析器文件 {name}。请确认安装目录正确，且文件完整、未使用符号链接。")
        content = path.read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError(f"解析器文件 {name} 与已核验的 1.2.1 版不一致。请核对来源和版本后重新安装解析器。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parser_dir", type=Path)
    args = parser.parse_args()
    try:
        verify(args.parser_dir)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print("验证通过。解析器脚本及使用说明均与 SoMark 官方 1.2.1 版一致。")
