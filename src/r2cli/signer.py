"""AWS Signature Version 4 for the Cloudflare R2 S3 endpoint.

R2 rules that this module enforces (see DESIGN.md §5):
  * region is always ``auto`` for signing, regardless of GetBucketLocation;
  * signing headers are a fixed minimal set -- content-length and user-agent are
    never signed;
  * payload hash is always sent as x-amz-content-sha256.
"""

from __future__ import annotations

import hashlib
import hmac
import urllib.parse
from dataclasses import dataclass
from datetime import datetime

from .util import amz_date as _amz_date
from .util import uri_encode

ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
DEFAULT_REGION = "auto"
SERVICE = "s3"


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    session_token: str | None = None

    def __repr__(self) -> str:  # never leak secrets through repr/logs
        return f"Credentials(access_key={self.access_key[:4]}..., token={'yes' if self.session_token else 'no'})"


def _norm_header_value(value: str) -> str:
    """SigV4 header values are trimmed and inner whitespace runs collapsed."""
    return " ".join(str(value).strip().split())


def canonical_query_string(query: list[tuple[str, object]] | None) -> str:
    """Encode and sort query pairs. A None value becomes an empty value (k=)."""
    encoded = []
    for key, value in (query or []):
        ek = uri_encode(str(key))
        ev = "" if value is None else uri_encode(str(value))
        encoded.append((ek, ev))
    encoded.sort()
    return "&".join(f"{k}={v}" for k, v in encoded)


def canonical_headers(headers: dict[str, str]) -> tuple[str, str]:
    items = {k.lower(): _norm_header_value(v) for k, v in headers.items()}
    names = sorted(items)
    block = "".join(f"{name}:{items[name]}\n" for name in names)
    return block, ";".join(names)


def canonical_request(
    method: str,
    uri: str,
    query: list[tuple[str, object]] | None,
    headers: dict[str, str],
    payload_hash: str,
) -> str:
    header_block, signed = canonical_headers(headers)
    return "\n".join(
        [method.upper(), uri, canonical_query_string(query), header_block, signed, payload_hash]
    )


def string_to_sign(amzdt: str, creq: str, region: str = DEFAULT_REGION, service: str = SERVICE) -> str:
    scope = f"{amzdt[:8]}/{region}/{service}/aws4_request"
    return "\n".join([ALGORITHM, amzdt, scope, hashlib.sha256(creq.encode("utf-8")).hexdigest()])


def signing_key(secret_key: str, date: str, region: str = DEFAULT_REGION, service: str = SERVICE) -> bytes:
    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k = _hmac(("AWS4" + secret_key).encode("utf-8"), date)
    k = _hmac(k, region)
    k = _hmac(k, service)
    return _hmac(k, "aws4_request")


def signature(creds: Credentials, amzdt: str, sts: str, region: str) -> str:
    key = signing_key(creds.secret_key, amzdt[:8], region)
    return hmac.new(key, sts.encode("utf-8"), hashlib.sha256).hexdigest()


def authorization(
    creds: Credentials,
    method: str,
    uri: str,
    query: list[tuple[str, object]] | None,
    headers: dict[str, str],
    payload_hash: str,
    amzdt: str | None = None,
    region: str = DEFAULT_REGION,
) -> tuple[str, str]:
    """Return (Authorization header value, amz date used) for one request."""
    amzdt = amzdt or _amz_date()
    signed_headers = {k: v for k, v in headers.items()}
    signed_headers.setdefault("host", "")
    signed_headers.setdefault("x-amz-date", amzdt)
    signed_headers.setdefault("x-amz-content-sha256", payload_hash)
    if creds.session_token:
        signed_headers["x-amz-security-token"] = creds.session_token

    creq = canonical_request(method, uri, query, signed_headers, payload_hash)
    sts = string_to_sign(amzdt, creq, region)
    sig = signature(creds, amzdt, sts, region)
    _, signed_names = canonical_headers(signed_headers)
    scope = f"{amzdt[:8]}/{region}/{SERVICE}/aws4_request"
    header = (
        f"{ALGORITHM} Credential={creds.access_key}/{scope}, "
        f"SignedHeaders={signed_names}, Signature={sig}"
    )
    return header, amzdt


def presign(
    creds: Credentials,
    method: str,
    scheme: str,
    netloc: str,
    uri: str,
    query: list[tuple[str, object]] | None = None,
    *,
    expires: int = 3600,
    now: datetime | None = None,
    region: str = DEFAULT_REGION,
) -> str:
    """Build a presigned URL. Only the host header is signed, as clients expect."""
    if not 1 <= expires <= 604800:
        raise ValueError("presign expiry must be between 1 and 604800 seconds (7 days)")
    amzdt = _amz_date(now)
    pairs: list[tuple[str, object]] = list(query or [])
    pairs += [
        ("X-Amz-Algorithm", ALGORITHM),
        ("X-Amz-Credential", f"{creds.access_key}/{amzdt[:8]}/{region}/{SERVICE}/aws4_request"),
        ("X-Amz-Date", amzdt),
        ("X-Amz-Expires", str(expires)),
        ("X-Amz-SignedHeaders", "host"),
    ]
    if creds.session_token:
        pairs.append(("X-Amz-Security-Token", creds.session_token))
    creq = canonical_request(method, uri, pairs, {"host": netloc}, UNSIGNED_PAYLOAD)
    sts = string_to_sign(amzdt, creq, region)
    sig = signature(creds, amzdt, sts, region)
    qs = canonical_query_string(pairs) + "&X-Amz-Signature=" + sig
    return f"{scheme}://{netloc}{uri}?{qs}"


def split_url(url: str) -> tuple[str, str, str, list[tuple[str, str]]]:
    """Split a URL into (scheme, netloc, path, query pairs)."""
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    return parts.scheme, parts.netloc, parts.path or "/", query
