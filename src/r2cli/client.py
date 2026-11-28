"""Protocol layer: one method per S3 action supported by R2.

Every method builds the exact path/query/headers the S3 API expects and returns
parsed models. Conditional-request and multipart rules from the R2 notes are
encoded here (see DESIGN.md §5 and §7).
"""

from __future__ import annotations

import base64
import hashlib
import xml.sax.saxutils as sax

from . import models
from .config import Settings
from .errors import R2Error
from .models import (
    Bucket,
    CopyResult,
    DeleteResult,
    ListPage,
    ObjectInfo,
    Part,
    PartList,
    Upload,
)
from .signer import presign
from .transport import Response, Transport
from .util import (
    encode_copy_source,
    encode_object_key,
    md5_b64,
    uri_encode,
)

DEFAULT_CONTENT_TYPE = "application/octet-stream"


def header_safe(value: object) -> str:
    """HTTP headers are latin-1 on the wire; pass UTF-8 metadata through unchanged."""
    text = str(value)
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8").decode("latin-1")


class R2Client:
    def __init__(self, settings: Settings, transport: Transport | None = None):
        self.settings = settings
        self.transport = transport or Transport(
            settings.endpoint,
            settings.creds,
            region=settings.region,
            timeout=settings.timeout,
            retries=settings.retries,
            proxy=settings.proxy,
            verify_tls=settings.verify_tls,
            debug=settings.debug,
        )

    # ------------------------------------------------------------------ plumbing

    def close(self) -> None:
        self.transport.close()

    def clone(self) -> R2Client:
        return R2Client(self.settings, self.transport.clone())

    def bucket(self, explicit: str | None = None) -> str:
        return self.settings.require_bucket(explicit)

    def _path(self, key: str | None = None, bucket: str | None = None) -> str:
        name = self.bucket(bucket)
        path = "/" + uri_encode(name)
        if key is not None:
            path += "/" + encode_object_key(key)
        return path

    def _error(self, resp: Response) -> R2Error:
        code = message = None
        try:
            body = resp.read()
            code, message = models.parse_error_body(body)
        except R2Error:
            pass
        except Exception:
            pass
        if not message:
            message = f"{resp.reason or 'request failed'}"
            if resp.status:
                message = f"HTTP {resp.status} {resp.reason or ''}".strip()
        return R2Error(
            message,
            status=resp.status,
            code=code,
            request_id=resp.request_id,
            retryable=resp.status in (429, 500, 502, 503, 504),
        )

    def _request(
        self,
        method: str,
        path: str,
        query: list[tuple[str, object]] | None = None,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        body_file=None,
        body_len: int | None = None,
        payload_hash: str | None = None,
        expect: tuple[int, ...] = (200,),
        retryable: bool = True,
        timeout: float | None = None,
        progress=None,
    ) -> Response:
        resp = self.transport.request(
            method, path, query,
            headers=headers,
            body=body,
            body_file=body_file,
            body_len=body_len,
            payload_hash=payload_hash,
            retryable=retryable,
            timeout=timeout,
            progress=progress,
        )
        if resp.status not in expect:
            err = self._error(resp)
            raise err
        return resp

    def _json_bytes(self, resp: Response) -> bytes:
        return resp.read()

    # ------------------------------------------------------------------- buckets

    def list_buckets(self) -> list[Bucket]:
        resp = self._request("GET", "/")
        return models.parse_buckets(resp.read())

    def head_bucket(self, bucket: str | None = None) -> bool:
        """True if the bucket exists and is readable; False on 404."""
        try:
            resp = self._request("HEAD", self._path(bucket=bucket), expect=(200, 204))
        except R2Error as exc:
            if exc.status == 404 or exc.code == "NoSuchBucket":
                return False
            raise
        resp.read()
        return True

    def create_bucket(self, bucket: str | None = None) -> None:
        name = self.bucket(bucket)
        body = (
            '<CreateBucketConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<LocationConstraint>{self.settings.region}</LocationConstraint>"
            "</CreateBucketConfiguration>"
        ).encode()
        self._request(
            "PUT", "/" + uri_encode(name), body=body,
            headers={"Content-Type": "application/xml"}, expect=(200, 204),
            retryable=False,
        ).read()

    def delete_bucket(self, bucket: str | None = None) -> None:
        self._request("DELETE", self._path(bucket=bucket), expect=(200, 204)).read()

    def get_bucket_location(self, bucket: str | None = None) -> str | None:
        resp = self._request("GET", self._path(bucket=bucket), [("location", None)])
        root = models.parse_xml(resp.read())
        if root is None:
            return ""
        # R2 returns <LocationConstraint>auto</LocationConstraint> as the root.
        if root.tag == "LocationConstraint":
            return (root.text or "").strip()
        return models.text_of(root, "LocationConstraint") or ""

    # --------------------------------------------------------------- list/objects

    def list_objects_v2(
        self,
        prefix: str = "",
        *,
        bucket: str | None = None,
        delimiter: str | None = None,
        max_keys: int = 1000,
        continuation_token: str | None = None,
        start_after: str | None = None,
    ) -> ListPage:
        query: list[tuple[str, object]] = [("list-type", "2"), ("max-keys", max_keys)]
        if prefix:
            query.append(("prefix", prefix))
        if delimiter:
            query.append(("delimiter", delimiter))
        if continuation_token:
            query.append(("continuation-token", continuation_token))
        if start_after:
            query.append(("start-after", start_after))
        resp = self._request("GET", self._path(bucket=bucket), query)
        return models.parse_list_objects(resp.read())

    def head_object(self, key: str, bucket: str | None = None,
                    if_match: str | None = None, if_none_match: str | None = None,
                    if_modified_since: str | None = None,
                    if_unmodified_since: str | None = None) -> ObjectInfo:
        headers = _conditional_headers(if_match, if_none_match,
                                       if_modified_since, if_unmodified_since)
        resp = self._request("HEAD", self._path(key, bucket), headers=headers)
        resp.read()
        meta = {
            k[len("x-amz-meta-"):]: v
            for k, v in resp.headers.items()
            if k.startswith("x-amz-meta-")
        }
        return ObjectInfo(
            key=key,
            size=resp.content_length or 0,
            etag=models.clean_etag(resp.header("etag")),
            last_modified=models.parse_time(resp.header("last-modified")),
            storage_class=resp.header("x-amz-storage-class"),
            content_type=resp.header("content-type"),
            metadata=meta,
            cache_control=resp.header("cache-control"),
            content_encoding=resp.header("content-encoding"),
            version_id=resp.header("x-amz-version-id"),
        )

    def get_object(self, key: str, bucket: str | None = None, *,
                   range_header: str | None = None,
                   if_match: str | None = None,
                   if_none_match: str | None = None,
                   if_modified_since: str | None = None,
                   if_unmodified_since: str | None = None,
                   response_content_type: str | None = None) -> Response:
        headers = _conditional_headers(if_match, if_none_match,
                                       if_modified_since, if_unmodified_since)
        if range_header:
            headers["Range"] = range_header
        if response_content_type:
            headers["ResponseContentType"] = response_content_type
        return self._request("GET", self._path(key, bucket), headers=headers,
                             expect=(200, 206))

    def put_object(
        self,
        key: str,
        body: bytes,
        *,
        bucket: str | None = None,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
        cache_control: str | None = None,
        content_disposition: str | None = None,
        content_encoding: str | None = None,
        expires: str | None = None,
        storage_class: str | None = None,
        if_none_match: str | None = None,
        if_match: str | None = None,
        payload_hash: str | None = None,
        progress=None,
    ) -> ObjectInfo:
        headers = _write_headers(content_type, metadata, cache_control, content_disposition,
                                 content_encoding, expires, storage_class)
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        if if_match:
            headers["If-Match"] = if_match
        resp = self._request("PUT", self._path(key, bucket), headers=headers, body=body,
                             payload_hash=payload_hash, progress=progress)
        resp.read()
        return ObjectInfo(
            key=key,
            size=len(body),
            etag=models.clean_etag(resp.header("etag")),
            last_modified=models.parse_time(resp.header("last-modified")),
            content_type=content_type or headers.get("Content-Type"),
            metadata=dict(metadata or {}),
        )

    def delete_object(self, key: str, bucket: str | None = None) -> None:
        self._request("DELETE", self._path(key, bucket), expect=(200, 204)).read()

    def delete_objects(self, keys: list[str], bucket: str | None = None) -> list[DeleteResult]:
        if not keys:
            return []
        if len(keys) > 1000:
            raise ValueError("DeleteObjects accepts at most 1000 keys per request")
        parts = ["<Delete>"]
        for key in keys:
            parts.append(f"<Object><Key>{sax.escape(key)}</Key></Object>")
        parts.append("</Delete>")
        body = "".join(parts).encode("utf-8")
        # Content-MD5 is mandatory for DeleteObjects.
        headers = {
            "Content-Type": "application/xml",
            "Content-MD5": base64.b64encode(hashlib.md5(body).digest()).decode("ascii"),
        }
        resp = self._request("POST", self._path(bucket=bucket), [("delete", None)],
                             headers=headers, body=body)
        return models.parse_delete_result(resp.read())

    def copy_object(
        self,
        src_key: str,
        dst_key: str,
        *,
        src_bucket: str | None = None,
        dst_bucket: str | None = None,
        replace_metadata: bool = False,
        metadata: dict[str, str] | None = None,
        content_type: str | None = None,
        cache_control: str | None = None,
        storage_class: str | None = None,
        timeout: float | None = None,
    ) -> CopyResult:
        source = encode_copy_source(self.bucket(src_bucket), src_key)
        headers = {"x-amz-copy-source": source}
        if replace_metadata:
            headers["x-amz-metadata-directive"] = "REPLACE"
            headers.update(_write_headers(content_type, metadata, cache_control,
                                          None, None, None, storage_class))
        else:
            headers["x-amz-metadata-directive"] = "COPY"
            if storage_class:
                headers["x-amz-storage-class"] = storage_class
        resp = self._request("PUT", self._path(dst_key, dst_bucket), headers=headers,
                             timeout=timeout or 300.0)
        body = resp.read()
        root = models.parse_xml(body)
        if root is not None and root.tag == "Error":
            code = models.text_of(root, "Code")
            message = models.text_of(root, "Message")
            raise R2Error(message or "copy failed", status=200, code=code)
        return models.parse_copy_result(body)

    # ------------------------------------------------------------------ multipart

    def create_multipart(
        self,
        key: str,
        *,
        bucket: str | None = None,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
        cache_control: str | None = None,
        content_disposition: str | None = None,
        content_encoding: str | None = None,
        storage_class: str | None = None,
    ) -> str:
        headers = _write_headers(content_type, metadata, cache_control, content_disposition,
                                 content_encoding, None, storage_class)
        resp = self._request("POST", self._path(key, bucket), [("uploads", None)],
                             headers=headers, retryable=False)
        return models.parse_upload_id(resp.read())

    def upload_part(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        body: bytes,
        *,
        bucket: str | None = None,
        payload_hash: str | None = None,
        content_md5: str | None = None,
        progress=None,
    ) -> Part:
        headers = {"Content-MD5": content_md5 or md5_b64(body)}
        resp = self._request(
            "PUT", self._path(key, bucket),
            [("partNumber", part_number), ("uploadId", upload_id)],
            headers=headers, body=body, payload_hash=payload_hash, progress=progress,
        )
        resp.read()
        return Part(number=part_number, size=len(body),
                    etag=models.clean_etag(resp.header("etag")))

    def upload_part_copy(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        src_key: str,
        *,
        src_bucket: str | None = None,
        dst_bucket: str | None = None,
        range_header: str | None = None,
        timeout: float | None = None,
    ) -> Part:
        headers = {
            "x-amz-copy-source": encode_copy_source(self.bucket(src_bucket), src_key),
        }
        if range_header:
            headers["x-amz-copy-source-range"] = range_header
        resp = self._request(
            "PUT", self._path(key, dst_bucket),
            [("partNumber", part_number), ("uploadId", upload_id)],
            headers=headers, timeout=timeout or 300.0,
        )
        body = resp.read()
        root = models.parse_xml(body)
        if root is not None and root.tag == "Error":
            raise R2Error(models.text_of(root, "Message") or "part copy failed",
                          status=200, code=models.text_of(root, "Code"))
        result = models.parse_copy_result(body)
        return Part(number=part_number, size=0, etag=result.etag)

    def complete_multipart(
        self,
        key: str,
        upload_id: str,
        parts: list[Part],
        *,
        bucket: str | None = None,
        if_none_match: str | None = None,
        timeout: float | None = None,
    ) -> CopyResult:
        ordered = sorted(parts, key=lambda p: p.number)
        xml_parts = ["<CompleteMultipartUpload>"]
        for part in ordered:
            etag = (part.etag or "").strip('"')
            xml_parts.append(
                f"<Part><PartNumber>{part.number}</PartNumber><ETag>&quot;{etag}&quot;</ETag></Part>"
            )
        xml_parts.append("</CompleteMultipartUpload>")
        body = "".join(xml_parts).encode("utf-8")
        headers = {"Content-Type": "application/xml"}
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        resp = self._request(
            "POST", self._path(key, bucket), [("uploadId", upload_id)],
            headers=headers, body=body, retryable=False, timeout=timeout or 300.0,
        )
        payload = resp.read()
        root = models.parse_xml(payload)
        if root is not None and root.tag == "Error":  # S3 can return 200 with an error body
            raise R2Error(models.text_of(root, "Message") or "complete failed",
                          status=200, code=models.text_of(root, "Code"))
        return models.parse_copy_result(payload)

    def abort_multipart(self, key: str, upload_id: str, bucket: str | None = None) -> None:
        self._request("DELETE", self._path(key, bucket), [("uploadId", upload_id)],
                      expect=(200, 204)).read()

    def list_parts(self, key: str, upload_id: str, *, bucket: str | None = None,
                   part_number_marker: int | None = None, max_parts: int = 1000) -> PartList:
        query: list[tuple[str, object]] = [("uploadId", upload_id), ("max-parts", max_parts)]
        if part_number_marker:
            query.append(("part-number-marker", part_number_marker))
        resp = self._request("GET", self._path(key, bucket), query)
        return models.parse_parts(resp.read())

    def list_multipart_uploads(
        self, *, bucket: str | None = None, prefix: str | None = None,
        delimiter: str | None = None, key_marker: str | None = None,
        upload_id_marker: str | None = None, max_uploads: int = 1000,
    ) -> tuple[list[Upload], bool, str | None, str | None]:
        query: list[tuple[str, object]] = [("uploads", None), ("max-uploads", max_uploads)]
        if prefix:
            query.append(("prefix", prefix))
        if delimiter:
            query.append(("delimiter", delimiter))
        if key_marker:
            query.append(("key-marker", key_marker))
        if upload_id_marker:
            query.append(("upload-id-marker", upload_id_marker))
        resp = self._request("GET", self._path(bucket=bucket), query)
        return models.parse_uploads(resp.read())

    # ------------------------------------------------------------ cors / lifecycle

    def get_bucket_cors(self, bucket: str | None = None) -> bytes:
        resp = self._request("GET", self._path(bucket=bucket), [("cors", None)])
        return resp.read()

    def put_bucket_cors(self, xml_body: bytes, bucket: str | None = None) -> None:
        self._request("PUT", self._path(bucket=bucket), [("cors", None)],
                      headers={"Content-Type": "application/xml"}, body=xml_body).read()

    def delete_bucket_cors(self, bucket: str | None = None) -> None:
        self._request("DELETE", self._path(bucket=bucket), [("cors", None)],
                      expect=(204, 200)).read()

    def get_bucket_lifecycle(self, bucket: str | None = None) -> bytes:
        resp = self._request("GET", self._path(bucket=bucket), [("lifecycle", None)])
        return resp.read()

    def put_bucket_lifecycle(self, xml_body: bytes, bucket: str | None = None) -> None:
        self._request("PUT", self._path(bucket=bucket), [("lifecycle", None)],
                      headers={"Content-Type": "application/xml"}, body=xml_body).read()

    def delete_bucket_lifecycle(self, bucket: str | None = None) -> None:
        self._request("DELETE", self._path(bucket=bucket), [("lifecycle", None)],
                      expect=(200, 204)).read()

    def get_bucket_encryption(self, bucket: str | None = None) -> bytes:
        resp = self._request("GET", self._path(bucket=bucket), [("encryption", None)])
        return resp.read()

    # ------------------------------------------------------------------- presign

    def presigned_url(self, method: str, key: str, *, bucket: str | None = None,
                      expires: int = 3600) -> str:
        name = self.bucket(bucket)
        return presign(
            self.settings.creds, method.upper(), self.settings.endpoint.scheme,
            self.settings.endpoint.netloc, self._path(key, name), expires=expires,
        )


def _conditional_headers(if_match=None, if_none_match=None,
                        if_modified_since=None, if_unmodified_since=None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if if_match:
        headers["If-Match"] = _quote_etag(if_match)
    if if_none_match:
        headers["If-None-Match"] = if_none_match if if_none_match == "*" else _quote_etag(if_none_match)
    if if_modified_since:
        headers["If-Modified-Since"] = if_modified_since
    if if_unmodified_since:
        headers["If-Unmodified-Since"] = if_unmodified_since
    return headers


def _quote_etag(value: str) -> str:
    value = value.strip()
    if value.startswith('"') or value == "*":
        return value
    return f'"{value}"'


def _write_headers(content_type, metadata, cache_control, content_disposition,
                   content_encoding, expires, storage_class) -> dict[str, str]:
    headers: dict[str, str] = {}
    if content_type:
        headers["Content-Type"] = header_safe(content_type)
    if cache_control:
        headers["Cache-Control"] = header_safe(cache_control)
    if content_disposition:
        headers["Content-Disposition"] = header_safe(content_disposition)
    if content_encoding:
        headers["Content-Encoding"] = header_safe(content_encoding)
    if expires:
        headers["Expires"] = header_safe(expires)
    if storage_class:
        headers["x-amz-storage-class"] = header_safe(storage_class)
    for key, value in (metadata or {}).items():
        headers[f"x-amz-meta-{key}"] = header_safe(value)
    return headers
