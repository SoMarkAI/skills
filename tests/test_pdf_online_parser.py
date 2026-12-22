from pathlib import Path
import shutil
import sys
import tempfile
import unittest

SKILLS = Path(__file__).resolve().parents[1] / "skills"
sys.path.insert(0, str(SKILLS / "pdf-online"))
import verify_parser


class ParserIntegrity(unittest.TestCase):
    def test_reviewed_parser(self):
        verify_parser.verify(SKILLS / "somark-document-parser")

    def test_mismatched_and_missing_files_fail_without_execution(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            for name in verify_parser.EXPECTED:
                shutil.copyfile(SKILLS / "somark-document-parser" / name, directory / name)
            path = directory / "somark_auth.py"
            path.write_text('raise AssertionError("should never be imported")', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "somark_auth.py"):
                verify_parser.verify(directory)
            path.unlink()
            with self.assertRaisesRegex(ValueError, "somark_auth.py"):
                verify_parser.verify(directory)
