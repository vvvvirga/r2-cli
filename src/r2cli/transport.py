"""HTTP transport for the R2 S3 endpoint.

This is the only module that touches sockets. It owns every R2-specific request
invariant (DESIGN.md §5):

  * x-amz-content-sha256 is always sent;
  * bodyless requests never carry Content-Length;
  * content-length / user-agent are never signed;
  * short reads raise a retryable error instead of silently truncating;
  * connections are pooled (a cold TLS handshake to R2 can cost seconds);
  * proxy is configurable ("env" / explicit / none) so a broken Clash-style
    proxy can be bypassed with --no-proxy.
"""

from __future__ import annotations

import http.client
import os
import random
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass

from . import USER_AGENT, signer
from .errors import ConfigError, R2Error
from .util import EMPTY_SHA256, amz_date, sha256_hex

RETRY_STATUS = {429, 500, 502, 503, 504}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
CHUNK = 1024 * 1024


class _Retryable(Exception):
    """Internal marker for a failure worth retrying at the request level."""


@dataclass(frozen=True)
class Endpoint:
    scheme: str
    host: str
    port: int | None

    @classmethod
    def parse(cls, url: str) -> Endpoint:
        if "://" not in url:
            url = "https://" + url
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise ConfigError(f"endpoint must be http(s)://..., got {url!r}")
        host = parts.hostname
        if not host:
            raise ConfigError(f"endpoint has no host: {url!r}")
        return cls(parts.scheme, host, parts.port)

    @property
    def default_port(self) -> int:
        return 443 if self.scheme == "https" else 80

    @property
    def host_header(self) -> str:
        port = self.port if self.port is not None else self.default_port
        if port == self.default_port:
            return self.host
        return f"{self.host}:{port}"

    @property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.host_header}"

    @property
    def netloc(self) -> str:
        return self.host_header


@dataclass(frozen=True)
class Proxy:
    host: str
    port: int | None
    scheme: str = "http"
    username: str | None = None
    password: str | None = None

    @classmethod
    def parse(cls, url: str) -> Proxy:
        if "://" not in url:
            url = "http://" + url
        parts = urllib.parse.urlsplit(url)
        return cls(parts.hostname or "", parts.port, parts.scheme,
                   parts.username, parts.password)

    def authorization(self) -> str | None:
        if not self.username:
            return None
        import base64
        raw = f"{self.username}:{self.password or ''}".encode()
        return "Basic " + base64.b64encode(raw).decode("ascii")


def _no_proxy_match(host: str, value: str | None) -> bool:
    if not value:
        return False
    host = host.lower()
    for raw in value.replace(";", ",").split(","):
        pat = raw.strip().lower()
        if not pat:
            continue
        if pat == "*":
            return True
        pat = pat.split(":")[0]
        pat = pat.removeprefix(".")
        if host == pat or host.endswith("." + pat):
            return True
    return False


def resolve_proxy(setting: str | None, host: str) -> Proxy | None:
    """setting: 'env' (default), None/'none' (never), or an explicit proxy URL."""
    if host.lower() in LOOPBACK_HOSTS:
        return None
    if setting is None or str(setting).lower() in ("none", "off", "direct", ""):
        return None
    if str(setting).lower() == "env":
        if _no_proxy_match(host, os.environ.get("NO_PROXY") or os.environ.get("no_proxy")):
            return None
        for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            value = os.environ.get(var)
            if value:
                return Proxy.parse(value)
        return None
    return Proxy.parse(str(setting))


class Response:
    """A response whose body can be streamed, then returned to the connection pool."""

    def __init__(self, transport: Transport, conn, raw, method: str):
        self._transport = transport
        self._conn = conn
        self._resp = raw
        self.method = method
        self.status = raw.status
        self.reason = raw.reason
        self.headers = {k.lower(): v for k, v in raw.getheaders()}
        self.request_id = (
            self.headers.get("x-amz-request-id") or self.headers.get("x-amz-id-2")
        )
        self._done = False

    @property
    def content_length(self) -> int | None:
        value = self.headers.get("content-length")
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    @property
    def body_length(self) -> int | None:
        """Body bytes following this response. HEAD advertises the object size
        in Content-Length but sends no body at all."""
        if self.method.upper() == "HEAD":
            return 0
        return self.content_length

    def header(self, name: str, default=None):
        return self.headers.get(name.lower(), default)

    def _finish(self) -> None:
        if self._done:
            return
        self._done = True
        try:
            closed = self._resp.isclosed()
        except Exception:
            closed = False
        if closed:
            self._transport._release(self._conn)
        else:
            self._transport._discard(self._conn)

    def _abort(self) -> None:
        if self._done:
            return
        self._done = True
        try:
            self._resp.close()
        except Exception:
            pass
        self._transport._discard(self._conn)

    def iter_chunks(self, chunk_size: int = CHUNK):
        expected = self.body_length
        remaining = expected
        try:
            while True:
                want = chunk_size if remaining is None else min(chunk_size, remaining)
                if want <= 0:
                    break
                data = self._resp.read(want)
                if not data:
                    break
                if remaining is not None:
                    remaining -= len(data)
                yield data
                if remaining == 0:
                    break
        except (OSError, http.client.HTTPException) as exc:
            self._abort()
            raise R2Error(f"read failed mid-body: {exc}", code="IncompleteBody",
                          retryable=True) from exc
        if remaining not in (None, 0):
            self._abort()
            raise R2Error(
                f"short read: {expected - remaining} of {expected} bytes received",
                code="IncompleteBody", retryable=True,
            )
        self._finish()

    def read(self) -> bytes:
        return b"".join(self.iter_chunks())

    def read_text(self, encoding: str = "utf-8") -> str:
        return self.read().decode(encoding, errors="replace")

    def drain(self) -> None:
        for _ in self.iter_chunks():
            pass

    def close(self) -> None:
        if not self._done:
            self._abort()


class _Pool:
    def __init__(self) -> None:
        self._idle: list = []
        self._lock = threading.Lock()
        self._max = 8

    def acquire(self) -> object | None:
        with self._lock:
            if self._idle:
                return self._idle.pop()
        return None

    def release(self, conn) -> None:
        if conn is None:
            return
        with self._lock:
            if len(self._idle) < self._max:
                self._idle.append(conn)
                return
        _close_quietly(conn)

    def clear(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            _close_quietly(conn)


def _close_quietly(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


class Transport:
    def __init__(
        self,
        endpoint: Endpoint,
        creds: signer.Credentials,
        *,
        region: str = signer.DEFAULT_REGION,
        timeout: float = 60.0,
        connect_timeout: float = 15.0,
        retries: int = 4,
        backoff_base: float = 0.5,
        max_backoff: float = 20.0,
        proxy: str | None = "env",
        verify_tls: bool = True,
        debug: bool = False,
    ):
        self.endpoint = endpoint
        self.creds = creds
        self.region = region
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.retries = max(0, int(retries))
        self.backoff_base = backoff_base
        self.max_backoff = max_backoff
        self.proxy = resolve_proxy(proxy, endpoint.host)
        self.verify_tls = verify_tls
        self.debug = debug
        self._pool = _Pool()
        self._ssl = self._build_ssl_context()

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        if self.endpoint.scheme != "https":
            return None
        ctx = ssl.create_default_context()
        if not self.verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        except (AttributeError, ValueError):
            pass
        opts = getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
        if opts:
            ctx.options |= opts
        return ctx

    def clone(self, **overrides) -> Transport:
        """Copy this transport (own connection pool, independent proxy/timeouts)."""
        proxy = overrides.pop("proxy", self.proxy)
        params = dict(
            region=self.region, timeout=self.timeout, connect_timeout=self.connect_timeout,
            retries=self.retries, backoff_base=self.backoff_base,
            max_backoff=self.max_backoff, verify_tls=self.verify_tls, proxy="none",
            debug=self.debug,
        )
        params.update(overrides)
        transport = Transport(self.endpoint, self.creds, **params)
        if proxy is None or isinstance(proxy, Proxy):
            transport.proxy = proxy
        else:
            transport.proxy = resolve_proxy(str(proxy), self.endpoint.host)
        return transport

    # ---------------------------------------------------------------- connections

    def _new_connection(self):
        ep = self.endpoint
        timeout = self.connect_timeout
        if ep.scheme == "https":
            if self.proxy is not None:
                conn = http.client.HTTPSConnection(
                    self.proxy.host, self.proxy.port or 8080,
                    timeout=timeout, context=self._ssl,
                )
                headers = {}
                auth = self.proxy.authorization()
                if auth:
                    headers["Proxy-Authorization"] = auth
                conn.set_tunnel(ep.host, ep.port or 443, headers=headers)
                return conn
            return http.client.HTTPSConnection(
                ep.host, ep.port, timeout=timeout, context=self._ssl
            )
        if self.proxy is not None:
            conn = http.client.HTTPConnection(
                self.proxy.host, self.proxy.port or 8080, timeout=timeout
            )
            conn._r2_absolute_uri = True  # type: ignore[attr-defined]
            return conn
        return http.client.HTTPConnection(ep.host, ep.port, timeout=timeout)

    def _acquire(self):
        conn = self._pool.acquire()
        if conn is None:
            conn = self._new_connection()
        return conn

    def _release(self, conn) -> None:
        self._pool.release(conn)

    def _discard(self, conn) -> None:
        _close_quietly(conn)

    def close(self) -> None:
        self._pool.clear()

    # ---------------------------------------------------------------- public API

    def request(
        self,
        method: str,
        path: str,
        query: list[tuple[str, object]] | None = None,
        headers: dict[str, str] | None = None,
        *,
        body: bytes | None = None,
        body_file=None,
        body_len: int | None = None,
        payload_hash: str | None = None,
        retryable: bool = True,
        timeout: float | None = None,
        progress=None,
    ) -> Response:
        """Send one signed request. Body may be bytes (replayable) or a seekable file.

        Returns a Response even for 4xx/5xx; callers inspect ``status``.
        """
        if body is not None and body_file is not None:
            raise ValueError("pass either body or body_file, not both")
        if body is None and body_file is None and payload_hash is None:
            payload_hash = EMPTY_SHA256
        if body is not None:
            payload_hash = payload_hash or sha256_hex(body)
            body_len = len(body)
        attempts = 1 + (self.retries if retryable else 0)
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                resp = self._attempt(
                    method, path, query, headers or {}, body, body_file, body_len,
                    payload_hash or EMPTY_SHA256, timeout, progress,
                )
            except _Retryable as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                self._sleep(attempt, None)
                continue
            except R2Error as exc:
                if exc.retryable and attempt < attempts:
                    last_error = exc
                    self._sleep(attempt, None)
                    continue
                raise
            if resp.status in RETRY_STATUS and retryable and attempt < attempts:
                retry_after = resp.header("retry-after")
                resp.close()
                self._sleep(attempt, retry_after)
                continue
            return resp

        raise R2Error(
            f"request failed after {attempts} attempt(s): {last_error}",
            code="RequestTimeout", retryable=True,
        )

    def _sleep(self, attempt: int, retry_after: str | None) -> None:
        delay = None
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                delay = None
        if delay is None:
            delay = min(self.max_backoff, self.backoff_base * (2 ** (attempt - 1)))
            delay *= 0.5 + random.random()
        time.sleep(delay)

    def _attempt(self, method, path, query, extra_headers, body, body_file, body_len,
                 payload_hash, timeout, progress) -> Response:
        conn = self._acquire()
        conn.timeout = timeout if timeout is not None else self.timeout
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.settimeout(conn.timeout)
            except OSError:
                pass
        amzdt = amz_date()
        signed = {
            "host": self.endpoint.host_header,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amzdt,
        }
        if self.creds.session_token:
            signed["x-amz-security-token"] = self.creds.session_token
        auth, amzdt = signer.authorization(
            self.creds, method, path, query, signed, payload_hash, amzdt, self.region
        )
        signed["x-amz-date"] = amzdt
        signed["x-amz-content-sha256"] = payload_hash

        wire_path = path
        qs = signer.canonical_query_string(query)
        if qs:
            wire_path = f"{path}?{qs}"
        absolute = getattr(conn, "_r2_absolute_uri", False)
        if absolute:
            wire_path = f"{self.endpoint.scheme}://{self.endpoint.host_header}{wire_path}"

        send_headers: list[tuple[str, str]] = [("Host", self.endpoint.host_header)]
        send_headers.append(("x-amz-content-sha256", payload_hash))
        send_headers.append(("x-amz-date", amzdt))
        if self.creds.session_token:
            send_headers.append(("x-amz-security-token", self.creds.session_token))
        for key, value in extra_headers.items():
            lower = key.lower()
            if lower in ("host", "x-amz-date", "x-amz-content-sha256", "content-length",
                         "authorization"):
                continue
            send_headers.append((key, str(value)))
        if body is not None or body_file is not None:
            send_headers.append(("Content-Length", str(body_len)))
        send_headers.append(("User-Agent", USER_AGENT))
        send_headers.append(("Authorization", auth))

        try:
            conn.putrequest(method, wire_path, skip_host=True, skip_accept_encoding=True)
            for key, value in send_headers:
                conn.putheader(key, value)
            conn.endheaders()
            if body is not None:
                conn.send(body)
                if progress:
                    progress(len(body))
            elif body_file is not None:
                self._stream_body(conn, body_file, body_len, progress)
            raw = conn.getresponse()
        except (http.client.HTTPException, OSError, ssl.SSLError) as exc:
            self._discard(conn)
            if self.debug:
                sys.stderr.write(f"-> {method} {wire_path} FAILED {type(exc).__name__}: {exc}\n")
            raise self._network_error(method, exc) from exc

        if self.debug:
            sys.stderr.write(f"-> {method} {wire_path} {raw.status} {raw.reason}\n")
        return Response(self, conn, raw, method)

    def _stream_body(self, conn, body_file, body_len: int, progress) -> None:
        sent = 0
        body_file.seek(0)
        while sent < body_len:
            chunk = body_file.read(min(CHUNK, body_len - sent))
            if not chunk:
                raise R2Error(
                    f"local file shrank while uploading ({sent}/{body_len} bytes)",
                    code="LocalReadError",
                )
            conn.send(chunk)
            sent += len(chunk)
            if progress:
                progress(len(chunk))

    def _network_error(self, method: str, exc: Exception) -> Exception:
        text = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, socket.gaierror):
            return R2Error(f"DNS lookup failed: {text}", code="DNSFailure",
                           hint="检查网络/DNS，或加 --no-proxy 试试", retryable=False)
        if isinstance(exc, (ssl.SSLError, ssl.CertificateError)):
            return R2Error(
                f"TLS error: {text}", code="TLSError",
                hint="若本机有代理（Clash 等），试试 --no-proxy；证书问题则检查 --insecure。",
                retryable=True,
            )
        if isinstance(exc, (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError)):
            return _Retryable(f"connection reset ({text})")
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return _Retryable(f"timeout ({text})")
        return _Retryable(text)
