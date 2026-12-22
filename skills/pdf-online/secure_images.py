"""Bounded image downloads for pdf-online. Never forward platform or parser credentials."""

from __future__ import annotations

import http.client
import ipaddress
from pathlib import Path
import re
import socket
import tempfile
from urllib.parse import urlsplit


# Free-tier images are served by a single HTTPS redirect to the same object.
_OXR_HOSTS = {"free-oxr.somark.cn", "free-oxr.somark.ai"}
_OXR_FILE = re.compile(r"/api/v1/files/([0-9a-f]{32})/([0-9a-f]{64}\.[a-z0-9]{2,5})")
_OXR_STORAGE = "oxr-free-1256717709.cos.ap-shanghai.myqcloud.com"
_PROXY_RANGE = ipaddress.ip_network("198.18.0.0/15")


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    # Some local DNS proxies synthesize addresses in this benchmarking range.
    # This exception is restricted to the two verified legs of an OXR file fetch.
    oxr_file = False

    def connect(self) -> None:
        # Check the whole answer, then connect to the checked sockaddr directly.
        # Resolve only once; keep the original hostname for TLS and the Host header.
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        if not addresses:
            raise ValueError("image host has no addresses")
        for _, _, _, _, sockaddr in addresses:
            ip = ipaddress.ip_address(sockaddr[0])
            if isinstance(ip, ipaddress.IPv6Address):
                if ip.is_site_local or ip.sixtofour or ip.teredo:
                    raise ValueError("image host uses a local or tunneled address")
                ip = ip.ipv4_mapped or ip
            if self.oxr_file and ip in _PROXY_RANGE:
                continue
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise ValueError("image host has a non-public address")

        for family, kind, proto, _, sockaddr in addresses:
            with socket.socket(family, kind, proto) as raw:
                raw.settimeout(self.timeout)
                try:
                    raw.connect(sockaddr)
                except OSError:
                    continue
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
        raise OSError("image host is unreachable")


def _image_suffix(data: bytes, media_type: str) -> str:
    # URL extensions and Content-Type alone are untrusted. Never accept SVG/HTML.
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = "png"
    elif data.startswith(b"\xff\xd8\xff"):
        kind = "jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        kind = "gif"
    elif data.startswith(b"BM") and len(data) >= 54:
        kind = "bmp"
    elif data.startswith((b"II*\x00", b"MM\x00*")):
        kind = "tiff"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        kind = "webp"
    elif data[4:12] in (b"ftypheic", b"ftypheix"):
        kind = "heic"
    else:
        raise ValueError("unsupported image signature")
    if media_type not in ("", "application/octet-stream", "binary/octet-stream", "image/" + kind):
        raise ValueError("unexpected image content type")
    return ".jpg" if kind == "jpeg" else "." + kind


def _stage_image(data: bytes, destination_dir: Path, media_type: str = "") -> Path:
    suffix = _image_suffix(data, media_type)
    destination_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination_dir, suffix=suffix, delete=False) as out:
        out.write(data)
        return Path(out.name)


def stage_local_image(path: Path, destination_dir: Path, max_bytes: int) -> Path:
    """Copy only a size-checked image from a caller-approved local asset directory."""
    with path.open("rb") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("local image exceeds size limit")
    return _stage_image(data, destination_dir)


def image_target(reference: str) -> tuple[str, str]:
    """Validate the URL before handing off an image. Local fetches also check resolved IPs."""
    if "\\" in reference or any(ord(ch) < 33 or ord(ch) == 127 for ch in reference):
        raise ValueError("invalid image URL")
    try:
        parsed = urlsplit(reference)
        port = parsed.port
    except ValueError:
        raise ValueError("invalid image URL") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or port not in (None, 443)
        or "%" in parsed.netloc
    ):
        raise ValueError("image must use HTTPS on port 443 without credentials")
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    return parsed.hostname, target


def download_remote_image(
    reference: str,
    destination_dir: Path,
    *,
    timeout: float = 30.0,
    max_bytes: int = 50 * 1024 * 1024,
) -> Path:
    """Fetch a direct public image or follow the official OXR file-to-storage mapping once."""
    host, target = image_target(reference)
    match = _OXR_FILE.fullmatch(target) if host in _OXR_HOSTS else None
    return _fetch(host, target, destination_dir, timeout, max_bytes, match, from_storage=False)


def _fetch(
    host: str, target: str, destination_dir: Path, timeout: float, max_bytes: int,
    oxr_file: re.Match[str] | None, *, from_storage: bool,
) -> Path:
    conn = _PublicHTTPSConnection(host, 443, timeout=timeout)
    conn.oxr_file = oxr_file is not None
    try:
        conn.request("GET", target, headers={"User-Agent": "SoMark-PDF-Online/1"})
        with conn.getresponse() as response:
            if response.status == 307 and oxr_file and not from_storage:
                storage, path = image_target(response.getheader("Location", ""))
                task, filename = oxr_file.groups()
                if storage != _OXR_STORAGE or path.partition("?")[0] != f"/oxr-free/v1/{task}/assets/{filename}":
                    raise ValueError("unexpected image destination")
                return _fetch(storage, path, destination_dir, timeout, max_bytes, oxr_file, from_storage=True)
            if response.status != 200:
                raise ValueError("image request failed or redirected")
            declared = response.getheader("Content-Length")
            if declared is not None and not 0 < int(declared) <= max_bytes:
                raise ValueError("invalid or excessive image length")
            media_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes or (declared is not None and len(data) != int(declared)):
                raise ValueError("oversized or incomplete image")
    except (http.client.HTTPException, OSError, ValueError):
        # Protocol exceptions can include signed request URLs or response fragments.
        raise ValueError("image request failed") from None
    finally:
        conn.close()
    return _stage_image(data, destination_dir, media_type)
