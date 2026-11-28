from __future__ import annotations

import pytest

from r2cli import signer
from r2cli.signer import Credentials
from r2cli.util import EMPTY_SHA256, encode_copy_source, encode_object_key

# AWS "Example: GET Object" from the SigV4 documentation. If our canonical
# request differs in any byte, this signature will not match.
AWS_CREDS = Credentials("AKIAIOSFODNN7EXAMPLE",
                        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
AWS_VECTOR = {
    "method": "GET",
    "uri": "/test.txt",
    "amz_date": "20130524T000000Z",
    "region": "us-east-1",
    "headers": {
        "host": "examplebucket.s3.amazonaws.com",
        "range": "bytes=0-9",
        "x-amz-content-sha256": EMPTY_SHA256,
        "x-amz-date": "20130524T000000Z",
    },
    "signature": "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
}


def test_aws_documented_vector():
    header, _ = signer.authorization(
        AWS_CREDS, AWS_VECTOR["method"], AWS_VECTOR["uri"], None,
        dict(AWS_VECTOR["headers"]), EMPTY_SHA256,
        amzdt=AWS_VECTOR["amz_date"], region=AWS_VECTOR["region"],
    )
    assert AWS_VECTOR["signature"] in header
    assert "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date" in header
    assert "Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request" in header


def test_empty_payload_hash_is_sha256_of_empty_string():
    assert EMPTY_SHA256 == ("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495"
                            "991b7852b855")


@pytest.mark.parametrize("key,expected", [
    ("示例.zip", "%E7%A4%BA%E4%BE%8B.zip"),
    ("a b/c+d.txt", "a%20b/c%2Bd.txt"),
    ("already~safe_-.", "already~safe_-."),
    ("100%/x", "100%25/x"),
])
def test_object_key_encoding(key, expected):
    assert encode_object_key(key) == expected


def test_copy_source_encoding_keeps_slashes():
    assert encode_copy_source("demo", "示例 1/2.zip") == (
        "/demo/%E7%A4%BA%E4%BE%8B%201/2.zip")


def test_query_encoding_and_sorting():
    query = [("prefix", "a b"), ("uploads", None), ("partNumber", 2)]
    assert signer.canonical_query_string(query) == "partNumber=2&prefix=a%20b&uploads="


def test_presign_signs_only_host_and_encodes_signature():
    url = signer.presign(AWS_CREDS, "GET", "https", "acct.r2.cloudflarestorage.com",
                         "/b/k.txt", expires=600)
    assert url.startswith("https://acct.r2.cloudflarestorage.com/b/k.txt?X-Amz-Algorithm=")
    assert "X-Amz-SignedHeaders=host" in url
    assert "X-Amz-Expires=600" in url
    assert "X-Amz-Signature=" in url
    other = signer.presign(AWS_CREDS, "GET", "https", "acct.r2.cloudflarestorage.com",
                           "/b/k.txt", expires=601)
    assert other != url


def test_presign_rejects_absurd_expiry():
    with pytest.raises(ValueError):
        signer.presign(AWS_CREDS, "GET", "https", "h", "/k", expires=604801)
