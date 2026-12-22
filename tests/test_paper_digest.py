import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "paper-digest"))

import paper_digest as paper


class PaperResponses(unittest.IsolatedAsyncioTestCase):
    async def test_reject_bad_submission_without_disclosing_remote_text(self):
        for body in (
            {"code": 1107, "message": "sensitive"},
            {"code": False, "data": {"task_id": "t1"}},
            {"code": 0.0, "data": {"task_id": "t1"}},
            {"code": "500", "data": {"task_id": "t1"}},
            {"data": ["sensitive"]},
            {"data": {"task_id": "sensitive\x1b[1m"}},
            {"data": {"task_id": "sensitive" * 32}},
        ):
            connection = Mock(post=AsyncMock(return_value=body))
            with self.subTest(body=body), self.assertRaises(RuntimeError) as error:
                await paper.submit_task(None, connection, Path("study.pdf"), ["json"], {}, {})
            self.assertNotIn("sensitive", str(error.exception))

    async def test_poll_handles_retries_and_legacy_results(self):
        outputs = {"markdown": "摘要", "json": {"pages": []}}
        for result in (outputs, {"outputs": outputs}):
            connection = Mock(post=AsyncMock(side_effect=[
                paper.somark_auth.TemporaryError("retry"),
                {"data": {"status": "QUEUING"}},
                {"data": {"status": "PROCESSING"}},
                {"data": {"task_id": "t1", "status": "SUCCESS", "result": result}},
            ]))
            actual = await paper.poll_task(None, connection, "t1", max_retries=4, interval=0)
            self.assertEqual(actual, outputs)

    async def test_compatible_task_codes_and_transient_states(self):
        outputs = {"markdown": "研究", "json": {}}
        for code in ("0", 0, 200, "200"):
            connection = Mock(post=AsyncMock(side_effect=[
                {"code": code, "data": {"task_id": "t1"}},
                *({"code": code, "data": {"status": state}} for state in ("PENDING", "QUEUED", "RUNNING")),
                {"code": code, "data": {"status": "SUCCESS", "result": {"outputs": outputs}}},
            ]))
            task_id = await paper.submit_task(None, connection, Path("study.pdf"), ["json"], {}, {})
            self.assertEqual(await paper.poll_task(None, connection, task_id, interval=0), outputs)

    async def test_reject_unrelated_or_malformed_task(self):
        for data in (
            {"status": "FAILED", "error": "sensitive"},
            {"status": "SUCCESS", "result": []},
            {"status": "SUCCESS", "task_id": "other", "result": {}},
            {"status": "sensitive"},
        ):
            connection = Mock(post=AsyncMock(return_value={"data": data}))
            with self.subTest(data=data), self.assertRaises(RuntimeError) as error:
                await paper.poll_task(None, connection, "t1", interval=0)
            self.assertNotIn("sensitive", str(error.exception))
            self.assertEqual(connection.post.await_count, 1)


class PaperOutputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"
        self.out.mkdir()

    def save(self, outputs, formats=("markdown", "json"), source="study.pdf"):
        with contextlib.redirect_stdout(io.StringIO()):
            paper.save_outputs(outputs, list(formats), self.root / source, self.out, "https://somark.cn/api/v1", 1.2)
        return json.loads((self.out / "parse_summary.json").read_text(encoding="utf-8"))

    def test_reject_invalid_output_before_replacing_existing_files(self):
        previous = self.out / "study.md"
        previous.write_text("original", encoding="utf-8")
        for outputs in (
            [], {}, {"markdown": "ok"}, {"markdown": [], "json": {}},
            {"markdown": "ok", "json": "not an object"},
            {"markdown": "bad\x00", "json": {}},
            {"markdown": "bad\x1b[0m", "json": {}},
            {"markdown": "ok", "json": {"content": "\ud800"}},
            {"markdown": "ok", "json": [float("nan")]},
        ):
            with self.subTest(outputs=outputs), self.assertRaises(RuntimeError):
                self.save(outputs)
            self.assertEqual(previous.read_text(encoding="utf-8"), "original")
            self.assertEqual(list(self.out.iterdir()), [previous])

    def test_serialized_json_is_validated_and_written_as_an_object(self):
        summary = self.save({"json": '{"pages":[]}'}, formats=["json"])
        self.assertEqual(json.loads(Path(summary["json"]).read_text()), {"pages": []})
        for value in ('"plain text"', 'null', 'false', '42', 'not JSON'):
            with self.assertRaises(RuntimeError):
                self.save({"json": value}, formats=["json"])

    def test_limit_counts_utf8_bytes_across_requested_files(self):
        with patch.object(paper.somark_auth, "MAX_RESPONSE_BYTES", 4):
            with self.assertRaisesRegex(RuntimeError, "大小限制"):
                self.save({"markdown": "文", "json": {}})
            self.assertEqual(list(self.out.iterdir()), [])
            self.save({"markdown": "ok", "json": {}})

    def test_only_requested_outputs_and_preserve_character_coordinates(self):
        body = {"pages": [{"content": "甲", "chars": [[0, 1, 5, 10, 8, 14]]}]}
        outputs = {"markdown": "ignored", "json": body, "file_name": "../bad"}
        summary = self.save(outputs, formats=["json"], source="parse_summary.pdf")
        self.assertIsNone(summary["markdown"])
        self.assertEqual(Path(summary["json"]), self.out / "parse_summary.paper.json")
        self.assertEqual(json.loads(Path(summary["json"]).read_text(encoding="utf-8")), body)
        self.assertEqual(len(list(self.out.iterdir())), 2)
        self.assertFalse((self.root / "bad").exists())

    def test_no_write_through_existing_symlinks(self):
        outside = self.root / "outside"
        outside.write_text("unchanged", encoding="utf-8")
        for name in ("study.md", "study.json", "parse_summary.json"):
            (self.out / name).symlink_to(outside)
        summary = self.save({"markdown": "研究", "json": []})
        self.assertEqual(outside.read_text(encoding="utf-8"), "unchanged")
        self.assertEqual(Path(summary["markdown"]).read_text(encoding="utf-8"), "研究")
        self.assertFalse(any(child.is_symlink() for child in self.out.iterdir()))
