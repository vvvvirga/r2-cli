from __future__ import annotations

import hashlib

import pytest

from r2cli.client import R2Client
from r2cli.config import Settings
from r2cli.errors import R2Error
from r2cli.signer import Credentials


def test_head_bucket_reports_existence(client, fake_s3):
    fake_s3.store.ensure_bucket("demo")
    assert client.head_bucket() is True
    assert client.head_bucket("nope") is False


def test_bodyless_requests_send_no_content_length(client, fake_s3):
    fake_s3.store.ensure_bucket("demo")
    client.head_bucket()
    headers = fake_s3.store.requests[-1]["headers"]
    assert "content-length" not in headers
    assert headers["x-amz-content-sha256"]
    assert "host" in headers


def test_put_sends_length_and_payload_hash(client, fake_s3):
    client.put_object("a.txt", b"hello")
    headers = fake_s3.store.requests[-1]["headers"]
    assert headers["content-length"] == "5"
    assert headers["x-amz-content-sha256"] == hashlib.sha256(b"hello").hexdigest()


def test_retry_on_injected_500(client, fake_s3):
    fake_s3.store.ensure_bucket("demo")
    fake_s3.store.fail_queue = [500]
    assert client.head_bucket() is True
    assert len([r for r in fake_s3.store.requests if "demo" in r["path"]]) == 2


def test_short_read_is_an_error_not_truncated_data(client, fake_s3):
    body = b"x" * 4096
    client.put_object("short.bin", body)
    fake_s3.store.truncate_next = 1
    resp = client.get_object("short.bin")
    with pytest.raises(R2Error) as excinfo:
        resp.read()
    assert excinfo.value.code == "IncompleteBody"
    assert excinfo.value.retryable


def test_wrong_secret_fails_with_signature_mismatch(settings, fake_s3):
    fake_s3.store.ensure_bucket("demo")
    bad = Settings(
        endpoint=settings.endpoint,
        creds=Credentials(settings.creds.access_key, "wrong-secret"),
        bucket="demo",
        timeout=5,
        retries=0,
        proxy="none",
    )
    client = R2Client(bad)
    try:
        with pytest.raises(R2Error) as excinfo:
            client.list_objects_v2("")
    finally:
        client.close()
    assert excinfo.value.status == 403
    assert excinfo.value.code == "SignatureDoesNotMatch"
    assert excinfo.value.exit_code == 4


def test_unknown_access_key_is_distinguished(settings, fake_s3):
    fake_s3.store.ensure_bucket("demo")
    bad = Settings(
        endpoint=settings.endpoint,
        creds=Credentials("AKIAUNKNOWN", settings.creds.secret_key),
        bucket="demo", timeout=5, retries=0, proxy="none",
    )
    client = R2Client(bad)
    try:
        with pytest.raises(R2Error) as excinfo:
            client.list_objects_v2("")
    finally:
        client.close()
    assert excinfo.value.code == "InvalidAccessKeyId"


def test_conditional_put_returns_precondition_exit_code(client, fake_s3):
    client.put_object("exists.txt", b"one")
    with pytest.raises(R2Error) as excinfo:
        client.put_object("exists.txt", b"two", if_none_match="*")
    assert excinfo.value.status == 412
    assert excinfo.value.exit_code == 5


def test_presigned_url_works_against_the_server(client, fake_s3):
    import urllib.request

    client.put_object("presign/cn.txt", "内容".encode())
    url = client.presigned_url("GET", "presign/cn.txt", expires=300)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=10) as resp:
        assert resp.status == 200
        assert resp.read().decode("utf-8") == "内容"
