"""Wire models and XML parsing for the R2 S3 responses."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


def strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_xml(data: bytes | str) -> ET.Element | None:
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    if not data.strip():
        return None
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    for elem in root.iter():
        elem.tag = strip_ns(elem.tag)
    return root


def find(node: ET.Element | None, name: str) -> ET.Element | None:
    if node is None:
        return None
    for child in node:
        if child.tag == name:
            return child
    return None


def findall(node: ET.Element | None, name: str) -> list[ET.Element]:
    if node is None:
        return []
    return [child for child in node if child.tag == name]


def text_of(node: ET.Element | None, name: str, default: str | None = None) -> str | None:
    child = find(node, name)
    if child is None or child.text is None:
        return default
    return child.text


def int_of(node: ET.Element | None, name: str, default: int | None = None) -> int | None:
    value = text_of(node, name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def bool_of(node: ET.Element | None, name: str, default: bool = False) -> bool:
    value = text_of(node, name)
    if value is None:
        return default
    return value.strip().lower() == "true"


def parse_time(value: str | None) -> datetime | None:
    """Parse both ISO-8601 (ListObjects) and RFC 1123 (HEAD) timestamps."""
    if not value:
        return None
    text = value.strip()
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def clean_etag(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip().strip('"')


@dataclass(slots=True)
class Bucket:
    name: str
    creation_date: datetime | None = None


@dataclass(slots=True)
class ObjectInfo:
    key: str
    size: int = 0
    etag: str | None = None
    last_modified: datetime | None = None
    storage_class: str | None = None
    content_type: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)
    cache_control: str | None = None
    content_encoding: str | None = None
    version_id: str | None = None

    @property
    def is_dir(self) -> bool:
        return self.key.endswith("/") and self.size == 0


@dataclass(slots=True)
class ListPage:
    objects: list[ObjectInfo] = field(default_factory=list)
    prefixes: list[str] = field(default_factory=list)
    is_truncated: bool = False
    next_token: str | None = None
    key_count: int = 0
    delimiter: str | None = None
    prefix: str | None = None


@dataclass(slots=True)
class Part:
    number: int
    size: int
    etag: str | None
    last_modified: datetime | None = None


@dataclass(slots=True)
class PartList:
    parts: list[Part] = field(default_factory=list)
    is_truncated: bool = False
    next_marker: int | None = None
    storage_class: str | None = None


@dataclass(slots=True)
class Upload:
    key: str
    upload_id: str
    initiated: datetime | None = None
    storage_class: str | None = None


@dataclass(slots=True)
class DeleteResult:
    key: str
    code: str | None = None
    message: str | None = None

    @property
    def ok(self) -> bool:
        return not self.code


@dataclass(slots=True)
class CopyResult:
    etag: str | None = None
    last_modified: datetime | None = None


def parse_list_objects(data: bytes) -> ListPage:
    root = parse_xml(data)
    page = ListPage(
        is_truncated=bool_of(root, "IsTruncated"),
        next_token=text_of(root, "NextContinuationToken"),
        key_count=int_of(root, "KeyCount", 0) or 0,
        delimiter=text_of(root, "Delimiter"),
        prefix=text_of(root, "Prefix"),
    )
    for node in findall(root, "Contents"):
        page.objects.append(
            ObjectInfo(
                key=text_of(node, "Key", "") or "",
                size=int_of(node, "Size", 0) or 0,
                etag=clean_etag(text_of(node, "ETag")),
                last_modified=parse_time(text_of(node, "LastModified")),
                storage_class=text_of(node, "StorageClass"),
            )
        )
    for node in findall(root, "CommonPrefixes"):
        prefix = text_of(node, "Prefix")
        if prefix:
            page.prefixes.append(prefix)
    return page


def parse_buckets(data: bytes) -> list[Bucket]:
    root = parse_xml(data)
    if root is None:
        return []
    # Real responses nest the list: <ListAllMyBucketsResult><Buckets><Bucket>…
    container = find(root, "Buckets")
    if container is None:
        container = root
    out: list[Bucket] = []
    for node in findall(container, "Bucket"):
        name = text_of(node, "Name")
        if name:
            out.append(Bucket(name, parse_time(text_of(node, "CreationDate"))))
    return out


def parse_upload_id(data: bytes) -> str:
    root = parse_xml(data)
    upload_id = text_of(root, "UploadId")
    if not upload_id:
        raise ValueError("multipart response missing UploadId")
    return upload_id


def parse_parts(data: bytes) -> PartList:
    root = parse_xml(data)
    result = PartList(
        is_truncated=bool_of(root, "IsTruncated"),
        next_marker=int_of(root, "NextPartNumberMarker"),
        storage_class=text_of(root, "StorageClass"),
    )
    for node in findall(root, "Part"):
        result.parts.append(
            Part(
                number=int_of(node, "PartNumber", 0) or 0,
                size=int_of(node, "Size", 0) or 0,
                etag=clean_etag(text_of(node, "ETag")),
                last_modified=parse_time(text_of(node, "LastModified")),
            )
        )
    return result


def parse_uploads(data: bytes) -> tuple[list[Upload], bool, str | None, str | None]:
    root = parse_xml(data)
    uploads: list[Upload] = []
    for node in findall(root, "Upload"):
        key = text_of(node, "Key")
        upload_id = text_of(node, "UploadId")
        if key and upload_id:
            uploads.append(
                Upload(key, upload_id, parse_time(text_of(node, "Initiated")),
                       text_of(node, "StorageClass"))
            )
    return (
        uploads,
        bool_of(root, "IsTruncated"),
        text_of(root, "NextKeyMarker"),
        text_of(root, "NextUploadIdMarker"),
    )


def parse_delete_result(data: bytes) -> list[DeleteResult]:
    root = parse_xml(data)
    results: list[DeleteResult] = []
    for node in findall(root, "Deleted"):
        key = text_of(node, "Key")
        if key is not None:
            results.append(DeleteResult(key))
    for node in findall(root, "Error"):
        results.append(
            DeleteResult(text_of(node, "Key", "") or "", text_of(node, "Code"),
                         text_of(node, "Message"))
        )
    return results


def parse_copy_result(data: bytes) -> CopyResult:
    root = parse_xml(data)
    return CopyResult(clean_etag(text_of(root, "ETag")),
                      parse_time(text_of(root, "LastModified")))


def parse_error_body(data: bytes) -> tuple[str | None, str | None]:
    root = parse_xml(data)
    if root is None:
        return None, None
    code = text_of(root, "Code")
    message = text_of(root, "Message")
    return code, message
