from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1] / "skills" / "pdf-online"
sys.path.insert(0, str(ROOT / "platforms" / "dingtalk" / "scripts"))

from somark_dingtalk import document, sheet_route, sheet_reconstruct
import secure_images


class DingTalkImages(unittest.TestCase):
    def test_sheet_uses_the_shared_downloader(self):
        self.assertIs(sheet_route.download_remote_image, secure_images.download_remote_image)
        self.assertIs(sheet_route.stage_local_image, secure_images.stage_local_image)

    def test_document_requires_https_images_without_credentials(self):
        document._validate_document_image_urls("![image](https://cdn.example.org/a.jpg)")
        for url in ("file:///a.jpg", "https://user@cdn.example.org/a.jpg", "http://cdn.example.org/a.jpg"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                document._validate_document_image_urls(f"![image]({url})")

    def test_asset_directory_does_not_follow_links_out(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            assets = root / "assets"
            assets.mkdir()
            outside = root / "private.png"
            outside.write_bytes(b"private")
            (assets / "image.png").symlink_to(outside)
            self.assertEqual(sheet_reconstruct.build_asset_index(str(assets)), {})
