from __future__ import annotations

import os

import pytest

from r2cli.errors import R2Error
from r2cli.upload import Uploader, plan_upload
from r2cli.util import MIN_PART_SIZE


def test_plan_upload_thresholds():
    assert plan_upload(100).multipart is False
    plan = plan_upload(100 * 1024 * 1024, part_size_mb=32)
    assert plan.multipart and plan.part_count == 4
    assert plan.part_size == 32 * 1024 * 1024
    assert plan.last_part_size == 4 * 1024 * 1024


def test_plan_upload_respects_part_ceiling():
    huge = 5 * 1024 ** 4  # 5 TiB
    plan = plan_upload(huge, part_size_mb=5)
    assert plan.part_count <= 10_000
    assert plan.part_size >= MIN_PART_SIZE


def test_resume_reuses_already_uploaded_parts(settings, tmp_path):
    from r2cli.client import R2Client

    client = R2Client(settings)
    try:
        size = 12 * 1024 * 1024
        local = tmp_path / "big.bin"
        local.write_bytes(os.urandom(size))
        state_dir = tmp_path / "state"

        uploader = Uploader(client, state_dir=state_dir, part_size_mb=5)
        original = client.upload_part

        def flaky(key, upload_id, number, body, **kwargs):
            if number == 2:
                raise R2Error("injected part failure", status=500)
            return original(key, upload_id, number, body, **kwargs)

        client.upload_part = flaky  # type: ignore[method-assign]
        with pytest.raises(R2Error):
            uploader.upload(local, "resume.bin")
        client.upload_part = original  # type: ignore[method-assign]

        # The object must not be visible: multipart is atomic until Complete.
        with pytest.raises(R2Error):
            client.head_object("resume.bin")

        resume = Uploader(client, state_dir=state_dir, part_size_mb=5)
        receipt = resume.upload(local, "resume.bin")
        assert receipt.parts_total == 3
        assert receipt.parts_reused == 1
        assert receipt.parts_uploaded == 2

        resp = client.get_object("resume.bin")
        try:
            assert resp.read() == local.read_bytes()
        finally:
            resp.close()
    finally:
        client.close()


def test_no_clobber_puts_condition_on_complete(settings, tmp_path):
    from r2cli.client import R2Client

    client = R2Client(settings)
    try:
        client.put_object("exists.bin", b"original")
        local = tmp_path / "new.bin"
        local.write_bytes(b"y" * (6 * 1024 * 1024))
        uploader = Uploader(client, state_dir=tmp_path / "state", part_size_mb=5,
                            no_clobber=True)
        with pytest.raises(R2Error) as excinfo:
            uploader.upload(local, "exists.bin")
        assert excinfo.value.status == 412
        assert excinfo.value.exit_code == 5
        # The failed attempt must not leave an orphan upload behind.
        uploads, *_ = client.list_multipart_uploads()
        assert uploads == []
        resp = client.get_object("exists.bin")
        try:
            assert resp.read() == b"original"
        finally:
            resp.close()
    finally:
        client.close()


def test_single_put_and_multipart_agree(settings, tmp_path):
    from r2cli.client import R2Client

    client = R2Client(settings)
    try:
        small = tmp_path / "small.txt"
        small.write_bytes(b"hello world")
        receipt = Uploader(client, state_dir=tmp_path / "s1",
                           part_size_mb=5).upload(small, "small.txt")
        assert receipt.multipart is False and receipt.sha256

        big = tmp_path / "big.bin"
        big.write_bytes(os.urandom(6 * 1024 * 1024))
        receipt = Uploader(client, state_dir=tmp_path / "s2",
                           part_size_mb=5).upload(big, "big.bin")
        assert receipt.multipart is True
        assert receipt.etag.endswith("-2")
    finally:
        client.close()
