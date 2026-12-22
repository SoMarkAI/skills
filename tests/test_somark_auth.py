import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "skills" / "image-parser"))
sys.path.insert(0, str(ROOT / "skills" / "somark-document-parser"))

import image_parser
import somark_auth
import sync_auth

try:
    import aiohttp
except ImportError:
    aiohttp = None

KEY = "sk-test-0123456789"


class FakeKeyring:
    def __init__(self):
        self.entries = {}

    def get_password(self, service, user):
        return self.entries.get((service, user))

    def set_password(self, service, user, value):
        self.entries[service, user] = value

    def delete_password(self, service, user):
        del self.entries[service, user]


class Server:
    """A SoMark backend on loopback. `on(path, *answers)` queues answers; the last one repeats.

    An answer is a (status, data) pair, or a function from the request to such a pair."""

    def __init__(self):
        self.requests = []
        self.answers = {}
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                request = {"path": self.path, "headers": self.headers, "body": body}
                server.requests.append(request)
                queue = server.answers[self.path]
                answer = queue.pop(0) if len(queue) > 1 else queue[0]
                status, data = answer(request) if callable(answer) else answer
                if status == 302:
                    self.send_response(302)
                    self.send_header("Location", data)
                    self.end_headers()
                    return
                raw = json.dumps({"code": 0 if status == 200 else status, "message": "", "data": data}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def on(self, path, *answers):
        self.answers[path] = list(answers)

    def sent(self, path):
        return [request for request in self.requests if request["path"] == path]

    def close(self):
        self.http.shutdown()
        self.http.server_close()


AUTH = "/api/v2/integration_auth/"
API = "/api/v1"


class AuthTest(unittest.TestCase):
    def check_user_agent(self):
        """Cloudflare in front of somark.ai refuses urllib's default name, so no request may use it."""
        for request in self.server.requests:
            self.assertNotIn("Python-urllib", request["headers"].get("User-Agent") or "", request["path"])

    def setUp(self):
        self.server = Server()
        self.addCleanup(self.server.close)
        self.addCleanup(self.check_user_agent)
        self.keyring = FakeKeyring()
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        environ = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("SOMARK_") and not name.lower().endswith("_proxy")
        }
        environ.update(SOMARK_AUTH_ORIGIN=self.server.url, SOMARK_LANG="zh", NO_PROXY="*")
        for patcher in (
            patch.dict(os.environ, environ, clear=True),
            patch.object(somark_auth, "_home", lambda: self.home),
            patch.object(somark_auth, "_open_keyring", lambda: self.keyring),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def serve_login(self, **changes):
        created = {
            "request_id": "r1", "verification_uri": f"{self.server.url}/authorize", "verification_code": "ABCD-EFGH",
            "device_code": "device-secret", "expires_in": 60, "interval": 1, **changes.pop("created", {}),
        }
        granted = {
            "status": "approved", "access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 900,
            "session_expires_at": "2099-01-01T00:00:00", "session_id": 7, "account_label": "测试",
            "project": {"id": "prj_1", "name": "项目"}, "base_url": f"{self.server.url}{API}", **changes,
        }
        self.server.on(f"{AUTH}requests", (200, created))
        self.server.on(f"{AUTH}token", (200, granted))

    def login(self, **changes):
        self.serve_login(**changes)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            somark_auth.login("cn", open_browser=False)
        return output.getvalue()

    def session(self):
        return somark_auth._load("cn")

    def expire_token(self):
        somark_auth._save({**self.session(), "access_expires_at": time.time() - 1})

    def connect(self, *args, **kwargs):
        with contextlib.redirect_stderr(io.StringIO()):
            return somark_auth.connect(*args, **kwargs)

    @staticmethod
    def body(credential):
        return urllib.parse.urlencode({**credential, "task_id": "t1"}).encode(), "application/x-www-form-urlencoded"


class LoginTest(AuthTest):
    @patch.object(somark_auth, "_revoke", return_value=True)
    @patch.object(somark_auth, "_wait_for_approval")
    @patch.object(somark_auth, "_request_approval")
    def test_login_regions_and_language_defaults(self, request, approve, revoke):
        del os.environ["SOMARK_AUTH_ORIGIN"]
        cases = (
            ("zh", "global", "somark.ai"), ("en", "cn", "somark.cn"),
            ("en", None, "somark.ai"), ("zh", None, "somark.cn"),
        )
        for lang, region, domain in cases:
            os.environ["SOMARK_LANG"] = lang
            args = ["login", "--no-open"] + (["--region", region] if region else [])
            request.return_value = {"verification_uri": f"https://{domain}/authorize", "verification_code": "test"}
            approve.return_value = {
                "status": "approved", "session_id": 7, "base_url": f"https://{domain}/api/v1",
                "access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 900,
            }
            with self.subTest(lang=lang, region=region), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(somark_auth.main(args), 0)
                self.assertEqual(request.call_args.args[0], f"https://{domain}")
                expected = "global" if domain == "somark.ai" else "cn"
                self.assertEqual(somark_auth._saved_session()["site"], expected)
                self.assertEqual(somark_auth._active_oxr_url(), f"https://free-oxr.{domain}/api/v1")
                if region is None:
                    self.assertIn("--region global" if lang == "zh" else "--region cn", output.getvalue())

    def test_existing_international_login_renews_and_revokes_on_global_site(self):
        self.login()
        previous = {**self.session(), "site": "ai", "base_url": "https://somark.ai/api/v1"}
        self.keyring.entries.clear()
        self.keyring.set_password(somark_auth.SERVICE, "ai:somark-skills", json.dumps(previous))
        somark_auth._write_state(sessions={somark_auth.CLIENT_ID: "ai"})
        del os.environ["SOMARK_AUTH_ORIGIN"]
        self.assertEqual(somark_auth._active_oxr_url(), "https://free-oxr.somark.ai/api/v1")
        session = somark_auth._saved_session()
        self.assertEqual(session["site"], "global")
        renewed = {"data": {"access_token": "access-2", "refresh_token": "refresh-2"}}
        with patch.object(somark_auth, "_post_json", return_value=(200, renewed, 0)) as post:
            somark_auth._refresh(session)
            self.assertEqual(post.call_args.args[0], "https://somark.ai/api/v2/integration_auth/refresh")
            self.assertEqual(somark_auth._saved_session()["access_token"], "access-2")
            with contextlib.redirect_stdout(io.StringIO()):
                somark_auth.logout()
            self.assertEqual(post.call_args.args[0], "https://somark.ai/api/v2/integration_auth/revoke")
        self.assertEqual(self.keyring.entries, {})
        self.assertIsNone(somark_auth._saved_site())

    def test_saved_credentials_must_match_the_site_and_client(self):
        self.login()
        session = self.session()
        for changed in ({"site": "ai"}, {"client_id": "another-client"}):
            with self.subTest(changed=changed):
                self.keyring.set_password(somark_auth.SERVICE, "cn:somark-skills", json.dumps({**session, **changed}))
                self.assertIsNone(somark_auth._saved_session())

    def test_saves_the_session_in_the_credential_store_only(self):
        output = self.login()
        self.assertIn("ABCD-EFGH", output)
        self.assertEqual(list(self.keyring.entries), [("somark-skills", "cn:somark-skills")])
        self.assertEqual(self.session()["access_token"], "access-1")
        on_disk = "".join(path.read_text(encoding="utf-8", errors="replace") for path in self.home.rglob("*") if path.is_file())
        for secret in ("access-1", "refresh-1", "device-secret"):
            self.assertNotIn(secret, on_disk + output)

    def test_sends_only_the_fields_the_backend_accepts(self):
        self.login()
        created = json.loads(self.server.sent(f"{AUTH}requests")[0]["body"])
        self.assertLessEqual(set(created), {"client_id", "authorization_mode", "device_label", "device_id"})
        self.assertEqual((created["client_id"], created["authorization_mode"]), ("somark-skills", "project"))
        self.assertEqual(set(json.loads(self.server.sent(f"{AUTH}token")[0]["body"])), {"client_id", "device_code"})

    def test_sends_the_same_device_id_on_every_login(self):
        self.login()
        self.login()
        sent = [json.loads(request["body"])["device_id"] for request in self.server.sent(f"{AUTH}requests")]
        self.assertRegex(sent[0], r"^[A-Za-z0-9_-]{16,64}$")
        self.assertEqual(sent[0], sent[1])

    def test_asks_again_without_the_device_id_when_the_backend_does_not_know_it(self):
        self.serve_login()
        created = self.server.answers[f"{AUTH}requests"][0]
        self.server.on(
            f"{AUTH}requests",
            lambda request: (400, {}) if "device_id" in json.loads(request["body"]) else created,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            somark_auth.login("cn", open_browser=False)
        sent = [json.loads(request["body"]) for request in self.server.sent(f"{AUTH}requests")]
        self.assertEqual(["device_id" in body for body in sent], [True, False])
        self.assertEqual(self.session()["access_token"], "access-1")

    def test_does_not_ask_again_for_other_refusals(self):
        self.serve_login()
        self.server.on(f"{AUTH}requests", (403, {}))
        with self.assertRaises(somark_auth.AuthError), contextlib.redirect_stdout(io.StringIO()):
            somark_auth.login("cn", open_browser=False)
        self.assertEqual(len(self.server.sent(f"{AUTH}requests")), 1)

    def test_waits_until_the_user_approves(self):
        self.serve_login()
        self.server.answers[f"{AUTH}token"].insert(0, (200, {"status": "pending"}))
        with patch.object(somark_auth.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            somark_auth.login("cn", open_browser=False)
        self.assertEqual(len(self.server.sent(f"{AUTH}token")), 2)

    def test_a_refusal_by_the_user_saves_nothing(self):
        self.serve_login()
        self.server.on(f"{AUTH}token", (403, {"reason": "access_denied"}))
        with self.assertRaisesRegex(somark_auth.AuthError, "取消"), contextlib.redirect_stdout(io.StringIO()):
            somark_auth.login("cn", open_browser=False)
        self.assertEqual(self.keyring.entries, {})

    def test_refuses_an_approval_page_on_another_host(self):
        with self.assertRaises(somark_auth.AuthError):
            self.login(created={"verification_uri": "https://somark.example/authorize"})
        self.assertEqual(self.server.sent(f"{AUTH}token"), [])

    def test_refuses_an_unofficial_api_address(self):
        for url in ("https://somark.example/api/v1", "https://somark.cn.evil.example/api/v1",
                    "https://user@somark.cn/api/v1", "http://somark.cn/api/v1"):
            with self.subTest(url), self.assertRaises(somark_auth.AuthError):
                self.login(base_url=url)
        self.assertEqual(self.keyring.entries, {})

    def test_an_official_site_must_not_point_to_loopback(self):
        data = {"status": "approved", "access_token": "a", "refresh_token": "r", "session_id": 1,
                "base_url": "http://127.0.0.1:1/api/v1"}
        with self.assertRaises(somark_auth.AuthError):
            somark_auth._session_from("https://somark.cn", "cn", data)

    def test_refuses_an_api_key_from_the_old_flow(self):
        with self.assertRaisesRegex(somark_auth.AuthError, "尚未开通项目授权"):
            self.login(access_token=None, api_key=KEY)
        self.assertEqual(self.keyring.entries, {})

    def test_the_site_override_must_be_https_or_loopback(self):
        os.environ["SOMARK_AUTH_ORIGIN"] = "http://somark.example"
        with self.assertRaisesRegex(somark_auth.AuthError, "https"):
            somark_auth.login("cn", open_browser=False)

    def test_fails_before_the_browser_without_a_credential_store(self):
        def unavailable():
            raise somark_auth.AuthError("no store")

        with patch.object(somark_auth, "_open_keyring", unavailable), self.assertRaises(somark_auth.AuthError):
            self.login()
        self.assertEqual(self.server.requests, [])

    def test_a_new_login_revokes_the_previous_one(self):
        self.login()
        self.server.on(f"{AUTH}revoke", (200, {}))
        self.login(access_token="access-2", refresh_token="refresh-2", session_id=8)
        self.assertEqual(json.loads(self.server.sent(f"{AUTH}revoke")[0]["body"])["refresh_token"], "refresh-1")
        self.assertEqual(self.session()["refresh_token"], "refresh-2")

    def test_a_login_that_overwrites_this_machines_authorization_revokes_nothing(self):
        self.login()
        self.server.on(f"{AUTH}revoke", (200, {}))
        self.login(access_token="access-2", refresh_token="refresh-2", project={"id": "prj_2", "name": "新项目"})
        self.assertEqual(self.server.sent(f"{AUTH}revoke"), [])
        self.assertEqual(len(self.keyring.entries), 1)
        self.assertEqual((self.session()["refresh_token"], self.session()["project_id"]), ("refresh-2", "prj_2"))

    def test_logout_revokes_and_deletes(self):
        self.login()
        self.server.on(f"{AUTH}revoke", (200, {}))
        with contextlib.redirect_stdout(io.StringIO()):
            somark_auth.logout()
        self.assertEqual(len(self.server.sent(f"{AUTH}revoke")), 1)
        self.assertEqual(self.keyring.entries, {})
        with self.assertRaises(somark_auth.LoginRequired):
            self.connect()


class CommandMessageTest(AuthTest):
    def test_status_guidance_preserves_ready_marker_and_json(self):
        for lang, hint in (("zh", "登录"), ("en", "Log in")):
            os.environ["SOMARK_LANG"] = lang
            with self.subTest(lang=lang), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(somark_auth.main(["status"]), 1)
                self.assertTrue(output.getvalue().startswith("Not ready\n"))
                self.assertIn(hint, output.getvalue())
                self.assertIn("SOMARK_API_KEY", output.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(somark_auth.main(["status", "--output", "json"]), 1)
                self.assertEqual(json.loads(output.getvalue())["credential"], "none")

    def test_login_shows_verification_steps_and_keeps_fields(self):
        for lang, hint in (("zh", "核对验证码"), ("en", "code in your browser")):
            os.environ["SOMARK_LANG"] = lang
            with self.subTest(lang=lang):
                output = self.login()
                self.assertIn("verification_code=ABCD-EFGH", output)
                self.assertIn(f"verification_uri={self.server.url}/authorize", output)
                self.assertIn(hint, output)

    def test_http_errors_include_status_and_action_without_response_body(self):
        for status, hint in ((302, "重定向"), (400, "参数"), (403, "权限"), (429, "频繁"), (503, "稍后重试")):
            with self.subTest(status=status):
                message = str(somark_auth._failure(status, '{"message":"private detail"}'))
                self.assertIn(str(status), message)
                self.assertIn(hint, message)
                self.assertNotIn("private detail", message)

    def test_image_cli_reports_missing_input_without_traceback(self):
        cli = ROOT / "skills/image-parser/image_parser.py"
        result = subprocess.run(
            [sys.executable, str(cli), "-f", str(self.home / "missing.png"), "-o", str(self.home / "out")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing.png", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class CredentialTest(AuthTest):
    def test_without_a_credential_a_script_exits_with_its_own_code(self):
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()) as output:
            somark_auth.connect_or_exit()
        self.assertEqual(raised.exception.code, somark_auth.EXIT_LOGIN_REQUIRED)
        self.assertIn("somark_auth.py\" login", output.getvalue())

    def test_an_authorization_that_ended_also_exits_with_that_code(self):
        self.login()
        self.expire_token()
        self.server.on(f"{AUTH}refresh", (401, {"reason": "session_revoked"}))
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
            somark_auth.connect_or_exit()
        self.assertEqual(raised.exception.code, somark_auth.EXIT_LOGIN_REQUIRED)

    def test_the_credential_configured_later_is_used(self):
        os.environ["SOMARK_API_KEY"] = KEY
        self.login()
        self.assertEqual(self.connect().token(), "access-1")
        os.environ["SOMARK_API_KEY"] = f"{KEY}-new"
        self.assertIsNone(self.connect().token())

    def test_an_explicit_key_is_used(self):
        self.login()
        self.assertIsNone(self.connect(api_key=KEY).token())

    def test_the_session_is_not_used_for_another_address(self):
        self.login()
        with self.assertRaises(somark_auth.LoginRequired):
            self.connect("https://somark.ai/api/v1")
        os.environ["SOMARK_API_KEY"] = KEY
        self.assertIsNone(self.connect("https://somark.ai/api/v1").token())

    def test_the_session_determines_the_address(self):
        self.login()
        self.assertEqual(self.connect().base_url, f"{self.server.url}{API}")

    def test_a_key_alone_needs_no_credential_store(self):
        os.environ["SOMARK_API_KEY"] = KEY
        with patch.object(somark_auth, "_open_keyring", side_effect=AssertionError):
            connection = self.connect()
        self.assertEqual(connection.base_url, "https://somark.cn/api/v1")


class RequestTest(AuthTest):
    PATH = f"{API}/parse/async_check"

    def request(self, connection):
        return json.loads(connection.request("/parse/async_check", self.body, 5))["data"]

    def test_a_session_sends_only_the_token(self):
        self.login()
        self.server.on(self.PATH, (200, {"ok": 1}))
        self.assertEqual(self.request(self.connect()), {"ok": 1})
        sent = self.server.sent(self.PATH)[0]
        self.assertEqual(sent["headers"]["Authorization"], "Bearer access-1")
        self.assertNotIn(b"api_key", sent["body"])

    def test_a_key_sends_only_the_key(self):
        self.server.on(self.PATH, (200, {}))
        self.request(self.connect(f"{self.server.url}{API}", KEY))
        sent = self.server.sent(self.PATH)[0]
        self.assertNotIn("Authorization", sent["headers"])
        self.assertIn(KEY.encode(), sent["body"])

    def test_renews_a_token_before_it_expires(self):
        self.login()
        self.expire_token()
        self.server.on(f"{AUTH}refresh", (200, {"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 900}))
        self.server.on(self.PATH, (200, {}))
        self.request(self.connect())
        self.assertEqual(self.server.sent(self.PATH)[0]["headers"]["Authorization"], "Bearer access-2")
        self.assertEqual(self.session()["refresh_token"], "refresh-2")

    def test_renews_a_rejected_token_once(self):
        self.login()
        self.server.on(f"{AUTH}refresh", (200, {"access_token": "access-2", "refresh_token": "refresh-2"}))
        self.server.on(self.PATH, (401, {"reason": "invalid_token"}), (200, {"ok": 1}))
        self.assertEqual(self.request(self.connect()), {"ok": 1})

        self.server.on(self.PATH, (401, {"reason": "invalid_token"}))
        with self.assertRaises(somark_auth.LoginRequired):
            self.request(self.connect())
        self.assertEqual(len(self.server.sent(f"{AUTH}refresh")), 2)

    def test_does_not_renew_for_another_rejection(self):
        self.login()
        self.server.on(self.PATH, (401, {"reason": "something_else"}))
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.request(self.connect())
        self.assertIn(b"something_else", raised.exception.read())
        self.assertEqual(self.server.sent(f"{AUTH}refresh"), [])

    def test_a_session_the_server_ended_is_deleted(self):
        self.login()
        self.expire_token()
        self.server.on(f"{AUTH}refresh", (401, {"reason": "refresh_token_reused"}))
        with self.assertRaises(somark_auth.LoginRequired):
            self.request(self.connect())
        self.assertEqual(self.keyring.entries, {})

    def test_an_outage_keeps_the_session(self):
        self.login()
        self.expire_token()
        self.server.on(f"{AUTH}refresh", (503, None))
        with self.assertRaises(somark_auth.TemporaryError):
            self.request(self.connect())
        self.assertIsNotNone(self.session())

    def test_concurrent_requests_renew_once(self):
        self.login()
        self.expire_token()
        number = iter(range(2, 100))

        def renewed(request):
            time.sleep(0.05)
            n = next(number)
            return 200, {"access_token": f"access-{n}", "refresh_token": f"refresh-{n}", "expires_in": 900}

        self.server.on(f"{AUTH}refresh", renewed)
        self.server.on(self.PATH, (200, {}))
        connection = self.connect()
        threads = [threading.Thread(target=self.request, args=(connection,)) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.server.sent(f"{AUTH}refresh")), 1)
        self.assertEqual(len(self.server.sent(self.PATH)), 4)

    def test_key_does_not_follow_redirect_in_either_client(self):
        connection = self.connect(f"{self.server.url}{API}", KEY)
        self.server.on(self.PATH, (302, f"{self.server.url}/other"))
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.request(connection)
        self.assertEqual(raised.exception.code, 302)
        if aiohttp:
            async def post():
                async with aiohttp.ClientSession() as http:
                    await connection.post(http, "/parse/async_check", aiohttp.FormData)
            with self.assertRaisesRegex(RuntimeError, "302"):
                asyncio.run(post())

    def test_urllib_bounds_success_and_error_bodies(self):
        self.server.on(self.PATH, (200, "ok"), (500, "oops"))
        connection = self.connect(f"{self.server.url}{API}", KEY)
        for name in ("MAX_RESPONSE_BYTES", "MAX_AUTH_BYTES"):
            with patch.object(somark_auth, name, 8), self.assertRaises(somark_auth.AuthError):
                self.request(connection)

    @unittest.skipUnless(aiohttp, "aiohttp is not installed")
    def test_aiohttp_limits_decoded_data_even_without_length(self):
        class Chunks:
            content_length = None

            @property
            def content(self):
                return self

            async def iter_chunked(self, size):
                yield b"1234"
                yield b"5678"
                raise AssertionError("read past limit")

        with patch.object(somark_auth, "MAX_RESPONSE_BYTES", 7), self.assertRaises(somark_auth.AuthError):
            asyncio.run(somark_auth._response_text(Chunks()))

    def test_a_token_does_not_follow_a_redirect(self):
        other = Server()
        self.addCleanup(other.close)
        self.login()
        self.server.on(self.PATH, (302, f"{other.url}/steal"))
        with self.assertRaises(urllib.error.HTTPError):
            self.request(self.connect())
        self.assertEqual(other.requests, [])

    @unittest.skipUnless(aiohttp, "aiohttp is not installed")
    def test_aiohttp_renews_and_resends_the_same_submission(self):
        self.login()
        self.server.on(f"{AUTH}refresh", (200, {"access_token": "access-2", "refresh_token": "refresh-2"}))
        self.server.on(f"{API}/parse/async", (401, {"reason": "invalid_token"}), (200, {"task_id": "t1"}))

        async def run():
            async with aiohttp.ClientSession() as http:
                return await connection.post(http, "/parse/async", lambda: aiohttp.FormData({"output_formats": "json"}))

        connection = self.connect()
        self.assertEqual(asyncio.run(run())["data"], {"task_id": "t1"})
        sent = self.server.sent(f"{API}/parse/async")
        self.assertEqual([each["headers"]["Authorization"] for each in sent], ["Bearer access-1", "Bearer access-2"])
        self.assertEqual(len({each["headers"]["Idempotency-Key"] for each in sent}), 1)
        self.assertTrue(all(each["body"] == b"output_formats=json" for each in sent))

    @unittest.skipUnless(aiohttp, "aiohttp is not installed")
    def test_aiohttp_tells_temporary_failures_from_final_ones(self):
        async def run():
            async with aiohttp.ClientSession() as http:
                await connection.post(http, "/parse/async_check", lambda: aiohttp.FormData({"task_id": "t1"}))

        connection = self.connect(f"{self.server.url}{API}", KEY)
        for status, reason, expected in (
            (429, "", somark_auth.TemporaryError), (503, "", somark_auth.TemporaryError),
            (401, "key_without_project", somark_auth.AuthError), (400, "", RuntimeError),
        ):
            self.server.on(self.PATH, (status, {"reason": reason}))
            with self.subTest(status), self.assertRaises(RuntimeError) as raised:
                asyncio.run(run())
            self.assertIs(type(raised.exception), expected)


class UsageTest(AuthTest):
    def test_sends_the_filters_with_one_credential(self):
        self.login()
        self.server.on(f"{API}/usage", (200, {"remaining_paid_pages": 5, "dashboard_url": "https://somark.cn/workbench", "usage": {
            "range": {}, "consumed_total_pages": 3,
            "projects": [{"project_id": None, "project_name": None, "consumed_pages": 3}],
        }}))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(somark_auth.main(["usage", "--project-id", "prj_1"]), 0)
        sent = self.server.sent(f"{API}/usage")[0]
        self.assertEqual(sent["headers"]["Authorization"], "Bearer access-1")
        self.assertEqual(sent["body"], b"project_id=prj_1")
        self.assertIn("已删除或未归属", output.getvalue())
        self.assertIn("已用页数：3\n", output.getvalue())
        self.assertIn("工作台：https://somark.cn/workbench\n", output.getvalue())
        os.environ["SOMARK_LANG"] = "en"
        with contextlib.redirect_stdout(io.StringIO()) as english:
            self.assertEqual(somark_auth.main(["usage"]), 0)
        self.assertIn("Used Pages: 3\n", english.getvalue())
        self.assertIn("Dashboard: https://somark.cn/workbench\n", english.getvalue())

    def test_refuses_bad_dates_before_sending(self):
        for arguments in (["--start-date", "2026-02-30"], ["--start-date", "2026-12-10", "--end-date", "2026-11-11"]):
            with self.subTest(arguments), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(somark_auth.main(["usage", *arguments]), 1)
        self.assertEqual(self.server.requests, [])


class ImageParserTest(AuthTest):
    def parse(self, retries=0):
        image = self.home / "图片.png"
        image.write_bytes(b"png")
        return image_parser.call_somark_sync(
            image, 5, self.connect(f"{self.server.url}{API}", KEY), ["json"], {}, {}, retries
        )

    def test_waits_for_a_task_that_an_earlier_attempt_created(self):
        self.server.on(f"{API}/parse/sync", (200, {"task_id": "t1", "status": "PROCESSING"}))
        self.server.on(
            f"{API}/parse/async_check",
            (503, None), (200, {"task_id": "t1", "status": "QUEUING"}), (200, {"task_id": "t1", "status": "SUCCESS", "result": {"outputs": {}}}),
        )
        with patch.object(image_parser.time, "sleep"):
            self.assertEqual(self.parse()["data"]["status"], "SUCCESS")
        self.assertIn(b"task_id=t1", self.server.sent(f"{API}/parse/async_check")[0]["body"])

    def test_reports_a_failed_task(self):
        self.server.on(f"{API}/parse/sync", (200, {"task_id": "t1", "status": "FAILED"}))
        with self.assertRaisesRegex(RuntimeError, "解析失败"):
            self.parse()

    def test_retries_do_not_create_another_task(self):
        keys = []

        def unreachable(request, timeout):
            keys.append(request.headers["Idempotency-key"])
            raise urllib.error.URLError("down")

        with patch.object(somark_auth._strict, "open", unreachable), self.assertRaises(RuntimeError):
            self.parse(retries=2)
        self.assertEqual(len(keys), 3)
        self.assertEqual(len(set(keys)), 1)


def plain_pdf(pages):
    kids = " ".join(f"{3 + index} 0 R" for index in range(pages))
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {pages} >>\nendobj\n".encode(),
        *(f"{3 + index} 0 obj\n<< /Type /Page /Parent 2 0 R >>\nendobj\n".encode() for index in range(pages)),
    ]
    return b"%PDF-1.4\n" + b"".join(objects) + b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"


def compressed_pdf(pages):
    """The page tree inside an object stream, as most current PDF writers store it."""
    kids = " ".join(f"{3 + index} 0 R" for index in range(pages))
    inner = [f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode()] + [b"<< /Type /Page /Parent 2 0 R >>"] * pages
    offsets, body = [], b""
    for each in inner:
        offsets.append(len(body))
        body += each + b" "
    header = " ".join(f"{2 + index} {offset}" for index, offset in enumerate(offsets)).encode() + b" "
    data = zlib.compress(header + body)
    stream = (
        f"9 0 obj\n<< /Type /ObjStm /N {len(inner)} /First {len(header)} /Length {len(data)} /Filter /FlateDecode >>\nstream\n".encode()
        + data
        + b"\nendstream\nendobj\n"
    )
    return b"%PDF-1.5\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n" + stream + b"%%EOF\n"


class TierTest(AuthTest):
    PRIVATE_KEY = "pk-private-0123456789"

    def use(self, *arguments):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
            code = somark_auth.main(["use", *arguments])
        return code, output.getvalue() + errors.getvalue()

    def status(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            somark_auth.status()
        return output.getvalue()

    def file(self, name, data):
        path = self.home / name
        path.write_bytes(data)
        return path

    def check_sent(self, connection):
        self.server.on(f"{API}/parse/async_check", (200, {}))
        connection.request("/parse/async_check", self.body, 5)
        return self.server.sent(f"{API}/parse/async_check")[-1]

    def other_server(self):
        """A private deployment: another host than the login's."""
        server = Server()
        self.addCleanup(server.close)
        return server

    def test_oxr_sends_no_credential_even_with_a_login_and_a_key(self):
        os.environ["SOMARK_API_KEY"] = KEY
        self.login()
        with patch.object(somark_auth, "OXR_BASE_URL", f"{self.server.url}{API}"):
            self.assertEqual(self.use("oxr")[0], 0)
            connection = self.connect()
            sent = self.check_sent(connection)
        self.assertEqual(connection.tier, "oxr")
        self.assertNotIn("Authorization", sent["headers"])
        self.assertEqual(sent["body"], b"task_id=t1")

    @unittest.skipUnless(aiohttp, "aiohttp is not installed")
    def test_aiohttp_sends_no_key_field_on_the_free_tier(self):
        self.server.on(f"{API}/parse/async", (200, {"task_id": "t1"}))

        async def run():
            async with aiohttp.ClientSession() as http:
                return await connection.post(http, "/parse/async", lambda: aiohttp.FormData({"output_formats": "json"}))

        with patch.object(somark_auth, "OXR_BASE_URL", f"{self.server.url}{API}"):
            self.use("oxr")
            connection = self.connect()
            asyncio.run(run())
        self.assertEqual(self.server.sent(f"{API}/parse/async")[0]["body"], b"output_formats=json")

    def test_oxr_refuses_files_over_its_limits_before_uploading(self):
        self.use("oxr")
        connection = self.connect()
        connection.check_upload(self.file("ok.pdf", plain_pdf(20)))
        connection.check_upload(self.file("ok.png", b"png"))
        refused = {
            "word": self.file("a.docx", b"doc"),
            "too many pages": self.file("long.pdf", compressed_pdf(21)),
            "unreadable": self.file("broken.pdf", b"%PDF-1.7\nnothing here"),
            "too large": self.file("big.png", b"0" * (somark_auth.OXR_MAX_BYTES + 1)),
        }
        for name, path in refused.items():
            with self.subTest(name), self.assertRaises(somark_auth.UploadRefused) as raised:
                connection.check_upload(path)
            self.assertIn("login", str(raised.exception))
        self.assertEqual(self.server.requests, [])

    def test_other_tiers_do_not_limit_uploads(self):
        os.environ["SOMARK_API_KEY"] = KEY
        self.connect().check_upload(self.file("long.pdf", plain_pdf(50)))

    def test_counts_pdf_pages_in_plain_and_compressed_page_trees(self):
        for pages in (1, 20, 21, 300):
            self.assertEqual(somark_auth._pdf_page_count(plain_pdf(pages)), pages)
            self.assertEqual(somark_auth._pdf_page_count(compressed_pdf(pages)), pages)
        self.assertIsNone(somark_auth._pdf_page_count(b"%PDF-1.7\n"))

    def test_both_free_tier_sites_are_the_free_tier(self):
        os.environ["SOMARK_API_KEY"] = KEY
        for address in somark_auth.OXR_BASE_URLS.values():
            with self.subTest(address):
                connection = self.connect(address + "/")
                self.assertEqual((connection.tier, connection.base_url, connection._api_key), ("oxr", address, None))
                self.assertIsNotNone(somark_auth._private_url_problem(address))

    def test_the_free_tier_follows_the_language_without_a_login(self):
        self.use("oxr")
        self.assertEqual(self.connect().base_url, somark_auth.OXR_BASE_URLS["cn"])
        with contextlib.redirect_stdout(io.StringIO()):
            somark_auth.logout()
        os.environ["SOMARK_LANG"] = "en"
        self.use("oxr")
        self.assertEqual(self.connect().base_url, somark_auth.OXR_BASE_URLS["global"])

    def test_a_switch_to_private_drops_the_login_and_the_key_set_before(self):
        os.environ["SOMARK_API_KEY"] = KEY
        self.login()
        private = self.other_server()
        code, output = self.use("private", "--url", f"{private.url}{API}/")
        self.assertEqual(code, 0)
        self.assertIn("SOMARK_API_KEY", output)
        connection = self.connect()
        self.assertEqual((connection.tier, connection.base_url, connection._api_key), ("private", f"{private.url}{API}", None))
        self.assertIsNone(self.session())
        self.assertEqual(len(self.server.sent(f"{AUTH}revoke")), 1)
        # A key set after the switch goes there, in the form only, and is not written to a file.
        os.environ["SOMARK_PRIVATE_API_KEY"] = self.PRIVATE_KEY
        private.on(f"{API}/parse/async_check", (200, {}))
        self.connect().request("/parse/async_check", self.body, 5)
        sent = private.sent(f"{API}/parse/async_check")[-1]
        self.assertNotIn("Authorization", sent["headers"])
        self.assertIn(self.PRIVATE_KEY.encode(), sent["body"])
        self.assertNotIn(self.PRIVATE_KEY, (self.home / "somark-skills.json").read_text(encoding="utf-8"))

    def test_private_without_a_key_sends_none(self):
        code, output = self.use("private")
        self.assertEqual(code, 1)
        self.assertIn("--url", output)
        private = self.other_server()
        self.assertEqual(self.use("private", "--url", f"{private.url}{API}")[0], 0)
        private.on(f"{API}/parse/async_check", (200, {}))
        self.connect().request("/parse/async_check", self.body, 5)
        self.assertEqual(private.sent(f"{API}/parse/async_check")[-1]["body"], b"task_id=t1")

    def test_private_mode_explains_official_services_without_echoing_the_url(self):
        for lang, message in (("zh", "私有化部署"), ("en", "private deployment")):
            os.environ["SOMARK_LANG"] = lang
            for host in ("somark.cn", "somark.ai", "free-oxr.somark.cn", "free-oxr.somark.ai"):
                with self.subTest(lang=lang, host=host):
                    address = f"https://{host}/api/v1"
                    code, output = self.use("private", "--url", address)
                    self.assertEqual(code, 1)
                    self.assertIn(message, output)
                    self.assertNotIn(address, output)
                    self.assertIn("use api", output)
                    self.assertIn("use oxr", output)
        self.assertEqual(self.server.requests, [])

    def test_a_refused_private_address_drops_nothing(self):
        self.login()
        refused = (
            "https://somark.cn/api/v1",
            "http://somark.cn/api/v1",
            somark_auth.OXR_BASE_URLS["global"],
            f"{self.server.url}{API}",
            "ftp://private.example",
        )
        for address in refused:
            with self.subTest(address):
                self.assertEqual(self.use("private", "--url", address)[0], 1)
        self.assertIsNotNone(self.session())
        self.assertEqual(somark_auth._mode(), "api")

    def test_api_needs_a_login_or_a_key(self):
        self.use("oxr")
        code, output = self.use("api")
        self.assertEqual((code, somark_auth._mode()), (1, "api"))
        self.assertIn("login", output)
        self.assertEqual(self.use("api")[0], 1)
        os.environ["SOMARK_API_KEY"] = KEY
        code, output = self.use("api")
        self.assertEqual(code, 0)
        self.assertIn("当前服务模式为 api", output)

    def test_logging_in_switches_back_to_api(self):
        self.use("oxr")
        self.assertIn("切换至 SoMark 官方 API", self.login())
        self.assertEqual(somark_auth._mode(), "api")
        self.assertEqual(self.connect().token(), "access-1")

    def test_official_key_only_follows_official_addresses(self):
        os.environ["SOMARK_API_KEY"] = KEY
        with self.assertRaises(somark_auth.AuthError):
            self.connect("https://private.example/api/v1")
        official = self.connect("https://somark.ai/api/v1")
        self.assertEqual((official.tier, official.base_url, official._api_key), ("api", "https://somark.ai/api/v1", KEY))
        with self.assertRaises(somark_auth.AuthError):
            self.connect("http://somark.cn/api/v1")

    def test_a_private_key_requires_the_configured_base_url(self):
        base = "https://private.example/api/v1"
        os.environ.update(SOMARK_PRIVATE_API_KEY=self.PRIVATE_KEY, SOMARK_BASE_URL=base)
        here = self.connect()
        self.assertEqual((here.tier, here.base_url, here._api_key, here.token()),
                         ("private", base, self.PRIVATE_KEY, None))
        self.assertEqual(self.connect(base + "/")._api_key, self.PRIVATE_KEY)
        for address in ("https://other.example/api/v1", base + "/other", base + "?key=1"):
            with self.subTest(address), self.assertRaises(somark_auth.AuthError):
                self.connect(address)
        with self.assertRaises(somark_auth.LoginRequired):
            self.connect("https://somark.cn/api/v1")
        self.login()
        os.environ.update(SOMARK_PRIVATE_API_KEY="new-private", SOMARK_BASE_URL="https://private2.example/api/v1")
        self.assertIsNone(self.connect().token())

    def test_no_legacy_key_or_implicit_upload_to_private_service(self):
        private = self.other_server()
        base = f"{private.url}{API}"
        with self.assertRaises(somark_auth.AuthError):
            self.connect(base)
        os.environ.update(SOMARK_API_KEY=KEY, SOMARK_BASE_URL=base)
        with self.assertRaisesRegex(somark_auth.AuthError, "SOMARK_PRIVATE_API_KEY"):
            self.connect()
        self.assertEqual(private.requests, [])
        os.environ["SOMARK_PRIVATE_API_KEY"] = self.PRIVATE_KEY
        self.assertEqual(self.connect()._api_key, self.PRIVATE_KEY)

    def test_catalog_reports_private_key_migration_without_traceback(self):
        source = self.home / "sample.pdf"
        source.write_bytes(plain_pdf(1))
        cli = ROOT / "skills/get-catalog-tree/scripts/get_catalog_tree.py"
        result = subprocess.run(
            [sys.executable, str(cli), "-f", str(source), "-o", str(self.home / "out")],
            env={"PATH": os.environ["PATH"], "HOME": str(self.home), "SOMARK_API_KEY": KEY,
                 "SOMARK_BASE_URL": "https://private.example/api/v1"},
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("SOMARK_PRIVATE_API_KEY", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(KEY, result.stderr)

    def test_refuse_invalid_even_when_preconfigured(self):
        for address in ("http://intranet.example/api/v1", "https://user:pw@private.example",
                        "https://private.example?q=1", "https://private.example#fragment",
                        "https://private.example:0", "https://private.example\\other",
                        "https://private.example/\nother", "https://free-oxr.somark.ai/other"):
            with self.subTest(address), self.assertRaises(somark_auth.AuthError):
                os.environ["SOMARK_BASE_URL"] = address
                self.connect()

    def test_key_does_not_follow_auth_origin_override(self):
        os.environ.update(SOMARK_API_KEY=KEY, SOMARK_AUTH_ORIGIN="https://integration.example")
        with self.assertRaises(somark_auth.LoginRequired):
            self.connect("https://integration.example/api/v1")

    def test_an_official_environment_address_shares_the_key_with_other_official_ones(self):
        os.environ.update(SOMARK_API_KEY=KEY, SOMARK_BASE_URL="https://somark.ai/api/v1")
        self.assertEqual(self.connect().base_url, "https://somark.ai/api/v1")
        self.assertEqual(self.connect("https://somark.cn/api/v1")._api_key, KEY)

    def test_a_switch_freezes_the_environment_until_it_changes(self):
        os.environ.update(SOMARK_API_KEY=KEY, SOMARK_BASE_URL="https://private.example/api/v1")
        self.assertEqual(somark_auth._mode(), "private")
        code, output = self.use("oxr")
        self.assertEqual(code, 0)
        self.assertIn("SOMARK_API_KEY", output)
        self.assertIn("SOMARK_BASE_URL", output)
        self.assertEqual(self.connect().tier, "oxr")
        os.environ["SOMARK_BASE_URL"] = "https://private2.example/api/v1"
        changed = self.connect()
        self.assertEqual((changed.base_url, changed._api_key), ("https://private2.example/api/v1", None))
        os.environ["SOMARK_PRIVATE_API_KEY"] = self.PRIVATE_KEY
        self.assertEqual(self.connect()._api_key, self.PRIVATE_KEY)

    def test_fields_from_before_the_single_address_are_ignored_and_removed(self):
        somark_auth._write_state(mode="private", privateBaseUrl="https://private.example/api/v1")
        self.assertEqual(somark_auth._mode(), "api")
        self.use("oxr")
        state = json.loads((self.home / "somark-skills.json").read_text(encoding="utf-8"))
        self.assertNotIn("mode", state)
        self.assertNotIn("privateBaseUrl", state)

    def test_status_and_use_show_the_tier(self):
        self.use("oxr")
        shown = self.status()
        self.assertTrue(shown.startswith("Ready\n"))
        self.assertIn("服务模式：oxr", shown)
        listed = self.use()[1]
        self.assertIn("active_mode=oxr", listed)
        self.assertIn(f"base_url={somark_auth.OXR_BASE_URLS['cn']}", listed)

    def test_logout_clears_the_address(self):
        self.use("oxr")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            somark_auth.logout()
        self.assertIn("已清除", output.getvalue())
        self.assertEqual(somark_auth._mode(), "api")

    def test_the_free_tier_has_no_usage(self):
        self.use("oxr")
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(somark_auth.main(["usage"]), 1)
        self.assertIn("oxr", errors.getvalue())
        self.assertEqual(self.server.requests, [])


class RepositoryTest(unittest.TestCase):
    def test_every_skill_has_the_same_copy(self):
        self.assertEqual(sync_auth.outdated(), [], "run: python scripts/sync_auth.py")


if __name__ == "__main__":
    unittest.main()
