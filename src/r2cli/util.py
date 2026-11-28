"""Small helpers shared across r2-cli (encoding, sizes, times, hashing)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

# RFC 3986 unreserved characters: everything else must be percent-encoded.
UNRESERVED = "-_.~"

# 5 GiB: largest object accepted by a single PutObject.
SINGLE_PUT_LIMIT = 5 * 1024 ** 3
MIN_PART_SIZE = 5 * 1024 ** 2          # 5 MiB
MAX_PART_SIZE = 5 * 1024 ** 3          # 5 GiB
MAX_PARTS = 10_000


def uri_encode(value: str, safe: str = UNRESERVED) -> str:
    """Percent-encode a string for SigV4. '/' is encoded unless listed in safe."""
    return urllib.parse.quote(value, safe=safe, encoding="utf-8", errors="strict")


def encode_object_key(key: str) -> str:
    """Encode an object key for a URL path, keeping '/' as a plain character."""
    return uri_encode(key, safe="/" + UNRESERVED)


def encode_copy_source(bucket: str, key: str) -> str:
    """x-amz-copy-source value: /bucket/key, slash kept, everything else encoded."""
    return "/" + encode_object_key(bucket) + "/" + encode_object_key(key)


def human_bytes(n: float | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(n) < 1024.0 or unit == "PiB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} PiB"


_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*$")
_SIZE_UNITS = {
    "": 1, "b": 1, "k": 1024, "kb": 1024, "kib": 1024,
    "m": 1024 ** 2, "mb": 1024 ** 2, "mib": 1024 ** 2,
    "g": 1024 ** 3, "gb": 1024 ** 3, "gib": 1024 ** 3,
    "t": 1024 ** 4, "tb": 1024 ** 4, "tib": 1024 ** 4,
}


def parse_size(text: str) -> int:
    m = _SIZE_RE.match(str(text))
    if not m:
        raise ValueError(f"bad size: {text!r}")
    value, unit = m.group(1), m.group(2).lower()
    if unit not in _SIZE_UNITS:
        raise ValueError(f"bad size unit: {unit!r}")
    return int(float(value) * _SIZE_UNITS[unit])


_DURATION_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([smhd])", re.IGNORECASE)


def parse_duration(text: str) -> float:
    """Parse '30s', '5m', '2h', '1d', or a bare number of seconds."""
    text = str(text).strip()
    if not text:
        raise ValueError("empty duration")
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        return float(text)
    total = 0.0
    pos = 0
    for m in _DURATION_RE.finditer(text):
        if m.start() != pos:
            raise ValueError(f"bad duration: {text!r}")
        value = float(m.group(1))
        unit = m.group(2).lower()
        total += value * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        pos = m.end()
    if pos != len(text):
        raise ValueError(f"bad duration: {text!r}")
    return total


def human_duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = float(seconds)
    if seconds < 1:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    m, s = divmod(round(seconds), 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m{s:02d}s"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


EMPTY_SHA256 = sha256_hex(b"")


def md5_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.md5(data).digest()).decode("ascii")


def hash_file(path: str, chunk_size: int = 8 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def utc_now() -> datetime:
    return datetime.now(UTC)


def amz_date(dt: datetime | None = None) -> str:
    dt = dt or utc_now()
    return dt.strftime("%Y%m%dT%H%M%SZ")


def iso_time(dt: datetime | None = None) -> str:
    dt = dt or utc_now()
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def parse_http_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def format_time(dt: datetime | None) -> str:
    if dt is None:
        return "-"
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def mask_secret(value: str | None) -> str:
    if not value:
        return "(unset)"
    if len(value) <= 8:
        return "*" * len(value)
    return value[:4] + "*" * (len(value) - 8) + value[-4:]


def ensure_dir(path: str) -> None:
    if path:
        os.makedirs(path, exist_ok=True)


def read_json_file(path: str) -> dict:
    # Credentials written by Windows tools often carry a UTF-8 BOM.
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def atomic_write_json(path: str, obj: dict) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    ensure_dir(directory)
    fd, tmp = tempfile.mkstemp(prefix=".r2cli-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_bytes(path: str, data: bytes) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    ensure_dir(directory)
    fd, tmp = tempfile.mkstemp(prefix=".r2cli-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


CONTENT_TYPES = {
    ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8",
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".js": "application/javascript",
    ".json": "application/json", ".xml": "application/xml", ".yaml": "application/yaml",
    ".yml": "application/yaml", ".csv": "text/csv; charset=utf-8",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
    ".ico": "image/x-icon", ".pdf": "application/pdf", ".zip": "application/zip",
    ".gz": "application/gzip", ".tar": "application/x-tar", ".7z": "application/x-7z-compressed",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
}


def content_type_for(path: str) -> str:
    _, ext = os.path.splitext(path)
    return CONTENT_TYPES.get(ext.lower(), "application/octet-stream")


def is_tty(stream=None) -> bool:
    stream = stream or os.sys.stderr
    try:
        return bool(stream.isatty())
    except Exception:
        return False
