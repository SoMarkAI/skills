"""Offline security and graceful-degradation checks for pdf-online image imports."""

from base64 import b64decode
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

PDF_ONLINE = Path(__file__).resolve().parents[1] / "skills" / "pdf-online"
sys.path.insert(0, str(PDF_ONLINE / "platforms" / "feishu" / "scripts"))

import apply_feishu_blocks as docs
import apply_sheets_payload as sheets
import secure_images

PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AA"
    "gUBAScY42YAAAAASUVORK5CYII="
)
URL = "https://cdn.example.org/a.png?signature=redacted"
PUBLIC = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))


class FeishuImageSecurity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()

    def test_only_direct_https_urls(self):
        with patch("socket.getaddrinfo") as lookup:
            for url in (
                "http://cdn.example.org/a", "file:///a.png", "https://guest@cdn.example.org/a",
                "https://:pass@cdn.example.org/a", "https://cdn.example.org:444/a",
                "https://cdn.example.org/a\r\nb", "https://[fe80::1%25eth0]/a",
            ):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    secure_images.download_remote_image(url, self.directory)
            lookup.assert_not_called()

    def test_non_public_and_mixed_dns_fail_before_connect(self):
        conn = secure_images._PublicHTTPSConnection("cdn.example.org", timeout=10)
        with patch("socket.getaddrinfo") as lookup, patch("socket.socket") as sock:
            for ip in (
                "127.0.0.1", "10.1.1.1", "169.254.1.1", "224.0.0.1", "100.64.0.1",
                "::1", "::ffff:127.0.0.1", "fd00::1", "fe80::1", "fec0::1", "2002:c0a8:1::1",
            ):
                lookup.return_value = [PUBLIC, (*PUBLIC[:4], (ip, 443))]
                with self.subTest(ip=ip), self.assertRaises(ValueError):
                    conn.connect()
            sock.assert_not_called()

    def test_dns_is_pinned_and_original_tls_name_verified(self):
        conn = secure_images._PublicHTTPSConnection("cdn.example.org", timeout=10)
        self.assertTrue(conn._context.check_hostname)
        with patch("socket.getaddrinfo", return_value=[PUBLIC]) as lookup, \
                patch("socket.socket") as sock, patch.object(conn._context, "wrap_socket") as tls:
            conn.connect()
            lookup.assert_called_once_with("cdn.example.org", 443, type=socket.SOCK_STREAM)
            raw = sock.return_value.__enter__.return_value
            raw.connect.assert_called_once_with(PUBLIC[4])
            tls.assert_called_once_with(raw, server_hostname="cdn.example.org")
            conn.close()

    @patch("secure_images._PublicHTTPSConnection")
    def test_response_checks_before_writing(self, factory):
        conn = factory.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        for status, media, length, body in (
            (302, "image/png", None, PNG),
            (200, "image/png", None, b"<html>not an image</html>"),
            (200, "image/jpeg", None, PNG),
            (200, "text/html", None, PNG),
            (200, "image/png", "101", PNG),
            (200, "image/png", "99", PNG),
            (200, "image/png", None, PNG + b"X" * 100),
        ):
            response.status = status
            response.getheader.side_effect = {"Content-Type": media, "Content-Length": length}.get
            response.read.return_value = body
            with self.subTest(status=status, media=media, length=length), self.assertRaises(ValueError):
                secure_images.download_remote_image(URL, self.directory, max_bytes=100)
            self.assertEqual(list(self.directory.iterdir()), [])
        response.read.return_value = PNG
        path = secure_images.download_remote_image(URL, self.directory, max_bytes=100)
        response.read.assert_called_with(101)
        self.assertEqual(path.suffix, ".png")
        self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(conn.request.call_args.args, ("GET", "/a.png?signature=redacted"))
        self.assertEqual(set(conn.request.call_args.kwargs["headers"]), {"User-Agent"})

    def test_document_download_fails_before_block_creation(self):
        spec = {"block_id": "cell", "insert_table_image": {"source_url": URL}}
        with patch.object(docs, "_run_lark") as lark, \
                patch.object(docs, "download_remote_image", side_effect=ValueError) as download:
            with self.assertRaises(ValueError):
                docs._apply_table_image("doc", "user", spec)
            self.assertEqual(download.call_args.kwargs["max_bytes"], 20 * 1024 * 1024)
            lark.assert_not_called()

    def test_sheet_local_files_need_explicit_root_and_cannot_escape(self):
        folder = self.directory / "assets"
        folder.mkdir()
        outside = self.directory / "private.png"
        outside.write_bytes(PNG)
        (folder / "a.png").symlink_to(outside)
        assets = sheets.build_asset_index(folder)
        self.assertEqual(assets, {})
        item = {"local_path": str(outside), "urls": ["file:///a.png"]}
        with redirect_stderr(StringIO()):
            self.assertIsNone(sheets.resolve_image_path(item, self.directory, {}, assets))
        (folder / "a.png").unlink()
        (folder / "a.png").write_bytes(PNG)
        staged = sheets.resolve_image_path(item, self.directory, {}, sheets.build_asset_index(folder))
        self.assertNotEqual(staged, outside)
        self.assertEqual(staged.read_bytes(), PNG)

    def test_sheet_skips_failed_download_and_upload_then_reuses_cache(self):
        images = [{"cell": cell, "urls": [URL]} for cell in ("A1", "B1", "C1")]
        manifest = {"tables": [{"sheet_name": "table", "images": images}]}
        errors = StringIO()
        with patch.object(sheets, "download_remote_image") as download, \
                patch.object(sheets, "run_lark", side_effect=[RuntimeError(), {}]) as lark, \
                redirect_stderr(errors):
            download.side_effect = [ValueError(URL), self.directory / "a.png"]
            count = sheets.apply_embedded_images(
                "lark-cli", manifest, locator=[], cwd=self.directory,
                max_retries=0, retry_delay=0, inter_image_delay=0,
            )
        self.assertEqual(count, 1)
        self.assertEqual(download.call_count, 2)
        self.assertEqual(lark.call_count, 2)
        self.assertNotIn("signature", errors.getvalue())
        arguments = lark.call_args.args[1]
        self.assertEqual(arguments[arguments.index("--image") + 1], "a.png")

    def test_document_upload_uses_relative_path_inside_staging_directory(self):
        spec = {"block_id": "cell", "insert_table_image": {"source_url": URL}}

        def fetch(url, folder, **kwargs):
            self.assertEqual(url, URL)
            path = folder / "asset.png"
            path.write_bytes(PNG)
            return path

        def cli(args, body=None, *, cwd=None):
            if args[1] == "POST":
                return {"items": [{"block_id": "image"}]}
            if args[1] == "+media-upload":
                self.assertEqual(args[args.index("--file") + 1], "./asset.png")
                self.assertEqual((cwd / "asset.png").read_bytes(), PNG)
                return {"file_token": "uploaded"}
            self.assertEqual(args[1], "PATCH")
            self.assertEqual(body["requests"][0]["replace_image"]["token"], "uploaded")
            return {}

        with patch.object(docs, "_run_lark", side_effect=cli) as lark, \
                patch.object(docs, "download_remote_image", side_effect=fetch):
            self.assertEqual(docs._apply_table_image("doc", "user", spec)["image_block_id"], "image")
            self.assertEqual(lark.call_count, 3)
