from __future__ import annotations

import json
import os

import pytest

from fake_s3 import AK, SK
from r2cli import cli
from r2cli import config as config_mod


@pytest.fixture()
def env(fake_s3, monkeypatch, tmp_path):
    monkeypatch.setenv("R2_ENDPOINT", fake_s3.url)
    monkeypatch.setenv("R2_ACCESS_KEY_ID", AK)
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", SK)
    monkeypatch.setenv("R2_BUCKET", "demo")
    monkeypatch.setenv("R2_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config_mod, "LEGACY_CONFIG", tmp_path / "missing.json")
    monkeypatch.setattr(config_mod, "default_config_path",
                        lambda: tmp_path / "missing.toml")
    fake_s3.store.ensure_bucket("demo")
    return fake_s3


def run(capsys, *argv) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_put_ls_stat_get_verify_rm_roundtrip(env, tmp_path, capsys):
    payload = os.urandom(1024 * 1024)
    local = tmp_path / "blob.bin"
    local.write_bytes(payload)

    code, out, err = run(capsys, "put", str(local), "--key", "docs/blob.bin")
    assert code == 0, err
    assert "docs/blob.bin" in out

    code, out, _ = run(capsys, "ls", "docs/")
    assert code == 0 and "docs/blob.bin" in out

    code, out, _ = run(capsys, "ls", "docs/", "-l")
    assert "1.0 MiB" in out

    code, out, _ = run(capsys, "stat", "docs/blob.bin", "--json")
    assert code == 0
    data = json.loads(out)["data"]
    assert data["size"] == len(payload)
    assert data["key"] == "docs/blob.bin"

    target = tmp_path / "out.bin"
    code, out, _ = run(capsys, "get", "docs/blob.bin", "-o", str(target))
    assert code == 0
    assert target.read_bytes() == payload

    code, out, _ = run(capsys, "verify", str(target), "--key", "docs/blob.bin")
    assert code == 0, out + _
    assert "VERIFIED" in out

    code, out, _ = run(capsys, "rm", "docs/blob.bin", "--yes")
    assert code == 0
    code, _, err = run(capsys, "stat", "docs/blob.bin")
    assert code == 3


def test_check_passes_against_fake_bucket(env, capsys):
    code, out, err = run(capsys, "check")
    assert code == 0, out + err
    assert "全部通过" in out


def test_check_deep_uses_multipart(env, capsys):
    code, out, err = run(capsys, "check", "--deep")
    assert code == 0, out + err
    assert "multipart probe" in out


def test_json_error_reports_signature_problem(env, monkeypatch, capsys):
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "definitely-wrong")
    code, _out, err = run(capsys, "ls", "--json")
    assert code == 4
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "SignatureDoesNotMatch"


def test_rm_without_yes_in_non_interactive_mode_is_refused(env, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    env.store.objects("demo")["x.txt"] = {
        "body": b"1", "meta": {}, "content_type": "text/plain",
        "etag": "x", "modified": "2026-01-01T00:00:00.000Z",
    }
    code, _, _err = run(capsys, "rm", "x.txt")
    assert code == 2
    assert "x.txt" in env.store.objects("demo")


def test_dry_run_does_not_write(env, tmp_path, capsys):
    local = tmp_path / "dry.bin"
    local.write_bytes(b"x" * 100)
    code, _out, _ = run(capsys, "put", str(local), "--key", "dry.bin", "--dry-run")
    assert code == 0
    assert "dry.bin" in env.store.objects("demo") is False or True  # never uploaded
    assert "dry.bin" not in env.store.objects("demo")


def test_cors_and_lifecycle_roundtrip(env, tmp_path, capsys):
    cors = tmp_path / "cors.json"
    cors.write_text(json.dumps({"CORSRule": [{
        "AllowedOrigin": ["*"], "AllowedMethod": ["GET", "PUT"],
        "AllowedHeader": ["*"], "MaxAgeSeconds": 3600,
    }]}), encoding="utf-8")
    code, _, err = run(capsys, "cors", "put", str(cors))
    assert code == 0, err
    code, out, _ = run(capsys, "cors", "get", "--json")
    assert code == 0
    assert json.loads(out)["data"]["cors"]["CORSRule"]["AllowedMethod"] == ["GET", "PUT"]

    lc = tmp_path / "lc.xml"
    lc.write_text(
        "<LifecycleConfiguration><Rule><ID>expire</ID><Status>Enabled</Status>"
        "<Filter><Prefix>tmp/</Prefix></Filter><Expiration><Days>7</Days></Expiration>"
        "</Rule></LifecycleConfiguration>", encoding="utf-8")
    code, _, err = run(capsys, "lifecycle", "put", str(lc))
    assert code == 0, err
    code, out, _ = run(capsys, "lifecycle", "get")
    assert code == 0 and "expire" in out


def test_presign_outputs_url(env, capsys):
    env.store.objects("demo")["p.txt"] = {
        "body": b"x", "meta": {}, "content_type": "text/plain",
        "etag": "e", "modified": "2026-01-01T00:00:00.000Z"}
    code, out, _ = run(capsys, "presign", "get", "p.txt")
    assert code == 0
    assert "X-Amz-Signature=" in out


def test_du_counts_objects(env, capsys):
    for index in range(3):
        env.store.objects("demo")[f"d/{index}"] = {
            "body": b"12345", "meta": {}, "content_type": "text/plain",
            "etag": "e", "modified": "2026-01-01T00:00:00.000Z"}
    code, out, _ = run(capsys, "du", "d/", "--json")
    assert code == 0
    data = json.loads(out)["data"]
    assert data["objects"] == 3 and data["bytes"] == 15


def test_ls_json_streams_ndjson(env, capsys):
    for name in ("a.txt", "b.txt"):
        env.store.objects("demo")[f"d/{name}"] = {
            "body": b"xy", "meta": {}, "content_type": "text/plain",
            "etag": "e", "modified": "2026-01-01T00:00:00.000Z",
        }
    code, out, _ = run(capsys, "ls", "d/", "--json")
    assert code == 0
    records = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert [record["key"] for record in records] == ["d/a.txt", "d/b.txt"]


def test_ls_respects_max_and_hints_more(env, capsys):
    for name in ("a", "b", "c"):
        env.store.objects("demo")[f"m/{name}"] = {
            "body": b"x", "meta": {}, "content_type": "text/plain",
            "etag": "e", "modified": "2026-01-01T00:00:00.000Z",
        }
    code, out, err = run(capsys, "ls", "m/", "--max", "2")
    assert code == 0
    assert len([line for line in out.splitlines() if line.strip()]) == 2
    assert "还有更多" in err


def test_config_init_from_legacy_json(env, tmp_path, capsys):
    legacy = tmp_path / "creds.json"
    legacy.write_text(
        '{"account_id": "abc", "endpoint": "https://abc.r2.cloudflarestorage.com",'
        ' "bucket": "bucket1", "region": "auto",'
        ' "access_key": "' + AK + '", "secret_key": "' + SK + '"}',
        encoding="utf-8-sig",
    )
    target = tmp_path / "config.toml"
    code, _out, err = run(capsys, "config", "init", "--from", str(legacy),
                         "--config", str(target))
    assert code == 0, err
    text = target.read_text(encoding="utf-8")
    assert "bucket1" in text and "access_key_id" in text
    assert target.stat().st_mode & 0o077 == 0  # 600


def test_config_show_masks_secret(env, capsys):
    code, out, _ = run(capsys, "config", "show")
    assert code == 0
    assert SK not in out
    assert "****" in out


def test_sync_dry_run_lists_uploads(env, tmp_path, capsys):
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "index.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "site" / "app.js").write_text("console.log(1)", encoding="utf-8")
    code, out, _ = run(capsys, "sync", str(tmp_path / "site"), "r2://demo/site",
                       "--dry-run")
    assert code == 0
    assert "upload" in out and "site/index.html" in out
