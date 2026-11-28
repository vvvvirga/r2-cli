from __future__ import annotations

import pytest

from r2cli.errors import R2Error


def test_put_head_get_roundtrip_with_chinese_key(client):
    key = "示例/第 1 章+附录.txt"
    data = "内容 content".encode()
    client.put_object(key, data, content_type="text/plain; charset=utf-8",
                      metadata={"sha256": "abc123", "origin": "test"})

    info = client.head_object(key)
    assert info.size == len(data)
    assert info.content_type.startswith("text/plain")
    assert info.metadata["sha256"] == "abc123"
    assert info.etag
    # R2 returns an RFC 1123 date on HEAD; it must parse like the ISO one in listings.
    assert info.last_modified is not None

    resp = client.get_object(key)
    try:
        assert resp.read() == data
    finally:
        resp.close()


def test_range_get_returns_206_and_slice(client):
    client.put_object("range.txt", b"0123456789")
    resp = client.get_object("range.txt", range_header="bytes=2-5")
    try:
        assert resp.status == 206
        assert resp.read() == b"2345"
        assert resp.header("content-range") == "bytes 2-5/10"
    finally:
        resp.close()


def test_list_objects_v2_with_prefix_and_delimiter(client):
    for key in ["docs/a.txt", "docs/b.txt", "docs/sub/c.txt", "other.txt"]:
        client.put_object(key, key.encode())

    page = client.list_objects_v2("docs/", delimiter="/")
    assert [o.key for o in page.objects] == ["docs/a.txt", "docs/b.txt"]
    assert page.prefixes == ["docs/sub/"]

    flat = client.list_objects_v2("")
    assert len(flat.objects) == 4


def test_list_pagination(client):
    for index in range(5):
        client.put_object(f"k{index}", b"x")
    page = client.list_objects_v2("", max_keys=2)
    assert page.is_truncated and len(page.objects) == 2
    second = client.list_objects_v2("", max_keys=2,
                                    continuation_token=page.next_token)
    assert second.objects[0].key == "k2"


def test_delete_objects_batch(client, fake_s3):
    for key in ("a", "b", "c"):
        client.put_object(key, b"1")
    results = client.delete_objects(["a", "b"])
    assert all(r.ok for r in results)
    assert set(fake_s3.store.objects("demo")) == {"c"}
    request = fake_s3.store.requests[-1]
    assert "content-md5" in request["headers"]


def test_multipart_roundtrip_and_list_parts(client, fake_s3):
    key = "big.bin"
    upload_id = client.create_multipart(key, content_type="application/octet-stream")
    part1 = b"A" * 1024
    part2 = b"B" * 512
    client.upload_part(key, upload_id, 1, part1)
    client.upload_part(key, upload_id, 2, part2)

    listed = client.list_parts(key, upload_id)
    assert [p.number for p in listed.parts] == [1, 2]
    assert listed.parts[1].size == 512

    result = client.complete_multipart(key, upload_id, listed.parts)
    assert result.etag and result.etag.endswith("-2")

    resp = client.get_object(key)
    try:
        assert resp.read() == part1 + part2
    finally:
        resp.close()
    assert key not in [u.key for u in fake_s3.store.uploads.values()]


def test_abort_multipart(client, fake_s3):
    upload_id = client.create_multipart("abort.bin")
    client.upload_part("abort.bin", upload_id, 1, b"x" * 10)
    client.abort_multipart("abort.bin", upload_id)
    assert upload_id not in fake_s3.store.uploads
    with pytest.raises(R2Error):
        client.list_parts("abort.bin", upload_id)


def test_copy_object_can_replace_metadata(client):
    client.put_object("src.txt", b"payload", content_type="text/plain",
                      metadata={"origin": "src"})
    result = client.copy_object("src.txt", "dst.txt")
    assert result.etag
    copied = client.head_object("dst.txt")
    assert copied.metadata["origin"] == "src"

    client.copy_object("src.txt", "dst2.txt", replace_metadata=True,
                       metadata={"origin": "replaced"}, content_type="text/csv")
    replaced = client.head_object("dst2.txt")
    assert replaced.metadata["origin"] == "replaced"
    assert replaced.content_type.startswith("text/csv")


def test_bucket_lifecycle(client, fake_s3):
    assert client.create_bucket("fresh") is None
    assert "fresh" in fake_s3.store.buckets
    assert client.get_bucket_location("fresh") == "auto"
    assert "fresh" in [b.name for b in client.list_buckets()]
    client.delete_bucket("fresh")
    assert "fresh" not in fake_s3.store.buckets


def test_delete_non_empty_bucket_is_refused(client):
    client.put_object("keep.txt", b"x")
    with pytest.raises(R2Error) as excinfo:
        client.delete_bucket()
    assert excinfo.value.status == 409
    assert excinfo.value.code == "BucketNotEmpty"


def test_cors_roundtrip(client):
    xml = (
        b"<CORSConfiguration><CORSRule><AllowedOrigin>*</AllowedOrigin>"
        b"<AllowedMethod>PUT</AllowedMethod><AllowedMethod>GET</AllowedMethod>"
        b"<AllowedHeader>*</AllowedHeader></CORSRule></CORSConfiguration>"
    )
    with pytest.raises(R2Error) as missing:
        client.get_bucket_cors()
    assert missing.value.code == "NoSuchCORSConfiguration"

    client.put_bucket_cors(xml)
    assert client.get_bucket_cors() == xml
    client.delete_bucket_cors()
    with pytest.raises(R2Error):
        client.get_bucket_cors()


def test_lifecycle_roundtrip(client):
    xml = (
        b"<LifecycleConfiguration><Rule><ID>expire</ID><Status>Enabled</Status>"
        b"<Filter><Prefix>tmp/</Prefix></Filter><Expiration><Days>7</Days>"
        b"</Expiration></Rule></LifecycleConfiguration>"
    )
    with pytest.raises(R2Error) as missing:
        client.get_bucket_lifecycle()
    assert missing.value.code == "NoSuchLifecycleConfiguration"
    client.put_bucket_lifecycle(xml)
    assert client.get_bucket_lifecycle() == xml


def test_metadata_with_non_ascii_is_wire_safe(client):
    client.put_object("cn-meta.txt", b"x", metadata={"tag": "值"})
    info = client.head_object("cn-meta.txt")
    # latin-1 round-trip of UTF-8 bytes; at minimum it must not raise or vanish
    assert info.metadata["tag"]
