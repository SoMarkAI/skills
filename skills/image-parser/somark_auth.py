"""Log in to SoMark in the browser, and call the SoMark API with that login.

    python somark_auth.py login [--region cn|global] [--no-open] [--device-label NAME]
    python somark_auth.py status [--output text|json]
    python somark_auth.py logout
    python somark_auth.py usage [--project-id ID] [--start-date D] [--end-date D] [--output text|json]
    python somark_auth.py use [api|oxr|private] [--url URL]

The active address comes from SOMARK_BASE_URL, then `use`, then the official API.
- api: login or SOMARK_API_KEY for the official HTTPS API.
- oxr: free-oxr.somark.cn or free-oxr.somark.ai, with no credential.
- private: a preconfigured deployment with optional SOMARK_PRIVATE_API_KEY.
  Set its address with `use private --url` or SOMARK_BASE_URL. A per-run
  --base-url cannot introduce or change a private destination.
Switching tiers retires the previous login and freezes existing environment values.

Security rules:
- Tokens live only in the system credential store (package `keyring`), never in a file, a log or an
  argument. Without a credential store the login fails; nothing falls back to plaintext.
- The device code stays in the memory of the login process.
- A request carries one credential: the login's token or the key for the active tier. When both
  are there, the one configured later is used.
- The token goes only to the API address the login returned. Redirects are not followed.

Every skill that calls the API has an identical copy of this file, because skills are installed one by
one. Edit the copy in somark-document-parser, then run `python scripts/sync_auth.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import platform
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import SplitResult, urlencode, urlsplit

SERVICE = "somark-skills"
CLIENT_ID = os.environ.get("SOMARK_CLIENT_ID", "").strip() or "somark-skills"
DISPLAY_NAME = "SoMark Skills"
# Cloudflare in front of somark.ai refuses the default name of urllib (Python-urllib) with 403, error code 1010.
USER_AGENT = "somark-skills"

SITE_ORIGINS = {"cn": "https://somark.cn", "global": "https://somark.ai"}
DEFAULT_BASE_URL = "https://somark.cn/api/v1"
OFFICIAL_HOSTS = {
    "somark.cn", "www.somark.cn", "somark.ai", "www.somark.ai", "somark.tech", "www.somark.tech",
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

AUTH_TIMEOUT = 30.0
MAX_RESPONSE_BYTES = 128 * 1024 * 1024
MAX_AUTH_BYTES = 1024 * 1024
LOCK_TIMEOUT = 60.0
REFRESH_MARGIN = 30
SESSION_LIFETIME = 30 * 24 * 3600
SUBMIT_PATHS = {"/parse/async", "/parse/sync"}

OXR_BASE_URLS = {"cn": "https://free-oxr.somark.cn/api/v1", "global": "https://free-oxr.somark.ai/api/v1"}
# Tests replace this with a local server. While it is one of the two real addresses, the site picks which.
OXR_BASE_URL = OXR_BASE_URLS["cn"]
_ENV_HOLD_NAMES = ("SOMARK_API_KEY", "SOMARK_PRIVATE_API_KEY", "SOMARK_BASE_URL", "SOMARK_API_BASE_URL")
# Fields of the state file from before the single address. They are ignored, and removed by the next switch.
_LEGACY_STATE_KEYS = ("mode", "privateBaseUrl")
OXR_MAX_BYTES = 10 * 1024 * 1024
OXR_MAX_PAGES = 20
OXR_SUFFIXES = (".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp")

# Exit code of a script that needs the user to log in. Not 2: argparse uses that for wrong arguments.
EXIT_LOGIN_REQUIRED = 3


class AuthError(RuntimeError):
    """Something about the login is wrong. The message is safe to show."""


class LoginRequired(AuthError):
    """Nothing to authenticate with: the user has to log in."""


class TemporaryError(RuntimeError):
    """A request failed in a way that may pass: worth trying again."""


class UploadRefused(AuthError):
    """The free tier does not take this file. Nothing was uploaded."""


# ---------------------------------------------------------------- language

def _windows_language() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        language = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
    except Exception:
        return None
    return "zh" if language & 0x3FF == 0x04 else "en"


def _language() -> str:
    """zh or en. SOMARK_LANG forces it; an unknown locale counts as Chinese."""
    def of(tag: str) -> str:
        return "zh" if tag.lower().startswith("zh") else "en"

    forced = os.environ.get("SOMARK_LANG", "").strip()
    if forced:
        return of(forced)
    for name in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
        tag = os.environ.get(name, "").split(":")[0].strip()
        if tag and tag.upper() not in {"C", "POSIX"} and not tag.upper().startswith("C."):
            return of(tag)
    windows = _windows_language()
    if windows:
        return windows
    try:
        import locale

        tag = locale.getlocale()[0]
    except (TypeError, ValueError):
        tag = None
    return of(tag) if tag else "zh"


def _tr(zh: str, en: str) -> str:
    return en if _language() == "en" else zh


def _login_command() -> str:
    return f'"{sys.executable}" "{Path(__file__).resolve()}" login'


def _logout_command() -> str:
    return f'"{sys.executable}" "{Path(__file__).resolve()}" logout'


# How to go on without a login: a clause that follows "或" in Chinese, a sentence in English.
_API_KEY_ZH = "设置环境变量 SOMARK_API_KEY"
_API_KEY_EN = "Alternatively, set the SOMARK_API_KEY environment variable."


def _expired_message() -> str:
    return _tr(
        f"应用授权已失效。请重新登录。\n  {_login_command()}",
        f"Your session is no longer valid. Log in again.\n  {_login_command()}",
    )


# ---------------------------------------------------------------- addresses

def _split(url: str) -> SplitResult | None:
    if re.search(r"[\x00-\x20\x7f\\]", url):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError when it is not a port number
    except ValueError:
        return None
    # A URL with credentials has no place here and makes its host hard to read.
    if not parts.hostname or "@" in parts.netloc or "%" in parts.netloc or parts.port == 0:
        return None
    return parts


def _validate_base_url(url: str) -> None:
    parts = _split(url)
    if (not parts or "?" in url or "#" in url
            or not (parts.scheme == "https" or _is_loopback(url))):
        raise AuthError(_tr(
            "API 地址须使用 HTTPS，不能包含凭据、查询参数或片段。仅本机回环地址可用 HTTP。",
            "Use an HTTPS API URL without credentials, query or fragment. HTTP is for loopback only.",
        ))


def _same_origin(left: str, right: str) -> bool:
    def origin(url: str) -> tuple[str, str | None, int | None] | None:
        parts = _split(url)
        return parts and (parts.scheme, parts.hostname, parts.port or {"https": 443, "http": 80}.get(parts.scheme))

    return origin(left) is not None and origin(left) == origin(right)


def _is_official(url: str) -> bool:
    parts = _split(url)
    return bool(parts) and parts.scheme == "https" and parts.port in (None, 443) and parts.hostname in OFFICIAL_HOSTS


def _is_loopback(url: str) -> bool:
    parts = _split(url)
    return bool(parts) and parts.scheme in {"http", "https"} and parts.hostname in LOOPBACK_HOSTS


def _default_region() -> str:
    return "global" if _language() == "en" else "cn"


def _auth_origin(site: str) -> str:
    """SOMARK_AUTH_ORIGIN overrides the site for integration tests: https, or http on loopback only."""
    override = os.environ.get("SOMARK_AUTH_ORIGIN", "").strip()
    if not override:
        return SITE_ORIGINS[site]
    parts = _split(override)
    if not parts or not (parts.scheme == "https" or _is_loopback(override)):
        raise AuthError(_tr(
            "请将 SOMARK_AUTH_ORIGIN 设为 https:// 地址。仅本机回环地址支持 HTTP。",
            "Set SOMARK_AUTH_ORIGIN to an https:// URL. HTTP is allowed only for loopback addresses.",
        ))
    return f"{parts.scheme}://{parts.netloc}"


def _site_of(origin: str) -> str:
    parts = _split(origin)
    host = parts.hostname or "" if parts else ""
    return "global" if host == "somark.ai" or host.endswith(".somark.ai") else "cn"


# ---------------------------------------------------------------- HTTP

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_strict = urllib.request.build_opener(_NoRedirect)


def _check_size(size: int, limit: int) -> None:
    if size > limit:
        raise AuthError(_tr(f"响应大小超过 {limit:,} 字节，已停止读取。请检查服务地址或减少单次请求的内容。", f"Response exceeds {limit:,} bytes. Check the service URL or reduce the request size."))


def _read_limited(response: Any, limit: int) -> bytes:
    data = response.read(limit + 1)
    _check_size(len(data), limit)
    return data


async def _response_text(response: Any) -> str:
    # Count the decoded stream too: Content-Length may be absent or refer to compressed bytes.
    if response.content_length is not None:
        _check_size(response.content_length, MAX_RESPONSE_BYTES)
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        _check_size(len(data) + len(chunk), MAX_RESPONSE_BYTES)
        data.extend(chunk)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AuthError(_tr("无法以 UTF-8 解码响应。请检查服务地址和响应编码。", "Could not decode the response as UTF-8. Check the service URL and response encoding.")) from None


def _post_json(url: str, body: dict[str, str]) -> tuple[int, Any, int]:
    """(status, payload, Retry-After) from the authorization service. Status 0: no answer."""
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with _strict.open(request, timeout=AUTH_TIMEOUT) as response:
            return response.status, _json(_read_limited(response, MAX_AUTH_BYTES)), 0
    except urllib.error.HTTPError as exc:
        wait = exc.headers.get("Retry-After") or ""
        return exc.code, _json(_read_limited(exc, MAX_AUTH_BYTES)), int(wait) if wait.isdigit() else 0
    except OSError:
        return 0, {}, 0


def _json(raw: bytes | str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def _data(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or payload.get("code") not in (0, None):
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None


def _reason(payload: Any) -> str:
    data = payload.get("data") if isinstance(payload, dict) else None
    reason = data.get("reason") if isinstance(data, dict) else None
    return reason if isinstance(reason, str) else ""


def _message(payload: Any) -> str:
    message = payload.get("message") if isinstance(payload, dict) else None
    return message if isinstance(message, str) else ""


# ---------------------------------------------------------------- what is stored on this machine

def _home() -> Path:
    return Path.home() / ".somark"


def _read_state() -> dict[str, Any]:
    """Non-secret bookkeeping: which site the login is for, when an API key was first seen (as a hash)."""
    try:
        state = json.loads((_home() / f"{SERVICE}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _write_state(**changes: Any) -> None:
    """Merge the changes into the state file. A change to None removes the field."""
    state = {name: value for name, value in {**_read_state(), **changes}.items() if value is not None}
    target = _home() / f"{SERVICE}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, target)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _hold_env() -> None:
    """Freeze the current credential environment values. A tier or site switch calls this."""
    held = {}
    for name in _ENV_HOLD_NAMES:
        raw = os.environ.get(name, "")
        if raw.strip():
            held[name] = _digest(raw)
    _write_state(envHold=held or None)


def _env(name: str) -> str:
    """The variable's value, or empty when a switch froze this exact value. Unsetting it lifts the freeze."""
    raw = os.environ.get(name, "")
    text = raw.strip()
    held = _read_state().get("envHold")
    if not isinstance(held, dict) or name not in held:
        return text
    if text and held.get(name) == _digest(raw):
        return ""
    held = {key: value for key, value in held.items() if key != name}
    with contextlib.suppress(OSError):
        _write_state(envHold=held or None)
    return text


def _key_configured_at(key: str) -> float:
    """When this value was first seen. A changed value counts as newly configured."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    seen = _read_state().get("seenKey")
    if isinstance(seen, dict) and seen.get("hash") == digest and isinstance(seen.get("at"), (int, float)):
        return seen["at"]
    now = time.time()
    with contextlib.suppress(OSError):  # A read-only home directory must not stop a request.
        _write_state(seenKey={"hash": digest, "at": now})
    return now


def _open_keyring() -> Any:
    try:
        import keyring
        from keyring.backends import chainer, fail, null
    except ImportError:
        install = f'"{sys.executable}" -m pip install keyring'
        raise AuthError(
            _tr(
                f"缺少 keyring，无法保存登录信息。请安装后重新登录。\n  {install}\n也可{_API_KEY_ZH}。",
                f"Install keyring to save your session, then log in again.\n  {install}\n{_API_KEY_EN}",
            )
        ) from None
    try:
        backend = keyring.get_keyring()
        # Without a usable backend keyring does not fail, it returns one of these.
        usable = not isinstance(backend, (fail.Keyring, null.Keyring)) and not (
            isinstance(backend, chainer.ChainerBackend) and not backend.backends
        )
    except Exception:
        usable = False
    if not usable:
        raise AuthError(
            _tr(
                f"系统凭据库不可用。请检查凭据库是否已解锁，或{_API_KEY_ZH}。",
                f"Check that the system credential store is available and unlocked. {_API_KEY_EN}",
            )
        )
    return backend


_TEXT_FIELDS = (
    "site", "client_id", "account_label", "project_id", "project_name", "base_url", "access_token", "refresh_token",
)
_NUMBER_FIELDS = ("session_id", "access_expires_at", "session_expires_at", "configured_at")


def _is_session(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and all(isinstance(value.get(name), str) for name in _TEXT_FIELDS)
        and all(isinstance(value.get(name), (int, float)) for name in _NUMBER_FIELDS)
        and all(value[name] for name in ("base_url", "access_token", "refresh_token"))
    )


# Independently installed skills share the same session and refresh lock.
# Keep the existing on-disk and keyring identifiers across skill versions.
_STORAGE_SITES = {"cn": "cn", "global": "ai"}


def _with_store(action: Callable[[Any, str], Any], site: str) -> Any:
    """Every credential-store failure surfaces as AuthError."""
    backend = _open_keyring()
    try:
        return action(backend, f"{_STORAGE_SITES[site]}:{CLIENT_ID}")
    except Exception as exc:
        base = _tr("无法访问系统凭据库，请检查访问权限", "Cannot access the system credential store. Check its permissions")
        raise AuthError(f"{base}: {exc}" if str(exc).strip() else base) from None


def _load(site: str) -> dict[str, Any] | None:
    raw = _with_store(lambda backend, user: backend.get_password(SERVICE, user), site)
    session = _json(raw) if raw else None
    if not _is_session(session) or session["site"] != _STORAGE_SITES[site] or session["client_id"] != CLIENT_ID:
        return None
    return {**session, "site": site}


def _save(session: dict[str, Any]) -> None:
    # Compact and unescaped: Windows limits one credential to about 1280 characters.
    stored = {**session, "site": _STORAGE_SITES[session["site"]]}
    raw = json.dumps(stored, separators=(",", ":"), ensure_ascii=False)
    _with_store(lambda backend, user: backend.set_password(SERVICE, user, raw), session["site"])


def _delete(site: str) -> None:
    def action(backend: Any, user: str) -> None:
        if backend.get_password(SERVICE, user) is not None:
            backend.delete_password(SERVICE, user)

    _with_store(action, site)


def _saved_site() -> str | None:
    sites = _read_state().get("sessions")
    site = sites.get(CLIENT_ID) if isinstance(sites, dict) else None
    return next((region for region, stored in _STORAGE_SITES.items() if stored == site), None)


def _set_saved_site(site: str | None) -> None:
    sites = _read_state().get("sessions")
    sites = dict(sites) if isinstance(sites, dict) else {}
    sites.pop(CLIENT_ID, None)
    if site:
        sites[CLIENT_ID] = _STORAGE_SITES[site]
    _write_state(sessions=sites)


def _saved_session() -> dict[str, Any] | None:
    """The login on this machine. None when there is none, it is past its 30 days, or it cannot be read."""
    site = _saved_site()
    if site is None:
        return None
    try:
        session = _load(site)
    except AuthError:
        return None
    return session if session and session["session_expires_at"] > time.time() else None


# ---------------------------------------------------------------- tiers

def _configured_base_url() -> tuple[str, str]:
    """The address requests go to, and where it is set: SOMARK_BASE_URL (or SOMARK_API_BASE_URL), else the
    one `use` saved. ("", "") when there is neither: the official API."""
    for name in ("SOMARK_BASE_URL", "SOMARK_API_BASE_URL"):
        value = _env(name).rstrip("/")
        if value:
            return value, name
    saved = _text(_read_state().get("baseUrl")).strip().rstrip("/")
    return (saved, "use") if saved else ("", "")


def _set_base_url(url: str | None) -> None:
    """`use` keeps one address: writing one removes the old one, and the fields from before the single address."""
    _write_state(baseUrl=url or None, **{name: None for name in _LEGACY_STATE_KEYS})


def _tier_of(url: str) -> str:
    """api, oxr or private: the address decides. No address is the official API."""
    if not url:
        return "api"
    if _is_oxr(url):
        return "oxr"
    return "api" if _auto_target(url) else "private"


def _mode() -> str:
    return _tier_of(_configured_base_url()[0])


def _held_env_names() -> list[str]:
    return [name for name in _ENV_HOLD_NAMES if os.environ.get(name, "").strip() and not _env(name)]


def _warn_held_env() -> None:
    names = ", ".join(_held_env_names())
    if names:
        print(
            _tr(
                f"已忽略以下环境变量的原值：{names}。如需继续使用，请更新其值。",
                f"Previous values ignored for {names}. Set new values to use these variables again.",
            )
        )


def _active_oxr_url() -> str:
    """The free-tier address. A test may point OXR_BASE_URL at a local server."""
    if OXR_BASE_URL not in OXR_BASE_URLS.values():
        return OXR_BASE_URL
    return OXR_BASE_URLS[_saved_site() or _default_region()]


def _is_oxr(url: str) -> bool:
    normalized = url.strip().rstrip("/")
    return normalized == OXR_BASE_URL.rstrip("/") or normalized in OXR_BASE_URLS.values()


def _private_url_problem(url: str) -> str | None:
    """Why this address cannot be a private deployment. None when it can."""
    try:
        _validate_base_url(url)
    except AuthError as exc:
        return str(exc)
    parts = urlsplit(url)
    if parts.hostname in OFFICIAL_HOSTS or parts.hostname in {urlsplit(u).hostname for u in OXR_BASE_URLS.values()} or _is_oxr(url):
        return _tr(
            "该地址属于 SoMark 官方服务，无法用于私有化部署。请提供私有化部署地址，或选择以下服务。\n"
            "  官方 API      python somark_auth.py use api\n"
            "  OXR 免费服务  python somark_auth.py use oxr",
            "A SoMark service URL cannot be used for a private deployment. Provide your deployment URL "
            "or select one of these services.\n"
            "  Official API  python somark_auth.py use api\n"
            "  Free OXR      python somark_auth.py use oxr",
        )
    return None


def _auto_target(target: str) -> bool:
    """An address for the official tier: an official host, or the one the login or SOMARK_AUTH_ORIGIN is for."""
    if _is_official(target):
        return True
    session = _saved_session()
    if session and _same_origin(target, session["base_url"]):
        return True
    override = os.environ.get("SOMARK_AUTH_ORIGIN", "").strip()
    return bool(override) and _same_origin(target, override)


def _pdf_page_count(data: bytes) -> int | None:
    """Pages of a PDF, read without a PDF library. None when it cannot be told.

    The root of the page tree, an object of /Type /Pages, holds the total in /Count. It is a plain object,
    or one of the objects compressed into an object stream (/Type /ObjStm).
    """
    def counts(chunk: bytes) -> list[int]:
        if not re.search(rb"/Type\s*/Pages\b", chunk):
            return []
        found = re.search(rb"/Count\s+(\d+)", chunk)
        return [int(found.group(1))] if found else []

    totals: list[int] = []
    for body in re.findall(rb"\d+\s+\d+\s+obj\b(.*?)\bendobj", data, re.S):
        head, marker, stream = body.partition(b"stream")
        if not marker or not re.search(rb"/Type\s*/ObjStm\b", head):
            totals += counts(body)
            continue
        first = re.search(rb"/First\s+(\d+)", head)
        try:
            plain = zlib.decompressobj().decompress(stream.lstrip(b"\r\n"))
        except zlib.error:
            continue
        if not first:
            continue
        start = int(first.group(1))
        try:
            offsets = [int(number) for number in plain[:start].split()[1::2]]
        except ValueError:
            continue
        for index, offset in enumerate(offsets):
            end = offsets[index + 1] if index + 1 < len(offsets) else len(plain) - start
            totals += counts(plain[start + offset:start + end])
    return max(totals) if totals else None


def _check_oxr_upload(path: str | Path) -> None:
    """Refuse a file over the free tier's limits before uploading it. The tier would not parse all of it."""
    file = Path(path)
    suffix = file.suffix.lower()
    other = _tr(
        f"如需切换至 SoMark 官方 API，请登录。\n  {_login_command()}",
        f"To switch to the official SoMark API, log in.\n  {_login_command()}",
    )
    if suffix not in OXR_SUFFIXES:
        raise UploadRefused(
            _tr(
                f"文件未上传。OXR 免费服务不支持此格式（{suffix or '无扩展名'}）。请使用 PDF、PNG、JPG、JPEG、BMP、TIF、TIFF 或 WebP。{other}",
                f"File not uploaded. Free OXR does not support {suffix or 'files without an extension'}. Use PDF, PNG, JPG, JPEG, BMP, TIF, TIFF or WebP. {other}",
            )
        )
    size = file.stat().st_size
    if size > OXR_MAX_BYTES:
        raise UploadRefused(
            _tr(
                f"文件大小为 {size / 1048576:.2f} MB，超过 OXR 免费服务的 10 MB 限制，未上传。{other}",
                f"File not uploaded. The file size ({size / 1048576:.2f} MB) exceeds the 10 MB limit for free OXR. {other}",
            )
        )
    if suffix != ".pdf":
        return
    pages = _pdf_page_count(file.read_bytes())
    if pages is None:
        raise UploadRefused(
            _tr(
                f"OXR 免费服务仅支持 20 页以内的 PDF。无法确认当前文件页数，未上传。{other}",
                f"PDF not uploaded. The page count could not be verified against the 20-page limit for free OXR. {other}",
            )
        )
    if pages > OXR_MAX_PAGES:
        raise UploadRefused(
            _tr(
                f"该 PDF 共 {pages} 页，超过 OXR 免费服务的 20 页限制，未上传。{other}",
                f"PDF not uploaded. This PDF has {pages} pages, exceeding the 20-page limit for free OXR. {other}",
            )
        )


_thread_lock = threading.Lock()


@contextlib.contextmanager
def _locked(site: str) -> Iterator[None]:
    """One login, refresh or logout at a time on this machine.

    Refreshing one refresh token twice makes the server revoke the session.
    """
    def timed_out() -> TemporaryError:
        return TemporaryError(
            _tr(
                "其他进程正在更新登录信息，等待超时。请稍后重试。",
                "Timed out waiting for another process to update the session. Try again later.",
            )
        )

    deadline = time.monotonic() + LOCK_TIMEOUT
    if not _thread_lock.acquire(timeout=LOCK_TIMEOUT):
        raise timed_out()
    try:
        filename = f"refresh-{SERVICE}-{_STORAGE_SITES[site]}-{CLIENT_ID}.lock"
        name = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in filename)
        _home().mkdir(parents=True, exist_ok=True)
        with open(_home() / name, "a+b") as handle:
            if os.name == "nt":
                import msvcrt

                def attempt() -> None:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

                def release() -> None:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                def attempt() -> None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

                def release() -> None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

            while True:
                try:
                    attempt()
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise timed_out() from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                release()
    finally:
        _thread_lock.release()


# ---------------------------------------------------------------- keeping a session valid

def _refresh(session: dict[str, Any]) -> dict[str, Any]:
    site = session["site"]
    origin = _auth_origin(site)
    with _locked(site):
        current = _load(site)
        if current is None:
            raise LoginRequired(_expired_message())
        if current["refresh_token"] != session["refresh_token"]:
            return current  # Another process renewed it while this one was waiting.

        url = f"{origin}/api/v2/integration_auth/refresh"
        body = {"client_id": CLIENT_ID, "refresh_token": current["refresh_token"]}
        status, payload, _ = _post_json(url, body)
        if status == 409 and _reason(payload) == "refresh_conflict":
            status, payload, _ = _post_json(url, body)

        if status == 0 or status == 429 or status >= 500:
            raise TemporaryError(
                _tr(
                    "暂时无法续期应用授权。请稍后重试。",
                    "Could not renew the session. Try again later.",
                )
            )
        if status != 200:
            reason = _reason(payload)
            if reason == "client_disabled":
                raise LoginRequired(
                    _tr(
                        f"应用 {CLIENT_ID} 已停用，无法续期。请联系管理员，或{_API_KEY_ZH}。",
                        f"Application {CLIENT_ID} is disabled. Contact your administrator. {_API_KEY_EN}",
                    )
                )
            ended = _why_ended(reason)
            if status in (401, 404) or ended:
                with contextlib.suppress(AuthError):
                    _delete(site)
            raise LoginRequired(ended or _expired_message())

        data = _data(payload) or {}
        if not _text(data.get("access_token")) or not _text(data.get("refresh_token")):
            raise LoginRequired(_expired_message())
        updated = {
            **current,
            "access_token": data["access_token"],
            "refresh_token": data["refresh_token"],
            "access_expires_at": time.time() + (_whole(data.get("expires_in")) or 900),
        }
        _save(updated)
        return updated


def _why_ended(reason: str) -> str | None:
    """Reasons after which the server never renews this session again."""
    again = _login_command()
    messages = {
        "refresh_token_reused": (
            f"检测到刷新令牌重复使用，服务端已撤销授权。请重新登录。\n  {again}",
            f"The server revoked this session because its refresh token was reused. Log in again.\n  {again}",
        ),
        "session_revoked": (
            f"应用授权已撤销。请重新登录。\n  {again}",
            f"This session was revoked. Log in again.\n  {again}",
        ),
        "session_expired": (
            f"应用授权已到期，有效期最长为 30 天。请重新登录。\n  {again}",
            f"Your session has expired (30-day limit). Log in again.\n  {again}",
        ),
        "project_unavailable": (
            f"当前授权项目不可用。请重新登录并选择可用项目。\n  {again}",
            f"The authorized project is unavailable. Log in again and select an available project.\n  {again}",
        ),
    }
    return _tr(*messages[reason]) if reason in messages else None


def _revoke(session: dict[str, Any]) -> bool:
    try:
        url = f"{_auth_origin(session['site'])}/api/v2/integration_auth/revoke"
    except AuthError:
        return False
    status, payload, _ = _post_json(url, {"client_id": CLIENT_ID, "refresh_token": session["refresh_token"]})
    return status == 200 and isinstance(payload, dict) and payload.get("code") in (0, None)


# ---------------------------------------------------------------- calling the API

def _mask(key: str) -> str:
    return f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "***"


def _choose(key: str | None = None) -> tuple[str, dict[str, Any] | None, str, float]:
    """("session" | "api_key" | "none", session, key, key_at): the one configured later is used.

    The key is SOMARK_API_KEY unless one is given; "" means none.
    """
    session = _saved_session()
    key = _env("SOMARK_API_KEY") if key is None else key
    key_at = _key_configured_at(key) if key else 0.0
    if session and (not key or session["configured_at"] >= key_at):
        return "session", session, key, key_at
    return ("api_key" if key else "none"), session, key, key_at


def connect(base_url: str | None = None, api_key: str | None = None) -> "Connection":
    """Resolve the upload destination before choosing credentials. Never trust a per-file private URL."""
    configured, _ = _configured_base_url()
    target = (base_url or "").strip().rstrip("/") or configured
    if target:
        _validate_base_url(target)
    tier = _tier_of(target)
    if tier == "oxr":
        return Connection(target, tier="oxr")
    explicit_key = (api_key or "").strip()
    if tier == "private":
        problem = _private_url_problem(target)
        if problem:
            raise AuthError(problem)
        if target != configured:
            raise AuthError(_tr(
                "请先通过 use private --url 或 SOMARK_BASE_URL 配置可信的私有化部署地址。仅指定 --base-url 无法切换服务。",
                "Set the trusted private URL using use private --url or SOMARK_BASE_URL first. The --base-url option alone cannot switch services.",
            ))
        key = _env("SOMARK_PRIVATE_API_KEY")
        if explicit_key or (not key and _env("SOMARK_API_KEY")):
            raise AuthError(_tr(
                "私有化部署请使用 SOMARK_PRIVATE_API_KEY。如已指定 --api-key，请移除该参数。免密访问请清除 SOMARK_API_KEY 和 SOMARK_PRIVATE_API_KEY。",
                "Use SOMARK_PRIVATE_API_KEY for private deployments and omit --api-key. For keyless access, unset both SOMARK_API_KEY and SOMARK_PRIVATE_API_KEY.",
            ))
        return Connection(target, api_key=key or None, tier="private")

    # Integration and login origins may use their own session, never the official environment key.
    if explicit_key:
        if target and not (_is_official(target) or _is_loopback(target)):
            raise AuthError(_tr("无法向该地址发送官方 API Key。请检查 API 地址。", "Cannot send an official API key to this address. Check the API URL."))
        return Connection(target or DEFAULT_BASE_URL, api_key=explicit_key)
    key = _env("SOMARK_API_KEY") if not target or _is_official(target) else ""
    if configured and not _is_official(configured):
        key = ""
    use, session, key, _ = _choose(key)
    notice = ""
    if use == "session" and session and target and not _same_origin(target, session["base_url"]):
        use = "api_key" if key else "none"
        notice = _tr(
            "请求地址与登录站点不匹配，本次请求未使用应用授权。请核对 API 地址和登录区域。",
            "The request URL does not match the authorized API. Check the API URL and login region. This request will not use the session.",
        )
    elif use == "session" and session and key:
        notice = _tr(
            f"本次使用 {DISPLAY_NAME} 应用授权，项目为「{session['project_name']}」。\n"
            f"API Key（{_mask(key)}）配置时间较早，未使用。",
            f"Using application authorization · {DISPLAY_NAME} · project {session['project_name']}\n"
            f"An older API key ({_mask(key)}) is present and was not used.",
        )
    elif use == "api_key" and session:
        notice = _tr(
            f"本次使用 API Key（{_mask(key)}），用量计入该密钥所属项目。\n"
            f"项目「{session['project_name']}」的应用授权配置时间较早，未使用。\n"
            f"如需改用应用授权，请重新登录。\n  {_login_command()}\n"
            f"如需撤销应用授权，请退出登录。\n  {_logout_command()}",
            f"Using API key ({_mask(key)}). Usage is attributed to the API key's project.\n"
            f"The older authorization for project {session['project_name']} is inactive.\n"
            f"To use the application authorization, log in again.\n  {_login_command()}\n"
            f"To revoke the authorization, log out.\n  {_logout_command()}",
        )
    if notice:
        _print_error(notice)

    if use == "session" and session:
        return Connection(target or session["base_url"], session=session)
    if use == "api_key":
        return Connection(target or DEFAULT_BASE_URL, api_key=key)
    raise LoginRequired(
        _tr(
            f"尚未登录 SoMark。请运行以下命令，在浏览器中完成授权后重试。\n  {_login_command()}",
            f"Sign in to SoMark with the following command. Approve the request in your browser, then try again.\n  {_login_command()}",
        )
    )


def connect_or_exit(base_url: str | None = None, api_key: str | None = None) -> "Connection":
    """For scripts: connect, or explain what is wrong and exit."""
    with exit_on_error():
        connection = connect(base_url, api_key)
        connection.token()  # An authorization that can no longer be renewed shows up here, before any work.
        return connection


@contextlib.contextmanager
def exit_on_error() -> Iterator[None]:
    """For scripts: an explanation instead of a traceback. Exits with EXIT_LOGIN_REQUIRED when a login is needed."""
    try:
        yield
    except (RuntimeError, ValueError, FileNotFoundError, PermissionError) as exc:
        # Parser validation and task errors are raised before or after authorization.
        _print_error(_tr(f"错误：{exc}", f"Error: {exc}"))
        raise SystemExit(EXIT_LOGIN_REQUIRED if isinstance(exc, LoginRequired) else 1) from None


def _print_error(text: str) -> None:
    """Print to stderr. A project name may not fit the console's encoding; that must not stop the run."""
    encoding = getattr(sys.stderr, "encoding", None) or "utf-8"
    print(text.encode(encoding, "replace").decode(encoding), file=sys.stderr)


class Connection:
    """One credential, or none on the free tier, and the API address it is for."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        session: dict[str, Any] | None = None,
        tier: str = "api",
    ):
        _validate_base_url(base_url)
        self.base_url = base_url
        self.tier = tier
        self._api_key = api_key
        self._session = session

    def check_upload(self, path: str | Path) -> None:
        """Call before uploading a file. Raises UploadRefused when the free tier does not take it."""
        if self.tier == "oxr":
            _check_oxr_upload(path)

    def _credential(self, token: str | None) -> dict[str, str]:
        """Form fields of the credential: none with a token, and none without a key."""
        return {} if token or not self._api_key else {"api_key": self._api_key}

    async def post(self, http: Any, path: str, build_form: Callable[[], Any]) -> dict[str, Any]:
        """POST with an aiohttp session. `build_form` returns a new aiohttp.FormData each time it is called.

        Raises TemporaryError when trying again may help, RuntimeError otherwise.
        """
        headers = self._idempotency(path, None)
        renewed = False
        while True:
            token = self.token()
            form = build_form()
            for name, value in self._credential(token).items():
                form.add_field(name, value)
            async with http.post(
                self.base_url + path,
                data=form,
                headers={**headers, **self._authorization(token)},
                allow_redirects=False,
            ) as response:
                status, body = response.status, await _response_text(response)
            if self._renew(status, body, token, renewed):
                renewed = True
                continue
            if status != 200:
                raise _failure(status, body)
            payload = _json(body)
            if not isinstance(payload, dict) or not payload:
                raise RuntimeError(_tr("解析服务未返回有效的 JSON 对象。请检查 API 地址和服务状态。", "The service did not return a valid JSON object. Check the API URL and service status."))
            return payload

    def request(
        self,
        path: str,
        build_body: Callable[[dict[str, str]], tuple[bytes, str]],
        timeout: float,
        idempotency_key: str | None = None,
    ) -> bytes:
        """POST with the standard library. `build_body` gets the credential's form fields and returns the
        body and its Content-Type.

        Raises urllib.error.HTTPError and URLError like urlopen, with the response body still readable.
        """
        headers = self._idempotency(path, idempotency_key)
        renewed = False
        while True:
            token = self.token()
            body, content_type = build_body(self._credential(token))
            request = urllib.request.Request(
                self.base_url + path,
                data=body,
                headers={
                    "Content-Type": content_type,
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                    **headers,
                    **self._authorization(token),
                },
                method="POST",
            )
            try:
                with _strict.open(request, timeout=timeout) as response:
                    return _read_limited(response, MAX_RESPONSE_BYTES)
            except urllib.error.HTTPError as exc:
                with exc:
                    answer = _read_limited(exc, MAX_AUTH_BYTES)
                if self._renew(exc.code, answer, token, renewed):
                    renewed = True
                    continue
                hint = _hint(_json(answer))
                if hint:
                    raise AuthError(hint) from None
                raise urllib.error.HTTPError(exc.url, exc.code, exc.reason, exc.headers, io.BytesIO(answer)) from None

    @staticmethod
    def _idempotency(path: str, key: str | None) -> dict[str, str]:
        """Sending a submission again must not create a second task."""
        return {"Idempotency-Key": key or str(uuid.uuid4())} if path in SUBMIT_PATHS else {}

    @staticmethod
    def _authorization(token: str | None) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _current(self) -> dict[str, Any]:
        session = _load(self._session["site"]) if self._session else None
        if session is None:
            raise LoginRequired(_expired_message())
        return session

    def token(self) -> str | None:
        """A valid access token, renewed when it is about to expire. None when this is an API key."""
        if self._session is None:
            return None
        current = self._current()
        if current["access_expires_at"] - time.time() < REFRESH_MARGIN:
            current = _refresh(current)
        return current["access_token"]

    def _renew(self, status: int, body: bytes | str, token: str | None, renewed: bool) -> bool:
        """Whether the API rejected an expired token that is now renewed, so the request can be sent again."""
        if token is None or status != 401 or _reason(_json(body)) != "invalid_token":
            return False
        if renewed:
            raise LoginRequired(_expired_message())
        current = self._current()
        if current["access_token"] == token:  # Otherwise another request already renewed it.
            _refresh(current)
        return True


def _hint(payload: Any) -> str | None:
    """What the user can do about a credential the API refused."""
    hints = {
        "key_without_project": (
            "API Key 尚未绑定项目。请在工作台为该密钥绑定项目后重试。",
            "This API key is not bound to a project. Choose a project for it in the workbench, then retry.",
        ),
        "project_unavailable": (
            "当前凭据所属项目不可用。请更换 API Key，或重新登录并选择可用项目。",
            "The credential's project is no longer available. Use another key, or log in again and choose a project.",
        ),
        "multiple_credentials": (
            "请求包含多种凭据。请仅使用 API Key 或应用授权中的一种。",
            "A request can carry only one credential (API key or application authorization).",
        ),
    }
    reason = _reason(payload)
    return _tr(*hints[reason]) if reason in hints else None


def http_error_message(status: int) -> str:
    """Show an action for the HTTP status without exposing the response body."""
    if status == 429:
        action = _tr("请求过于频繁，请稍后重试。", "Too many requests. Try again later.")
    elif status >= 500:
        action = _tr("服务暂时不可用，请稍后重试。", "Service unavailable. Try again later.")
    elif status in (401, 403):
        action = _tr("请检查登录状态、API Key 和项目权限。", "Check your login, API key and project permissions.")
    elif 300 <= status < 400:
        action = _tr("未跟随重定向，请检查 API 地址。", "Redirect blocked. Check the API URL.")
    elif status == 400:
        action = _tr("请检查请求参数。", "Check the request parameters.")
    elif status == 413:
        action = _tr("请求内容过大，请压缩或拆分文件后重试。", "Request too large. Compress or split the file and try again.")
    else:
        action = _tr("请核对 API 地址和请求参数。", "Check the API URL and request parameters.")
    return _tr(f"SoMark 请求失败（HTTP {status}）。{action}", f"SoMark request failed (HTTP {status}). {action}")


def _failure(status: int, body: str) -> Exception:
    hint = _hint(_json(body))
    if hint:
        return AuthError(hint)
    message = http_error_message(status)
    return TemporaryError(message) if status == 429 or status >= 500 else RuntimeError(message)


# ---------------------------------------------------------------- commands

def _abnormal(detail: str = "") -> AuthError:
    base = _tr("授权服务响应异常，请稍后重试", "Unexpected authorization response. Try again later")
    return AuthError(f"{base} ({detail})" if detail else base)


def _shape(data: dict[str, Any]) -> str:
    """Field names only, never values."""
    return "fields: " + ",".join(sorted(data))


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _whole(value: Any) -> int | None:
    """A positive whole number, or None."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _device_label(explicit: str | None) -> str | None:
    """The backend refuses control characters and more than 64 characters."""
    saved = _read_state().get("deviceLabel")
    for candidate in (explicit, os.environ.get("SOMARK_DEVICE_LABEL"), saved, platform.node()):
        label = "".join(ch for ch in _text(candidate).strip() if ch.isprintable())[:64].strip()
        if label:
            return label
    return None


_DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")


def _device_id() -> str | None:
    """A random id for this machine, kept in the state file.

    Not a secret: the backend stores only its hash. With it, logging in again on this machine with the
    same account replaces this machine's authorization instead of adding one.
    """
    saved = _read_state().get("deviceId")
    if isinstance(saved, str) and _DEVICE_ID.fullmatch(saved):
        return saved
    created = secrets.token_urlsafe(24)
    try:
        _write_state(deviceId=created)
    except OSError:
        return None  # An id that changes on every login would not identify the machine.
    return created


def _request_approval(origin: str, label: str | None, device_id: str | None = None) -> dict[str, Any]:
    # The backend accepts exactly these four fields; any other field is a 400.
    body = {"client_id": CLIENT_ID, "authorization_mode": "project"}
    if label:
        body["device_label"] = label
    url = f"{origin}/api/v2/integration_auth/requests"
    status, payload, _ = _post_json(url, {**body, "device_id": device_id} if device_id else body)
    if status == 400 and device_id:
        # A backend from before device_id refuses the field. Without it, every login adds an authorization.
        status, payload, _ = _post_json(url, body)
    if status == 0:
        raise AuthError(_tr(f"无法连接授权服务（{origin}）。请检查网络连接后重试。", f"Could not reach the authorization service at {origin}. Check your network connection and try again."))
    created = _data(payload)
    if status != 200 or created is None:
        detail = [f"HTTP {status}" if status != 200 else "", _message(payload)[:200]]
        raise _abnormal(": ".join(part for part in detail if part))
    if not all(created.get(name) for name in ("request_id", "verification_uri", "verification_code", "device_code")):
        raise _abnormal(_shape(created))

    # The approval page must belong to the site this login started from.
    page, source = _split(_text(created["verification_uri"])), _split(origin)
    if not page or not source or page.hostname != source.hostname:
        raise _abnormal()
    if page.scheme != "https" and not (page.scheme == source.scheme == "http" and page.hostname in LOOPBACK_HOSTS):
        raise _abnormal()
    return created


def _wait_for_approval(origin: str, created: dict[str, Any]) -> dict[str, Any]:
    again = _tr("请重新运行登录命令。", "Run the login command again.")
    expired = AuthError(_tr(f"授权请求已过期。{again}", f"Authorization expired. {again}"))
    interval = _whole(created.get("interval")) or 5
    deadline = time.monotonic() + (_whole(created.get("expires_in")) or 600)
    body = {"client_id": CLIENT_ID, "device_code": created["device_code"]}
    while time.monotonic() < deadline:
        status, payload, retry_after = _post_json(f"{origin}/api/v2/integration_auth/token", body)
        reason = _reason(payload)
        if status == 429:
            time.sleep(max(1, retry_after or interval))
            continue
        if status == 403 or reason == "access_denied":
            raise AuthError(_tr(f"授权已取消。{again}", f"Authorization was cancelled. {again}"))
        if status == 410 or reason == "expired_token":
            raise expired
        if status == 409:
            raise AuthError(_tr(f"授权请求已失效。{again}", f"Authorization is no longer valid. {again}"))
        if status == 404:
            raise AuthError(_tr(f"授权请求无效。{again}", f"The authorization request is invalid. {again}"))
        if status == 0 or status >= 500:
            time.sleep(interval)
            continue
        data = _data(payload)
        if status != 200 or data is None:
            raise _abnormal(f"HTTP {status}" if status != 200 else _message(payload)[:200])
        if data.get("status") != "pending":
            return data
        time.sleep(interval)
    raise expired


def _session_from(origin: str, site: str, data: dict[str, Any]) -> dict[str, Any]:
    loopback = _is_loopback(origin)
    if data.get("api_key") and not data.get("access_token"):
        # The site still runs the old flow. A key obtained this way is refused, not saved.
        raise AuthError(
            _tr(
                f"当前站点尚未开通项目授权。请{_API_KEY_ZH}。",
                f"Project authorization is not available on this site yet. {_API_KEY_EN}",
            )
        )
    # Official sites must say "approved". Only a loopback test backend may leave the field out.
    approved = data["status"] == "approved" if "status" in data else loopback
    base_url = _text(data.get("base_url")).rstrip("/")
    session_id = _whole(data.get("session_id"))
    if not (approved and _text(data.get("access_token")) and _text(data.get("refresh_token")) and base_url and session_id):
        raise _abnormal(_shape(data))
    # The origin is an official site or the one SOMARK_AUTH_ORIGIN names, such as a test deployment.
    if not _is_official(base_url) and not _same_origin(base_url, origin) and not (loopback and _is_loopback(base_url)):
        raise _abnormal()

    # The documented shape nests the project. Some deployments return it flat.
    project = data.get("project")
    if not isinstance(project, dict):
        project = {"id": data.get("project_id"), "name": data.get("project_name")}
    now = time.time()
    return {
        "site": site,
        "client_id": CLIENT_ID,
        "session_id": session_id,
        "account_label": _text(data.get("account_label")),
        "project_id": str(project.get("id") or ""),
        "project_name": _text(project.get("name")),
        "base_url": base_url,
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "access_expires_at": now + (_whole(data.get("expires_in")) or 900),
        "session_expires_at": _session_expiry(_text(data.get("session_expires_at")), now),
        "configured_at": now,
    }


def _session_expiry(value: str, now: float) -> float:
    """The backend sends UTC without a zone. An unreadable value falls back to the 30-day limit."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return now + SESSION_LIFETIME
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _drop_login() -> None:
    """Revoke and delete the saved login without changing the tier."""
    site = _saved_site()
    if not site:
        return
    try:
        with _locked(site):
            session = _load(site)
            if session:
                _revoke(session)
            _delete(site)
    except (AuthError, TemporaryError, OSError):
        return
    _set_saved_site(None)


def login(region: str | None = None, open_browser: bool = True, device_label: str | None = None) -> None:
    if region is None:
        region = _default_region()
        if not os.environ.get("SOMARK_AUTH_ORIGIN"):
            other = "global" if region == "cn" else "cn"
            print(
                _tr(
                    f"已根据系统语言选择 {SITE_ORIGINS[region]}。如需登录 {SITE_ORIGINS[other]}，请指定 --region {other}。",
                    f"Using {SITE_ORIGINS[region]}, chosen from this machine's language. "
                    f"For {SITE_ORIGINS[other]}, add --region {other}",
                )
            )
    origin = _auth_origin(region)
    site = _site_of(origin)
    _load(site)  # Fails here, before the browser, when there is no credential store.
    # Like somark login: another tier or another site drops the login, and the environment's values stop counting.
    left = _mode()
    previous = _saved_site()
    if left != "api" or (previous and previous != site):
        _hold_env()
        _drop_login()
        _warn_held_env()

    label = _device_label(device_label)
    if device_label and label:
        _write_state(deviceLabel=label)
    created = _request_approval(origin, label, _device_id())
    print(f"verification_code={created['verification_code']}")
    print(f"verification_uri={created['verification_uri']}")
    print(_tr(
        "请在浏览器中核对验证码，确认一致后选择项目并授权。",
        "Check that the code in your browser matches the one above, then select a project and approve access.",
    ), flush=True)
    if open_browser:
        with contextlib.suppress(Exception):  # The link above works in any browser.
            webbrowser.open(created["verification_uri"])
    data = _wait_for_approval(origin, created)

    # Dates an API key already here to before this login, so that the login counts as the newer configuration.
    key = _env("SOMARK_API_KEY")
    if key:
        _key_configured_at(key)
    session = _session_from(origin, site, data)
    replaced = _keep(session)
    # A login chooses the official API: the address chosen with `use` goes.
    with contextlib.suppress(OSError):
        _set_base_url(None)

    print(_tr("已登录", "Logged in"))
    if left != "api":
        print(_tr(f"已从 {left} 切换至 SoMark 官方 API（api）", f"Switched from {left} back to the official API (api)"))
    print(_tr(f"站点：{site}", f"Site: {site}"))
    print(_tr(f"账号：{session['account_label']}", f"Account: {session['account_label']}"))
    print(
        _tr(
            f"项目：{session['project_name']}（{session['project_id']}）",
            f"Project: {session['project_name']} ({session['project_id']})",
        )
    )
    if key:
        print(
            _tr(
                f"当前使用 {DISPLAY_NAME} 应用授权，用量计入所选项目。本次未使用 API Key（{_mask(key)}）。",
                f"Usage for {DISPLAY_NAME} will count toward the selected project. "
                f"API key ({_mask(key)}) was not used."
            )
        )
    if not all([_revoke(old) for old in replaced]):
        print(
            _tr(
                "无法确认原应用授权是否已撤销。请在工作台检查并撤销原授权。",
                "The previous application authorization could not be revoked on the server. Revoke it in the workbench.",
            )
        )


def _keep(session: dict[str, Any]) -> list[dict[str, Any]]:
    """Save the session. Returns the ones it replaces, which still have to be revoked."""
    site = session["site"]
    replaced = []
    try:
        with _locked(site):
            old_site = _saved_site()
            for each in {site, old_site or site}:
                old = _load(each)
                # The backend overwrites this machine's authorization in place: the same session must stay.
                same = each == site and old is not None and old["session_id"] == session["session_id"]
                if old and old["refresh_token"] != session["refresh_token"] and not same:
                    replaced.append(old)
            _save(session)
            _set_saved_site(site)
            if old_site and old_site != site:
                _delete(old_site)
    except (AuthError, TemporaryError, OSError):
        # The server already issued this session, but nothing on this machine can use it.
        raise AuthError(
            _tr(
                f"授权已完成，但登录信息未能保存到系统凭据库。请在工作台撤销本次授权。如需使用 API Key，请{_API_KEY_ZH}。",
                "Authorization completed, but it could not be saved to the system credential store. "
                f"Revoke it in the workbench. {_API_KEY_EN}",
            )
        ) from None
    return replaced


def logout() -> None:
    site = _saved_site()
    if site:
        try:
            with _locked(site):
                session = _load(site)
                if session and not _revoke(session):
                    print(
                        _tr(
                            "无法确认服务端是否已撤销授权。请在工作台检查授权状态，必要时手动撤销。",
                            "Could not confirm revocation. Check the authorization in the workbench and revoke it if still active.",
                        )
                    )
                _delete(site)
        except (AuthError, TemporaryError):
            print(
                _tr(
                    "无法删除系统凭据库中的登录记录。已停用该记录，请检查凭据库访问权限。",
                    "The session could not be removed from the system credential store. It will not be used again.",
                )
            )
        _set_saved_site(None)
    saved = _text(_read_state().get("baseUrl")).strip()
    with contextlib.suppress(OSError):
        _set_base_url(None)
    print(_tr("已退出登录", "Logged out"))
    if saved:
        print(_tr("已清除通过 use 命令设置的服务地址。", "Cleared the service URL set with the use command."))
    configured, source = _configured_base_url()
    if configured:
        print(
            _tr(
                f"后续请求仍使用环境变量 {source} 指定的服务地址。如需停用，请清除该变量。",
                f"Requests still use the service URL set by {source}. Unset this variable to stop using that URL.",
            )
        )
    if _env("SOMARK_API_KEY"):
        print(
            _tr(
                "退出登录不会清除 SOMARK_API_KEY。如需停用该密钥，请清除该环境变量。",
                "Logging out leaves SOMARK_API_KEY set. Unset it to stop using this key.",
            )
        )


def _tier_lines(tier: str, url: str, source: str) -> tuple[bool, list[str]]:
    """Whether the free or the private tier at this address can take requests, and lines describing it."""
    where = _tr(f"（来自环境变量 {source}）", f" (from {source})") if source.startswith("SOMARK_") else ""
    if tier == "oxr":
        return True, [
            _tr("服务模式：oxr（OXR 免费服务，无需登录）", "Tier: oxr (free tier, no login)"),
            _tr(f"地址：{url}{where}", f"Address: {url}{where}"),
            _tr(
                "每个文件不超过 10 MB 和 20 页。支持的格式包括 PDF、PNG、JPG、JPEG、BMP、TIF、TIFF、WebP",
                "Limits: up to 10 MB and 20 pages per file; PDF, PNG, JPG, JPEG, BMP, TIF, TIFF and WebP only",
            ),
        ]
    problem = _private_url_problem(url)
    key = _env("SOMARK_PRIVATE_API_KEY")
    if not problem and not key and _env("SOMARK_API_KEY"):
        problem = _tr("私有化部署请配置 SOMARK_PRIVATE_API_KEY。免密访问请清除 SOMARK_API_KEY。", "Set SOMARK_PRIVATE_API_KEY for private access or unset SOMARK_API_KEY for keyless access.")
    lines = [
        _tr("服务模式：private（私有化部署）", "Tier: private (private deployment)"),
        problem or _tr(f"地址：{url}{where}", f"Address: {url}{where}"),
        _tr(f"API Key：{_mask(key)}，来自环境变量 SOMARK_PRIVATE_API_KEY", f"API key: {_mask(key)}, from SOMARK_PRIVATE_API_KEY")
        if key
        else _tr("API Key：未配置，请求将不携带密钥", "API key: none (requests carry no key)"),
    ]
    return problem is None, lines


def status(output: str = "text") -> bool:
    """Print which tier and credential requests use. Returns whether they can be sent."""
    url, source = _configured_base_url()
    mode = _tier_of(url)
    if mode != "api":
        ready, lines = _tier_lines(mode, url, source)
        key = _env("SOMARK_PRIVATE_API_KEY") if mode == "private" else ""
        if output == "json":
            print(
                json.dumps(
                    {
                        "logged_in": ready,
                        "active_mode": mode,
                        "credential": mode,
                        "base_url": url,
                        "api_key_masked": _mask(key) if key else None,
                    },
                    ensure_ascii=False,
                )
            )
            return ready
        print("Ready" if ready else "Not ready")
        for line in lines:
            print(line)
        return ready

    use, session, key, key_at = _choose()
    if output == "json":
        print(
            json.dumps(
                {
                    "logged_in": use != "none",
                    "active_mode": "api",
                    "credential": use,
                    "base_url": session["base_url"] if use == "session" and session else None,
                    "project_id": session["project_id"] if session else None,
                    "project_name": session["project_name"] if session else None,
                    "session_expires_at": session["session_expires_at"] if session else None,
                    "session_configured_at": session["configured_at"] if session else None,
                    "api_key_masked": _mask(key) if key else None,
                    "api_key_configured_at": key_at if key else None,
                },
                ensure_ascii=False,
            )
        )
        return use != "none"

    def state(active: bool) -> str:
        return _tr("使用中", "in use") if active else _tr("未使用", "unused")

    print("Ready" if use != "none" else "Not ready")
    print(_tr("服务模式：api（SoMark 官方 API）", "Tier: api (official SoMark API)"))
    if use == "none":
        print(_tr(
            f"未检测到有效凭据。请登录 SoMark 或{_API_KEY_ZH}。\n  {_login_command()}",
            f"No active credentials. Log in to SoMark or set SOMARK_API_KEY.\n  {_login_command()}",
        ))
    if session:
        at = time.strftime("%Y-%m-%d %H:%M", time.localtime(session["configured_at"]))
        print(
            _tr(
                f"应用授权：项目 {session['project_name']}（{session['project_id']}），配置于 {at}，{state(use == 'session')}",
                f"Application authorization: project {session['project_name']} ({session['project_id']}), "
                f"configured at {at}, {state(use == 'session')}",
            )
        )
    if key:
        print(
            _tr(
                f"API Key：{_mask(key)}，来自环境变量，{state(use == 'api_key')}",
                f"API key: {_mask(key)}, from the environment, {state(use == 'api_key')}",
            )
        )
    return use != "none"


def _usage_filters(project_id: str | None, start_date: str | None, end_date: str | None) -> dict[str, str]:
    filters = {"project_id": project_id, "start_date": start_date, "end_date": end_date}
    filters = {name: value.strip() for name, value in filters.items() if value and value.strip()}
    for name in ("start_date", "end_date"):
        value = filters.get(name)
        if value is None:
            continue
        try:
            valid = datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") == value
        except ValueError:
            valid = False
        if not valid:
            option = "--start-date" if name == "start_date" else "--end-date"
            raise AuthError(_tr(
                f"{option} 日期无效。请按 YYYY-MM-DD 格式输入有效日期，例如 2026-01-31。",
                f"Invalid {option}. Enter a valid date in YYYY-MM-DD format, such as 2026-01-31.",
            ))
    if filters.get("start_date", "") > filters.get("end_date", "9999"):
        raise AuthError(_tr("开始日期不能晚于结束日期", "The start date cannot be after the end date."))
    return filters


def usage(
    project_id: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    output: str = "text",
    base_url: str | None = None,
) -> None:
    """Remaining pages of the account, and the pages each project used. Filters apply to the latter only."""
    filters = _usage_filters(project_id, start_date, end_date)

    def build_body(credential: dict[str, str]) -> tuple[bytes, str]:
        return urlencode({**credential, **filters}).encode("utf-8"), "application/x-www-form-urlencoded"

    connection = connect(base_url)
    if connection.tier == "oxr":
        raise AuthError(_tr(
            "当前服务模式（oxr）不支持用量查询。如需查询官方 API 用量，请先登录。",
            "Free OXR (oxr) does not support usage queries. Log in to view official API usage.",
        ))
    try:
        payload = _json(connection.request("/usage", build_body, AUTH_TIMEOUT))
    except urllib.error.HTTPError as exc:
        raise _failure(exc.code, exc.read().decode("utf-8", "replace")) from None
    except urllib.error.URLError as exc:
        raise TemporaryError(_tr(f"无法连接 SoMark，请检查网络连接后重试。原因：{exc.reason}", f"Could not reach SoMark: {exc.reason}")) from None
    data = _data(payload)
    if data is None:
        message = _message(payload) or _tr("用量查询响应异常，请稍后重试", "Unexpected usage response. Try again later")
        code = payload.get("code") if isinstance(payload, dict) else None
        raise AuthError(f"{message} (code {code})" if code else message)
    if output == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    def pages(value: Any) -> str:
        return f"{value:,}" if isinstance(value, int) else "-"

    for label, name in (
        (_tr("剩余付费页数", "Paid Pages Remaining"), "remaining_paid_pages"),
        (_tr("今日剩余免费页数", "Free Pages Remaining Today"), "remaining_free_pages_today"),
        (_tr("本月剩余免费页数", "Free Pages Remaining This Month"), "remaining_free_pages_this_month"),
        (_tr("每日免费页数上限", "Daily Free Limit"), "daily_free_limit"),
        (_tr("每月免费页数上限", "Monthly Free Limit"), "monthly_free_limit"),
    ):
        if data.get(name) is not None:
            print(f"{label}{_tr('：', ': ')}{pages(data[name])}")
    if data.get("dashboard_url"):
        print(_tr(f"工作台：{data['dashboard_url']}", f"Dashboard: {data['dashboard_url']}"))
    print(_tr("余额按账户汇总，不受项目和日期筛选条件影响。", "Project and date filters do not affect account balances."))
    block = data.get("usage")
    if not isinstance(block, dict):
        return
    window = block.get("range") if isinstance(block.get("range"), dict) else {}
    start = window.get("start_date")
    end = window.get("end_date") or _tr("今天", "today")
    if start:
        print(_tr(f"统计范围：{start} 至 {end}", f"Usage: {start} to {end}"))
    else:
        print(_tr(f"统计范围：截至{end}的全部记录", f"Usage: all records through {end}"))
    total = pages(block.get("consumed_total_pages", block.get("total_pages")))
    print(_tr(f"已用页数：{total}", f"Used Pages: {total}"))
    for item in block.get("projects") or []:
        if not isinstance(item, dict):
            continue
        number = item.get("project_id")
        label = item.get("project_name") or (_tr("已删除或未归属", "Deleted or unassigned") if number is None else "")
        print(f"{'-' if number is None else number}  {label}  {pages(item.get('consumed_pages', item.get('total_pages')))}")


def use(mode: str | None = None, url: str | None = None) -> None:
    """Choose the tier, like `somark use`. Without a tier, show the current one.

    Switching keeps one address: the old address and the login are dropped, and existing credential and address
    environment values stop counting until they are changed. Nothing is dropped when the new address is refused.
    """
    configured, _ = _configured_base_url()
    current = _tier_of(configured)
    if mode is None:
        print(f"active_mode={current}")
        print(f"base_url={configured or '(not set)'}")
        return
    if url is not None and mode != "private":
        raise AuthError(_tr("--url 仅适用于私有化部署。请使用 use private --url 指定地址。", "Use --url only with use private to specify a private deployment URL."))
    target = ""
    if mode == "private":
        target = (url or "").strip().rstrip("/") or (configured if current == "private" else "")
        if not target:
            raise AuthError(
                _tr(
                    "请提供私有化部署地址，例如 python somark_auth.py use private --url https://your-host/api/v1",
                    "Specify the deployment URL, for example python somark_auth.py use private --url https://your-host/api/v1",
                )
            )
        problem = _private_url_problem(target)
        if problem:
            raise AuthError(problem)
        if _tier_of(target) != "private":
            raise AuthError(
                _tr(
                    "该地址已用于登录或访问 SoMark 官方 API。请提供独立的私有化部署地址，"
                    "或运行以下命令使用官方 API。\n  python somark_auth.py use api",
                    "This URL is used for sign-in or the official SoMark API. Provide a separate private deployment URL "
                    "or run the following command to use the official API.\n  python somark_auth.py use api",
                )
            )
    if mode == current and (mode != "private" or target == configured):
        if mode == "api" and _choose()[0] == "none":
            raise LoginRequired(
                _tr(
                    f"请运行以下命令登录 SoMark，或{_API_KEY_ZH}。\n  {_login_command()}",
                    f"Log in to use the official API, or set SOMARK_API_KEY.\n  {_login_command()}",
                )
            )
        print(_tr(f"当前服务模式为 {mode}。", f"Already using {mode}"))
        print(f"active_mode={mode}")
        return

    oxr = _active_oxr_url()  # The login's site picks the free tier's site: read it before the login goes.
    _hold_env()
    _drop_login()
    _set_base_url(oxr if mode == "oxr" else target or None)
    if mode == "api":
        _warn_held_env()
        raise LoginRequired(
            _tr(
                f"已切换至 SoMark 官方 API，原登录信息已清除。请重新登录：\n  {_login_command()}",
                f"Switched to the official API and cleared the previous login. Log in again:\n  {_login_command()}",
            )
        )
    print(_tr(f"已切换至 {mode} 模式。", f"Switched to {mode}"))
    print(f"active_mode={mode}")
    for line in _tier_lines(mode, *_configured_base_url())[1]:
        print(line)
    _warn_held_env()


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError):
            stream.reconfigure(errors="replace")  # A project name may not fit the console's encoding.

    parser = argparse.ArgumentParser(
        prog="somark_auth.py", description=_tr("管理 SoMark 登录、服务模式和用量", "Manage SoMark access, service mode and usage")
    )
    commands = parser.add_subparsers(dest="command", required=True)
    login_parser = commands.add_parser("login", help=_tr("在浏览器中登录并授权本机", "Authorize this device in your browser"))
    login_parser.add_argument(
        "--region", choices=tuple(SITE_ORIGINS),
        help=_tr("cn 对应 somark.cn，global 对应 somark.ai。默认按系统语言选择",
                 "Use cn for somark.cn or global for somark.ai. Defaults to the system language."),
    )
    login_parser.add_argument(
        "--no-open", action="store_true",
        help=_tr("显示授权链接和验证码，不自动打开浏览器", "Show the link and code without opening a browser"),
    )
    login_parser.add_argument(
        "--device-label", help=_tr("授权列表中的设备名称，默认为本机名称", "Device label in the authorization list. Defaults to the device name."),
    )
    status_parser = commands.add_parser(
        "status", help=_tr("查看当前服务模式和凭据状态", "Show the active service mode and credential status")
    )
    commands.add_parser(
        "logout", help=_tr("撤销应用授权并清除本机保存的服务地址", "Revoke the session and clear the saved service URL")
    )
    usage_parser = commands.add_parser("usage", help=_tr("查看账户剩余页数和项目用量", "Show account balances and project usage"))
    for command in (status_parser, usage_parser):
        command.add_argument("--output", choices=["text", "json"], default="text", help=_tr("输出格式，默认为 text", "Output format (default: text)"))
    usage_parser.add_argument("--project-id", help=_tr("仅统计指定项目的用量", "Filter usage by project ID"))
    usage_parser.add_argument("--start-date", help=_tr("开始日期（YYYY-MM-DD），默认不限", "Start date (YYYY-MM-DD), default: all history"))
    usage_parser.add_argument("--end-date", help=_tr("结束日期（YYYY-MM-DD），默认为今天", "End date (YYYY-MM-DD), default: today"))
    usage_parser.add_argument("--base-url", help=_tr("API Key 所属区域的 API 地址", "API URL for the region of your API key"))
    use_parser = commands.add_parser(
        "use", help=_tr("查看或切换服务模式", "Show or switch the current service mode"),
        description=_tr("不指定模式时显示当前配置。切换服务会清除登录信息和原服务地址。",
                        "Omit the mode to show the current configuration. Switching clears the session and previous URL."),
    )
    use_parser.add_argument(
        "mode", nargs="?", choices=["api", "oxr", "private"],
        help=_tr("api 官方 API（默认），oxr 免费服务，private 私有化部署",
                 "api (official, default), oxr (free) or private (self-hosted)"),
    )
    use_parser.add_argument(
        "--url", help=_tr("私有化部署地址，例如 https://your-host/api/v1", "Private deployment URL, such as https://your-host/api/v1")
    )
    args = parser.parse_args(argv)

    try:
        if args.command == "login":
            login(args.region, not args.no_open, args.device_label)
        elif args.command == "use":
            use(args.mode, args.url)
        elif args.command == "usage":
            usage(args.project_id, args.start_date, args.end_date, args.output, args.base_url)
        elif args.command == "logout":
            logout()
        else:
            return 0 if status(args.output) else 1
    except (AuthError, TemporaryError) as exc:
        _print_error(_tr(f"错误：{exc}", f"Error: {exc}"))
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
