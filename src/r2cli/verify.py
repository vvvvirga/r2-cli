"""Integrity verification: full byte comparison or sampled windows.

R2 has no versioning, so "is the object on R2 identical to my file?" is a real
question worth answering cheaply. Full mode compares streamed bytes and both
SHA-256 digests; sampled mode fetches N one-MiB windows at deterministic offsets.
"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass, field

from .client import R2Client
from .errors import R2Error, VerificationError
from .util import human_bytes

WINDOW = 1024 * 1024


@dataclass(slots=True)
class VerifyResult:
    match: bool
    key: str
    local: str
    remote_size: int
    local_size: int
    etag: str | None
    sha256_local: str | None = None
    sha256_remote: str | None = None
    windows_checked: int = 0
    mismatches: list[dict] = field(default_factory=list)
    reason: str | None = None
    elapsed: float = 0.0

    def to_dict(self) -> dict:
        return {
            "match": self.match, "key": self.key, "local": self.local,
            "remote_size": self.remote_size, "local_size": self.local_size,
            "etag": self.etag, "sha256_local": self.sha256_local,
            "sha256_remote": self.sha256_remote,
            "windows_checked": self.windows_checked,
            "mismatches": self.mismatches, "reason": self.reason,
            "elapsed_seconds": round(self.elapsed, 2),
        }


def window_offsets(size: int, count: int, window: int = WINDOW) -> list[tuple[int, int]]:
    """Deterministic sample windows: first, last and evenly spaced ones in between."""
    window = min(window, size) if size else 0
    if size == 0 or count <= 0:
        return []
    if size <= window:
        return [(0, size)]
    if count == 1:
        return [(0, window)]
    span = size - window
    offsets = sorted({round(i * span / (count - 1)) for i in range(count)})
    return [(off, off + window - 1) for off in offsets]


def verify_file(client: R2Client, local_path: str, key: str, *,
                sample: int = 0, progress_factory=None) -> VerifyResult:
    started = time.monotonic()
    if not os.path.isfile(local_path):
        raise R2Error(f"本地文件不存在: {local_path}", code="LocalNotFound")
    local_size = os.path.getsize(local_path)
    info = client.head_object(key)
    result = VerifyResult(
        match=False, key=key, local=local_path, remote_size=info.size,
        local_size=local_size, etag=info.etag,
    )
    if local_size != info.size:
        result.reason = "size mismatch"
        result.elapsed = time.monotonic() - started
        return result

    if info.size == 0:
        result.match = True
        result.sha256_local = result.sha256_remote = hashlib.sha256(b"").hexdigest()
        result.elapsed = time.monotonic() - started
        return result

    if sample and sample > 0:
        _verify_windows(client, local_path, key, info.size, sample, result, progress_factory)
    else:
        _verify_full(client, local_path, key, info.size, result, progress_factory)
    result.elapsed = time.monotonic() - started
    return result


def _verify_full(client, local_path, key, size, result, progress_factory):
    progress = progress_factory(f"verify {key}", size) if progress_factory else None
    local_hash = hashlib.sha256()
    remote_hash = hashlib.sha256()
    offset = 0
    resp = client.get_object(key)
    try:
        with open(local_path, "rb") as fh:
            for chunk in resp.iter_chunks(WINDOW):
                local_chunk = fh.read(len(chunk))
                if local_chunk != chunk:
                    result.mismatches.append({
                        "offset": offset,
                        "length": len(chunk),
                        "note": "first differing window",
                    })
                    result.reason = "content mismatch"
                    break
                local_hash.update(local_chunk)
                remote_hash.update(chunk)
                offset += len(chunk)
                if progress:
                    progress.update(len(chunk))
    finally:
        resp.close()
        if progress:
            progress.finish()
    result.windows_checked = 0
    result.sha256_local = local_hash.hexdigest()
    result.sha256_remote = remote_hash.hexdigest()
    result.match = not result.mismatches and offset == size


def _verify_windows(client, local_path, key, size, sample, result, progress_factory):
    windows = window_offsets(size, sample)
    progress = progress_factory(f"verify {key} (sample {len(windows)})",
                                sum(end - start + 1 for start, end in windows)) \
        if progress_factory else None
    with open(local_path, "rb") as fh:
        for start, end in windows:
            resp = client.get_object(key, range_header=f"bytes={start}-{end}")
            try:
                remote = resp.read()
            finally:
                resp.close()
            fh.seek(start)
            local = fh.read(end - start + 1)
            if local != remote:
                result.mismatches.append({"offset": start, "length": len(remote)})
            if progress:
                progress.update(end - start + 1)
    if progress:
        progress.finish()
    result.windows_checked = len(windows)
    result.match = not result.mismatches


def enforce(verify: VerifyResult) -> None:
    if not verify.match:
        detail = verify.reason or f"{len(verify.mismatches)} window(s) differ"
        raise VerificationError(
            f"校验失败：{verify.key} 与 {verify.local} 不一致（{detail}，"
            f"remote={human_bytes(verify.remote_size)} local={human_bytes(verify.local_size)}）",
            hint="重传该对象，或用 `r2-cli verify` 的抽样模式定位差异窗口。",
        )
