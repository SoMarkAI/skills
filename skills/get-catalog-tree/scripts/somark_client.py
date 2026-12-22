"""Minimal standard-library client for SoMark asynchronous document parsing."""

from __future__ import annotations

import json
import mimetypes
import time
import urllib.error
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

import somark_auth


MAX_FILE_BYTES = 200 * 1024 * 1024

DEFAULT_ELEMENT_FORMATS = {
    "image": "url",
    "formula": "latex",
    "table": "html",
    "cs": "image",
}

DEFAULT_FEATURE_CONFIG = {
    "enable_text_cross_page": False,
    "enable_table_cross_page": False,
    "enable_title_level_recognition": True,
    "enable_inline_image": False,
    "enable_table_image": False,
    "enable_image_understanding": False,
    "keep_header_footer": False,
}


class SoMarkError(RuntimeError):
    """Raised when SoMark cannot submit or complete a parse request."""


class SoMarkTransientError(SoMarkError):
    """Raised for a temporary network or server error that polling may retry."""


class SoMarkLoginRequired(SoMarkError):
    """Raised when the user has to log in to SoMark first."""


def _escape_disposition(value: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError("multipart field values cannot contain line breaks")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _encode_multipart(
    fields: list[tuple[str, str]], file_field: str, file_path: Path
) -> tuple[bytes, str]:
    boundary = f"----somark-outline-{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for name, value in fields:
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                (
                    "Content-Disposition: form-data; "
                    f'name="{_escape_disposition(name)}"\r\n\r\n'
                ).encode("utf-8"),
                value.encode("utf-8"),
                b"\r\n",
            ]
        )

    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    chunks.extend(
        [
            f"--{boundary}\r\n".encode("ascii"),
            (
                "Content-Disposition: form-data; "
                f'name="{_escape_disposition(file_field)}"; '
                f'filename="{_escape_disposition(file_path.name)}"\r\n'
            ).encode("utf-8"),
            f"Content-Type: {mime_type}\r\n\r\n".encode("ascii"),
            file_path.read_bytes(),
            b"\r\n",
            f"--{boundary}--\r\n".encode("ascii"),
        ]
    )
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _decode_json(raw: bytes, context: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SoMarkError(f"{context} returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SoMarkError(f"{context} returned a non-object JSON response")
    return payload


def _request_json(
    somark: somark_auth.Connection,
    path: str,
    build_body: Callable[[dict[str, str]], tuple[bytes, str]],
    timeout: float,
) -> dict[str, Any]:
    try:
        raw = somark.request(path, build_body, timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        transient = exc.code == 429 or exc.code >= 500
        error_type = SoMarkTransientError if transient else SoMarkError
        raise error_type(f"HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise SoMarkTransientError(f"network request failed: {exc.reason}") from exc
    except somark_auth.TemporaryError as exc:
        raise SoMarkTransientError(str(exc)) from exc
    except somark_auth.LoginRequired as exc:
        raise SoMarkLoginRequired(str(exc)) from exc
    except somark_auth.AuthError as exc:
        raise SoMarkError(str(exc)) from exc
    return _decode_json(raw, "SoMark")


def _check_api_error(payload: dict[str, Any], context: str) -> None:
    code = payload.get("code")
    if code not in (None, 0, "0"):
        message = payload.get("message") or payload.get("msg") or payload
        raise SoMarkError(f"{context} failed with code {code}: {message}")


def submit_parse(
    file_path: Path,
    somark: somark_auth.Connection,
    request_timeout: float = 120.0,
) -> str:
    if not file_path.is_file():
        raise FileNotFoundError(f"file not found: {file_path}")
    if file_path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("file exceeds SoMark's 200 MB limit")
    try:
        somark.check_upload(file_path)
    except somark_auth.UploadRefused as exc:
        raise SoMarkError(str(exc)) from exc

    fields = [
        ("output_formats", "json"),
        ("element_formats", json.dumps(DEFAULT_ELEMENT_FORMATS, ensure_ascii=False)),
        ("feature_config", json.dumps(DEFAULT_FEATURE_CONFIG, ensure_ascii=False)),
    ]

    def build_body(credential: dict[str, str]) -> tuple[bytes, str]:
        return _encode_multipart([*credential.items(), *fields], "file", file_path)

    payload = _request_json(somark, "/parse/async", build_body, request_timeout)
    _check_api_error(payload, "parse submission")
    data = payload.get("data")
    task_id = data.get("task_id") if isinstance(data, dict) else None
    if not isinstance(task_id, str) or not task_id:
        raise SoMarkError(f"parse submission did not return task_id: {payload}")
    return task_id


def poll_parse(
    task_id: str,
    somark: somark_auth.Connection,
    poll_interval: float = 2.0,
    overall_timeout: float = 1800.0,
    request_timeout: float = 120.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + overall_timeout
    last_error: str | None = None

    def build_body(credential: dict[str, str]) -> tuple[bytes, str]:
        form = urllib.parse.urlencode({**credential, "task_id": task_id})
        return form.encode("utf-8"), "application/x-www-form-urlencoded"

    while time.monotonic() < deadline:
        time.sleep(max(0.1, poll_interval))
        try:
            payload = _request_json(somark, "/parse/async_check", build_body, request_timeout)
        except SoMarkTransientError as exc:
            last_error = str(exc)
            continue
        _check_api_error(payload, "parse polling")

        data = payload.get("data")
        status = str(data.get("status", "")).upper() if isinstance(data, dict) else ""
        if status == "SUCCESS":
            return payload
        if status in {"FAILED", "FAILURE", "ERROR"}:
            raise SoMarkError(f"SoMark parse failed: {data}")

    suffix = f"; last polling error: {last_error}" if last_error else ""
    raise SoMarkError(f"parse polling timed out for task_id={task_id}{suffix}")


def parse_document(
    file_path: Path,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    poll_interval: float = 2.0,
    overall_timeout: float = 1800.0,
) -> dict[str, Any]:
    try:
        somark = somark_auth.connect(base_url, api_key)
    except somark_auth.LoginRequired as exc:
        raise SoMarkLoginRequired(str(exc)) from exc
    except somark_auth.AuthError as exc:
        raise SoMarkError(str(exc)) from exc

    task_id = submit_parse(file_path, somark)
    return poll_parse(
        task_id,
        somark,
        poll_interval=poll_interval,
        overall_timeout=overall_timeout,
    )
