"""A tiny in-process S3-compatible server used by the offline test suite.

It is not a general S3 implementation: it implements exactly the subset r2-cli
uses, verifies SigV4 signatures the same way R2 does, and can inject the
failures that matter (5xx, truncated bodies, short reads).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import threading
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AK = "test-access-key"
SK = "test-secret-key"
REGION = "auto"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Store:
    def __init__(self):
        self.buckets: dict[str, dict] = {}
        self.cors: dict[str, bytes] = {}
        self.lifecycle: dict[str, bytes] = {}
        self.uploads: dict[str, dict] = {}
        self.fail_queue: list[int] = []
        self.truncate_next = 0
        self.requests: list[dict] = []

    # helpers -----------------------------------------------------------------
    def ensure_bucket(self, name: str) -> dict:
        return self.buckets.setdefault(name, {})

    def objects(self, bucket: str) -> dict:
        return self.buckets.setdefault(bucket, {})


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: Store

    def log_message(self, *args):  # keep test output clean
        pass

    # ------------------------------------------------------------------ verbs
    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_PUT(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()

    # ------------------------------------------------------------- plumbing
    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, body: bytes = b"", headers: dict | None = None,
              content_length: int | None = None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(content_length if content_length is not None else len(body)))
        self.send_header("x-amz-request-id", uuid.uuid4().hex)
        self.send_header("Date", format_datetime(datetime.now(UTC), usegmt=True))
        self.end_headers()
        if self.command != "HEAD" and body:
            if self.store.truncate_next > 0:
                self.store.truncate_next -= 1
                # Announce the full length but send only half, then hang up:
                # this is exactly the "short read" failure mode from the notes.
                self.wfile.write(body[: max(1, len(body) // 2)])
                self.wfile.flush()
                self.close_connection = True
                return
            self.wfile.write(body)

    def _error(self, status: int, code: str, message: str = ""):
        body = (
            f"<?xml version=\"1.0\" encoding=\"UTF-8\"?><Error>"
            f"<Code>{code}</Code><Message>{message or code}</Message>"
            f"</Error>"
        ).encode()
        self._send(status, body, {"Content-Type": "application/xml"})

    def _dispatch(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        body = self._read_body()
        self.store.requests.append({"method": self.command, "path": path,
                                    "query": query,
                                    "headers": {k.lower(): v for k, v in self.headers.items()}})
        if self.store.fail_queue:
            status = self.store.fail_queue.pop(0)
            self._error(status, "InternalError", "injected failure")
            return
        try:
            self._authorize(path, query, body)
        except AuthProblem as exc:
            self._error(exc.status, exc.code, exc.message)
            return
        parts = path.lstrip("/").split("/", 1)
        bucket = urllib.parse.unquote(parts[0]) if parts and parts[0] else ""
        key = urllib.parse.unquote(parts[1]) if len(parts) > 1 else None
        try:
            self._route(bucket, key, query, body)
        except Exception as exc:  # pragma: no cover - surfaced in test output
            self._error(500, "InternalError", repr(exc))

    # ------------------------------------------------------------ auth check
    def _authorize(self, path: str, query: list[tuple[str, str]], body: bytes):
        headers = {k.lower(): v for k, v in self.headers.items()}
        payload_hash = headers.get("x-amz-content-sha256")
        auth = headers.get("authorization")
        presigned = any(k == "X-Amz-Signature" for k, _ in query)

        if not payload_hash and not presigned:
            raise AuthProblem(400, "InvalidRequest", "Missing x-amz-content-sha256")
        if not presigned and not auth:
            raise AuthProblem(403, "AccessDenied", "missing Authorization")

        if payload_hash and payload_hash not in ("UNSIGNED-PAYLOAD", _sha256(body)):
            raise AuthProblem(400, "XAmzContentSHA256Mismatch", "body hash mismatch")

        if presigned:
            self._check_presigned(path, query)
            return

        try:
            algo, rest = auth.split(" ", 1)
            fields = dict(item.strip().split("=", 1) for item in rest.split(","))
        except ValueError as exc:
            raise AuthProblem(403, "SignatureDoesNotMatch",
                              f"bad auth header: {exc}") from exc
        if algo != "AWS4-HMAC-SHA256":
            raise AuthProblem(403, "SignatureDoesNotMatch", "bad algorithm")
        credential = fields["Credential"]
        ak, scope = credential.split("/", 1)
        if ak != AK:
            raise AuthProblem(403, "InvalidAccessKeyId", "unknown access key")
        signed_headers = fields["SignedHeaders"].split(";")
        amz_date = headers.get("x-amz-date", "")
        if not amz_date:
            raise AuthProblem(400, "InvalidRequest", "missing x-amz-date")

        canonical_headers = "".join(
            f"{name}:{' '.join(headers.get(name, '').strip().split())}\n"
            for name in signed_headers
        )
        canonical_query = "&".join(
            f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
            for k, v in sorted(query)
        )
        creq = "\n".join([
            self.command, path, canonical_query, canonical_headers,
            ";".join(signed_headers),
            headers.get("x-amz-content-sha256", ""),
        ])
        date, region, service, term = scope.split("/")
        sts = "\n".join([algo, amz_date, f"{date}/{region}/{service}/{term}",
                         _sha256(creq.encode())])
        key = ("AWS4" + SK).encode()
        for part in (date, region, service, term):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        expected = hmac.new(key, sts.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, fields["Signature"]):
            raise AuthProblem(403, "SignatureDoesNotMatch", "signature mismatch")

    def _check_presigned(self, path: str, query: list[tuple[str, str]]):
        params = dict(query)
        sig = params.pop("X-Amz-Signature")
        signed = params.get("X-Amz-SignedHeaders", "host").split(";")
        headers = {k.lower(): v for k, v in self.headers.items()}
        canonical_headers = "".join(f"{name}:{headers.get(name, '')}\n" for name in signed)
        canonical_query = "&".join(
            f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
            for k, v in sorted(params.items())
        )
        creq = "\n".join([self.command, path, canonical_query, canonical_headers,
                          ";".join(signed), "UNSIGNED-PAYLOAD"])
        credential = params["X-Amz-Credential"]
        ak, scope = credential.split("/", 1)
        if ak != AK:
            raise AuthProblem(403, "InvalidAccessKeyId", "unknown access key")
        date, region, service, term = scope.split("/")
        sts = "\n".join(["AWS4-HMAC-SHA256", params["X-Amz-Date"],
                         f"{date}/{region}/{service}/{term}", _sha256(creq.encode())])
        key = ("AWS4" + SK).encode()
        for part in (date, region, service, term):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        expected = hmac.new(key, sts.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise AuthProblem(403, "SignatureDoesNotMatch", "presign mismatch")

    # ------------------------------------------------------------------ routes
    def _route(self, bucket: str, key: str | None, query: list[tuple[str, str]], body: bytes):
        params = dict(query)
        method = self.command

        if not bucket:
            if method == "GET":
                return self._list_buckets()
            return self._error(400, "InvalidRequest", "no bucket")

        if key is None:
            return self._bucket_op(bucket, params, body)

        if "uploads" in params and method == "POST":
            return self._create_upload(bucket, key)
        if "uploadId" in params:
            return self._upload_op(bucket, key, params, body, method)
        if "partNumber" in params and method == "PUT":
            return self._upload_op(bucket, key, params, body, method)
        return self._object_op(bucket, key, params, body, method)

    def _list_buckets(self):
        items = "".join(
            f"<Bucket><Name>{name}</Name><CreationDate>{_iso_now()}</CreationDate></Bucket>"
            for name in sorted(self.store.buckets)
        )
        body = (f"<?xml version=\"1.0\"?><ListAllMyBucketsResult><Buckets>{items}"
                "</Buckets></ListAllMyBucketsResult>").encode()
        self._send(200, body, {"Content-Type": "application/xml"})

    def _bucket_op(self, bucket: str, params: dict, body: bytes):
        store = self.store
        method = self.command
        exists = bucket in store.buckets

        if "location" in params:
            if not exists:
                return self._error(404, "NoSuchBucket")
            xml = ("<?xml version=\"1.0\"?><LocationConstraint "
                   "xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\">auto</LocationConstraint>")
            return self._send(200, xml.encode(), {"Content-Type": "application/xml"})
        if "cors" in params:
            return self._cors_op(bucket, method, body)
        if "lifecycle" in params:
            return self._lifecycle_op(bucket, method, body)
        if "encryption" in params:
            return self._send(200, b"<ServerSideEncryptionConfiguration/>",
                              {"Content-Type": "application/xml"})
        if "uploads" in params and method == "GET":
            return self._list_uploads(bucket, params)
        if "delete" in params and method == "POST":
            return self._delete_objects(bucket, body)
        if method == "HEAD":
            if not exists:
                return self._error(404, "NoSuchBucket")
            return self._send(200, b"")
        if method == "PUT":
            store.ensure_bucket(bucket)
            return self._send(200, b"")
        if method == "DELETE":
            if not exists:
                return self._error(404, "NoSuchBucket")
            if store.objects(bucket):
                return self._error(409, "BucketNotEmpty")
            del store.buckets[bucket]
            return self._send(204)
        if method == "GET":
            if not exists:
                return self._error(404, "NoSuchBucket")
            return self._list_objects(bucket, params)
        return self._error(501, "NotImplemented")

    def _object_op(self, bucket: str, key: str, params: dict, body: bytes, method: str):
        store = self.store
        objs = store.objects(bucket)
        if method == "PUT":
            if "x-amz-copy-source" in {k.lower() for k in self.headers}:
                return self._copy_object(bucket, key)
            meta = {k.lower()[11:]: v for k, v in self.headers.items()
                    if k.lower().startswith("x-amz-meta-")}
            if self.headers.get("If-None-Match") == "*" and key in objs:
                return self._error(412, "PreconditionFailed")
            objs[key] = {
                "body": body,
                "meta": meta,
                "content_type": self.headers.get("Content-Type", "application/octet-stream"),
                "etag": hashlib.md5(body).hexdigest(),
                "modified": _iso_now(),
            }
            return self._send(200, b"", {"ETag": f'"{objs[key]["etag"]}"'})
        if method == "HEAD":
            if key not in objs:
                return self._error(404, "NoSuchKey")
            obj = objs[key]
            headers = {
                "ETag": f'"{obj["etag"]}"', "Last-Modified": format_datetime(
                    datetime.now(UTC), usegmt=True),
                "Content-Type": obj["content_type"],
            }
            headers.update({f"x-amz-meta-{k}": v for k, v in obj["meta"].items()})
            return self._send(200, b"", headers, content_length=len(obj["body"]))
        if method == "GET":
            if key not in objs:
                return self._error(404, "NoSuchKey")
            obj = objs[key]
            data = obj["body"]
            status = 200
            headers = {"ETag": f'"{obj["etag"]}"', "Content-Type": obj["content_type"],
                       "Accept-Ranges": "bytes"}
            range_header = self.headers.get("Range")
            if range_header:
                spec = range_header.split("=", 1)[1]
                start_s, _, end_s = spec.partition("-")
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else len(data) - 1
                end = min(end, len(data) - 1)
                if start > end:
                    return self._error(416, "InvalidRange")
                total = len(data)
                data = data[start:end + 1]
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
                status = 206
            return self._send(status, data, headers)
        if method == "DELETE":
            objs.pop(key, None)
            return self._send(204)
        return self._error(501, "NotImplemented")

    def _copy_object(self, bucket: str, key: str):
        source = self.headers.get("x-amz-copy-source", "")
        src = urllib.parse.unquote(source.lstrip("/"))
        src_bucket, _, src_key = src.partition("/")
        objs = self.store.objects(bucket)
        if src_bucket not in self.store.buckets or src_key not in self.store.objects(src_bucket):
            return self._error(404, "NoSuchKey", f"copy source missing: {source}")
        src_obj = self.store.objects(src_bucket)[src_key]
        directive = self.headers.get("x-amz-metadata-directive", "COPY")
        if directive == "REPLACE":
            meta = {k.lower()[11:]: v for k, v in self.headers.items()
                    if k.lower().startswith("x-amz-meta-")}
            ctype = self.headers.get("Content-Type", "application/octet-stream")
        else:
            meta, ctype = src_obj["meta"], src_obj["content_type"]
        etag = hashlib.md5(src_obj["body"]).hexdigest()
        objs[key] = {"body": src_obj["body"], "meta": meta, "content_type": ctype,
                     "etag": etag, "modified": _iso_now()}
        xml = (f"<CopyObjectResult><ETag>&quot;{etag}&quot;</ETag>"
               f"<LastModified>{_iso_now()}</LastModified></CopyObjectResult>")
        return self._send(200, xml.encode(), {"Content-Type": "application/xml"})

    def _list_objects(self, bucket: str, params: dict):
        prefix = params.get("prefix", "")
        delimiter = params.get("delimiter")
        max_keys = int(params.get("max-keys", 1000))
        token = params.get("continuation-token")
        start_after = params.get("start-after")
        keys = sorted(k for k in self.store.objects(bucket) if k.startswith(prefix))
        if token:
            keys = [k for k in keys if k > token]
        elif start_after:
            keys = [k for k in keys if k > start_after]

        contents: list[str] = []
        prefixes: list[str] = []
        seen_prefixes: set[str] = set()
        count = 0
        truncated = False
        next_token = None
        for key in keys:
            if len(contents) + len(prefixes) >= max_keys:
                truncated = True
                break
            if delimiter:
                rest = key[len(prefix):]
                if delimiter in rest:
                    common = prefix + rest.split(delimiter)[0] + delimiter
                    if common not in seen_prefixes:
                        seen_prefixes.add(common)
                        prefixes.append(common)
                        count += 1
                    continue
            obj = self.store.objects(bucket)[key]
            contents.append(
                "<Contents>"
                f"<Key>{_esc(key)}</Key>"
                f"<Size>{len(obj['body'])}</Size>"
                f"<ETag>&quot;{obj['etag']}&quot;</ETag>"
                f"<LastModified>{obj['modified']}</LastModified>"
                "<StorageClass>STANDARD</StorageClass>"
                "</Contents>"
            )
            count += 1
            if count >= max_keys and key != keys[-1]:
                truncated = True
                next_token = key
                break
        xml = ["<?xml version=\"1.0\"?><ListBucketResult>"]
        xml.append(f"<Name>{_esc(bucket)}</Name><Prefix>{_esc(prefix)}</Prefix>")
        xml.append(f"<KeyCount>{count}</KeyCount><MaxKeys>{max_keys}</MaxKeys>")
        xml.append(f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>")
        if next_token:
            xml.append(f"<NextContinuationToken>{_esc(next_token)}</NextContinuationToken>")
        xml.extend(contents)
        for common in prefixes:
            xml.append(f"<CommonPrefixes><Prefix>{_esc(common)}</Prefix></CommonPrefixes>")
        xml.append("</ListBucketResult>")
        self._send(200, "".join(xml).encode(), {"Content-Type": "application/xml"})

    def _delete_objects(self, bucket: str, body: bytes):
        md5 = self.headers.get("Content-MD5")
        if not md5:
            return self._error(400, "InvalidRequest", "missing Content-MD5")
        expected = base64.b64encode(hashlib.md5(body).digest()).decode()
        if md5 != expected:
            return self._error(400, "InvalidDigest", "bad Content-MD5")
        root = ET.fromstring(body)
        objs = self.store.objects(bucket)
        deleted = []
        for node in root:
            key = node.findtext("Key")
            if key is not None:
                objs.pop(key, None)
                deleted.append(f"<Deleted><Key>{_esc(key)}</Key></Deleted>")
        self._send(200, ("<DeleteResult>" + "".join(deleted) + "</DeleteResult>").encode())

    # multipart ---------------------------------------------------------------
    def _create_upload(self, bucket: str, key: str):
        upload_id = uuid.uuid4().hex
        self.store.uploads[upload_id] = {
            "bucket": bucket, "key": key, "parts": {},
            "content_type": self.headers.get("Content-Type", "application/octet-stream"),
            "meta": {k.lower()[11:]: v for k, v in self.headers.items()
                     if k.lower().startswith("x-amz-meta-")},
        }
        xml = (f"<InitiateMultipartUploadResult><Bucket>{_esc(bucket)}</Bucket>"
               f"<Key>{_esc(key)}</Key><UploadId>{upload_id}</UploadId>"
               "</InitiateMultipartUploadResult>")
        self._send(200, xml.encode(), {"Content-Type": "application/xml"})

    def _upload_op(self, bucket: str, key: str, params: dict, body: bytes, method: str):
        upload_id = params.get("uploadId")
        upload = self.store.uploads.get(upload_id)
        if upload is None:
            return self._error(404, "NoSuchUpload")
        if method == "PUT" and "partNumber" in params:
            number = int(params["partNumber"])
            md5 = self.headers.get("Content-MD5")
            if md5:
                expected = base64.b64encode(hashlib.md5(body).digest()).decode()
                if md5 != expected:
                    return self._error(400, "InvalidDigest", "bad part Content-MD5")
            if "x-amz-copy-source" in {k.lower() for k in self.headers}:
                source = urllib.parse.unquote(
                    self.headers["x-amz-copy-source"].lstrip("/"))
                src_bucket, _, src_key = source.partition("/")
                src = self.store.objects(src_bucket).get(src_key)
                if src is None:
                    return self._error(404, "NoSuchKey", "copy source missing")
                data = src["body"]
                rng = self.headers.get("x-amz-copy-source-range")
                if rng:
                    spec = rng.split("=", 1)[1]
                    start_s, _, end_s = spec.partition("-")
                    data = data[int(start_s): int(end_s) + 1]
                body = data
            upload["parts"][number] = body
            etag = hashlib.md5(body).hexdigest()
            xml = f"<CopyPartResult><ETag>&quot;{etag}&quot;</ETag></CopyPartResult>"
            return self._send(200, xml.encode(), {"ETag": f'"{etag}"'})
        if method == "GET":
            parts = upload["parts"]
            items = []
            for number in sorted(parts):
                data = parts[number]
                items.append(
                    f"<Part><PartNumber>{number}</PartNumber>"
                    f"<Size>{len(data)}</Size>"
                    f"<ETag>&quot;{hashlib.md5(data).hexdigest()}&quot;</ETag></Part>"
                )
            xml = ("<ListPartsResult><IsTruncated>false</IsTruncated>"
                   + "".join(items) + "</ListPartsResult>")
            return self._send(200, xml.encode(), {"Content-Type": "application/xml"})
        if method == "POST":
            root = ET.fromstring(body)
            requested = []
            for node in root:
                num = node.findtext("PartNumber")
                etag = (node.findtext("ETag") or "").strip('"')
                requested.append((int(num), etag))
            parts = upload["parts"]
            for num, etag in requested:
                if num not in parts:
                    return self._error(400, "InvalidPart", f"missing part {num}")
                if hashlib.md5(parts[num]).hexdigest() != etag:
                    return self._error(400, "InvalidPart", f"etag mismatch on part {num}")
            payload = b"".join(parts[num] for num, _ in sorted(requested))
            if self.headers.get("If-None-Match") == "*" and key in self.store.objects(bucket):
                return self._error(412, "PreconditionFailed")
            etag = hashlib.md5(payload).hexdigest() + f"-{len(requested)}"
            self.store.objects(bucket)[key] = {
                "body": payload, "meta": upload["meta"],
                "content_type": upload["content_type"], "etag": etag,
                "modified": _iso_now(),
            }
            del self.store.uploads[upload_id]
            xml = (f"<CompleteMultipartUploadResult><Key>{_esc(key)}</Key>"
                   f"<ETag>&quot;{etag}&quot;</ETag></CompleteMultipartUploadResult>")
            return self._send(200, xml.encode(), {"Content-Type": "application/xml"})
        if method == "DELETE":
            del self.store.uploads[upload_id]
            return self._send(204)
        return self._error(501, "NotImplemented")

    def _list_uploads(self, bucket: str, params: dict):
        items = "".join(
            f"<Upload><Key>{_esc(u['key'])}</Key><UploadId>{uid}</UploadId>"
            f"<Initiated>{_iso_now()}</Initiated></Upload>"
            for uid, u in self.store.uploads.items() if u["bucket"] == bucket
        )
        xml = ("<ListMultipartUploadsResult><IsTruncated>false</IsTruncated>"
               + items + "</ListMultipartUploadsResult>")
        self._send(200, xml.encode(), {"Content-Type": "application/xml"})

    # cors / lifecycle --------------------------------------------------------
    def _cors_op(self, bucket: str, method: str, body: bytes):
        if method == "GET":
            if bucket not in self.store.cors:
                return self._error(404, "NoSuchCORSConfiguration")
            return self._send(200, self.store.cors[bucket],
                              {"Content-Type": "application/xml"})
        if method == "PUT":
            self.store.cors[bucket] = body
            return self._send(200, b"")
        if method == "DELETE":
            self.store.cors.pop(bucket, None)
            return self._send(204)
        return self._error(501, "NotImplemented")

    def _lifecycle_op(self, bucket: str, method: str, body: bytes):
        if method == "GET":
            if bucket not in self.store.lifecycle:
                return self._error(404, "NoSuchLifecycleConfiguration")
            return self._send(200, self.store.lifecycle[bucket],
                              {"Content-Type": "application/xml"})
        if method == "PUT":
            self.store.lifecycle[bucket] = body
            return self._send(200, b"")
        if method == "DELETE":
            self.store.lifecycle.pop(bucket, None)
            return self._send(204)
        return self._error(501, "NotImplemented")


class AuthProblem(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message


def _esc(value: str) -> str:
    return (str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


class FakeR2:
    """Start/stop helper around a ThreadingHTTPServer."""

    def __init__(self):
        self.store = Store()
        handler = type("BoundHandler", (Handler,), {"store": self.store})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}"

    def start(self) -> FakeR2:
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def __enter__(self) -> FakeR2:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
