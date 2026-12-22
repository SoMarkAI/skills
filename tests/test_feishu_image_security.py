"""Offline security and graceful-degradation checks for pdf-online image imports."""

from base64 import b64decode
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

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
            report = sheets.apply_embedded_images(
                "lark-cli", manifest, locator=[], cwd=self.directory,
                max_retries=0, retry_delay=0, inter_image_delay=0, assets={},
            )
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["embedded_image_count"], 1)
        self.assertEqual(report["failed_image_count"], 2)
        self.assertEqual(report["image_failures"], [
            {"sheet_name": "table", "cell": "A1", "reason": "image_unavailable"},
            {"sheet_name": "table", "cell": "B1", "reason": "upload_failed"},
        ])
        self.assertNotIn("signature", json.dumps(report))
        self.assertEqual(download.call_count, 2)
        self.assertEqual(lark.call_count, 2)
        self.assertNotIn("signature", errors.getvalue())
        arguments = lark.call_args.args[1]
        self.assertEqual(arguments[arguments.index("--image") + 1], "a.png")

    def test_sheet_missing_local_assets_block_before_any_network_operation(self):
        folder = self.directory / "photos"
        folder.mkdir()
        item = {"cell": "C2", "local_path": "/untrusted/a.png", "urls": [URL]}
        manifest = {"tables": [{"sheet_name": "表格", "images": [item]}]}
        sheets.write_json(self.directory / "manifest.json", manifest)
        sheets.write_json(self.directory / "sheets_payload.json", {"sheets": [{"name": "表格"}]})
        sheets.write_json(self.directory / "styles_payload.json", {"styles": [{"name": "表格"}]})
        argv = ["apply", str(self.directory), "--spreadsheet-token", "mock"]
        for options in ([], ["--asset-dir", str(folder)], ["--asset-dir", str(folder / "missing")]):
            output = StringIO()
            with self.subTest(options=options), patch.object(sys, "argv", argv + options), \
                    patch.object(sheets, "find_lark_cli") as cli, \
                    patch.object(sheets, "download_remote_image") as download, redirect_stdout(output):
                self.assertEqual(sheets.main(), 2)
                cli.assert_not_called()
                download.assert_not_called()
                report = json.loads(output.getvalue())
                self.assertFalse(report["ok"])
                self.assertEqual(report["status"], "blocked")
                self.assertIn("--asset-dir", report["error"])
                self.assertEqual(report["image_failures"][0]["cell"], "C2")
                self.assertNotIn("signature", output.getvalue())

    def test_sheet_broken_local_image_never_triggers_download(self):
        item = {"local_path": "/untrusted/a.png", "urls": [URL]}
        image = self.directory / "a.png"
        image.write_text("bad image")
        assets = sheets.build_asset_index(self.directory)
        with patch.object(sheets, "download_remote_image") as download:
            for index in (assets, {}):
                self.assertIsNone(sheets.resolve_image_path(item, self.directory, {}, index))
            download.assert_not_called()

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

    @patch("secure_images._PublicHTTPSConnection")
    def test_oxr_only_redirects_once_to_its_matching_object(self, factory):
        task, name = "a" * 32, "b" * 64 + ".png"
        source = f"https://free-oxr.somark.cn/api/v1/files/{task}/{name}"
        bucket = secure_images._OXR_STORAGE
        destination = f"https://{bucket}/oxr-free/v1/{task}/assets/{name}?sig=private"
        first, last = MagicMock(), MagicMock()
        redirect = first.getresponse.return_value.__enter__.return_value
        redirect.status = 307
        response = last.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.getheader.side_effect = {"Content-Type": "image/png"}.get
        response.read.return_value = PNG
        redirect.getheader.return_value = destination
        factory.side_effect = [first, last]
        path = secure_images.download_remote_image(source, self.directory)
        self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(factory.call_count, 2)
        self.assertTrue(first.oxr_file and last.oxr_file)
        self.assertEqual(last.request.call_args.args, ("GET", destination.split(bucket)[1]))
        self.assertEqual(set(last.request.call_args.kwargs["headers"]), {"User-Agent"})

        for invalid in (destination.replace(bucket, "cdn.example.org"), destination.replace(task, "c" * 32),
                        destination.replace("https:", "http:"), destination.replace(name, "other.png"),
                        destination.replace(bucket, "localhost"), destination.replace(bucket, "user@" + bucket)):
            factory.side_effect = [first]
            redirect.getheader.return_value = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError) as err:
                secure_images.download_remote_image(source, self.directory)
            self.assertNotIn("private", str(err.exception))

        redirect.getheader.return_value = destination
        response.status = 307
        factory.side_effect = [first, last]
        with self.assertRaises(ValueError):
            secure_images.download_remote_image(source, self.directory)
        for url in (URL, source + "?query=1", source.replace(task, "unrecognized")):
            factory.side_effect = [first]
            with self.assertRaises(ValueError):
                secure_images.download_remote_image(url, self.directory)
            self.assertFalse(first.oxr_file)

    def test_proxy_range_is_not_allowed_for_arbitrary_downloads(self):
        with patch("socket.getaddrinfo") as lookup, patch("socket.socket") as sock:
            for url, addr in (
                (URL, "198.18.0.1"),
                ("https://free-oxr.somark.cn/other", "198.18.0.1"),
                ("https://free-oxr.somark.cn/api/v1/files/" + "a"*32 + "/" + "b"*64 + ".png", "10.0.0.1"),
            ):
                lookup.return_value = [(*PUBLIC[:4], (addr, 443))]
                with self.subTest(url=url), self.assertRaises(ValueError):
                    secure_images.download_remote_image(url, self.directory)
            sock.assert_not_called()
