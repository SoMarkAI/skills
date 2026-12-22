from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "skills" / "pdf-online"
sys.path.insert(0, str(ROOT / "platforms" / "dingtalk" / "scripts"))

from somark_dingtalk import document, sheet_route, sheet_reconstruct
import secure_images


class DingTalkImages(unittest.TestCase):
    def test_sheet_uses_the_shared_downloader(self):
        self.assertIs(sheet_route.download_remote_image, secure_images.download_remote_image)
        self.assertIs(sheet_route.stage_local_image, secure_images.stage_local_image)

    def test_document_keeps_valid_images_and_text_when_other_images_are_refused(self):
        good = "https://cdn.example.org/a.jpg"
        for url in (
            "file:///a.jpg", "https://user@cdn.example.org/a.jpg", "http://cdn.example.org/b.jpg",
            "https://cdn.example.org:8443/b.jpg", "https://127.0.0.1/a.jpg",
        ):
            markdown = f"开始 ![图一]({good}) 中间 ![图二]({url}) 结束"
            with self.subTest(url=url), patch("socket.getaddrinfo") as lookup:
                converted, summary, _ = document._convert(markdown, {"pages": []})
                self.assertEqual(converted, f"开始 ![图一]({good}) 中间 【图片未导入】 结束")
                self.assertNotIn(url, str(summary))
                self.assertTrue(any("Skipped 1" in warning for warning in summary["warnings"]))
                lookup.assert_not_called()

    def test_document_filters_html_and_markdown_from_both_table_payloads(self):
        good = "https://cdn.example.org/good.jpg"
        bad = "http://cdn.example.org/bad.jpg?sig=secret"
        table = (
            f'<table><tr><td>甲<img alt="x > y" src="{bad}"></td>'
            f'<td>乙![blocked]({bad})</td><td><img src="{good}"/></td></tr></table>'
        )
        converted, summary, specs = document._convert(table, {"pages": []})
        self.assertEqual(converted.count("【图片未导入】"), 2)
        self.assertIn(good, converted)
        self.assertIn(good, str(specs))
        self.assertNotIn("secret", str((converted, summary, specs)))
        self.assertTrue(any("Skipped 2" in warning for warning in summary["warnings"]))

    def test_signed_url_is_kept_in_draft_but_not_diagnostics(self):
        url = "https://cdn.example.org/a.png?sig=secret"
        data = {"pages": [{"blocks": [{"type": "figure", "img_url": url, "content": "插图"}]}]}
        converted, summary, _ = document._convert(f"![插图]({url})", data)
        self.assertIn(url, converted)
        self.assertNotIn("secret", str(summary))

    def test_document_filters_json_only_image_without_losing_caption(self):
        block = {"type": "figure", "img_url": "http://cdn.example.org/bad.jpg?sig=secret", "content": "插图说明"}
        data = {"pages": [{"blocks": [block]}]}
        converted, summary, specs = document._convert("正文", data)
        self.assertIn("插图说明", converted)
        self.assertIn("【图片未导入】", converted)
        self.assertNotIn("secret", str((converted, summary, specs)))
        self.assertTrue(any("Skipped 1" in warning for warning in summary["warnings"]))

    def test_asset_directory_does_not_follow_links_out(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            assets = root / "assets"
            assets.mkdir()
            outside = root / "private.png"
            outside.write_bytes(b"private")
            (assets / "image.png").symlink_to(outside)
            self.assertEqual(sheet_reconstruct.build_asset_index(str(assets)), {})
