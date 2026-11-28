"""Multipart upload engine: planning, resumable state, atomic replace.

R2 semantics that shape this module (see DESIGN.md §7.2):
  * the object only becomes visible when CompleteMultipartUpload succeeds, so
    overwriting is atomic and "delete then upload" is never used;
  * ListParts is the source of truth when resuming -- local bookkeeping can lag;
  * a failed re-upload of a part number destroys the previous part, so a part
    must be re-sent in full;
  * conditional "create only if absent" belongs on Complete, not Create.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from .client import R2Client
from .errors import R2Error, UsageError
from .models import Part
from .util import (
    MAX_PART_SIZE,
    MAX_PARTS,
    MIN_PART_SIZE,
    SINGLE_PUT_LIMIT,
    atomic_write_json,
    content_type_for,
    hash_file,
    human_bytes,
    md5_b64,
    sha256_hex,
)

DEFAULT_PART_SIZE = 32 * 1024 * 1024
READ_CHUNK = 4 * 1024 * 1024


@dataclass(slots=True)
class UploadPlan:
    size: int
    part_size: int
    part_count: int
    multipart: bool

    @property
    def last_part_size(self) -> int:
        if not self.multipart:
            return self.size
        return self.size - self.part_size * (self.part_count - 1)


def plan_upload(size: int, part_size_mb: float | None = None) -> UploadPlan:
    part_size = DEFAULT_PART_SIZE if part_size_mb is None else int(part_size_mb * 1024 * 1024)
    part_size = max(MIN_PART_SIZE, min(MAX_PART_SIZE, part_size))
    if size <= part_size and size <= SINGLE_PUT_LIMIT:
        return UploadPlan(size, part_size, 1, False)
    part_count = max(1, -(-size // part_size))
    if part_count > MAX_PARTS:
        # Grow the part size so the 10 000-part ceiling is never exceeded.
        part_size = max(MIN_PART_SIZE, -(-size // MAX_PARTS))
        part_count = max(1, -(-size // part_size))
    return UploadPlan(size, part_size, part_count, True)


@dataclass(slots=True)
class UploadReceipt:
    bucket: str
    key: str
    size: int
    etag: str | None
    sha256: str | None
    elapsed: float
    multipart: bool
    parts_total: int = 1
    parts_uploaded: int = 1
    parts_reused: int = 0
    upload_id: str | None = None
    local: str | None = None
    resumed: bool = False

    def to_dict(self) -> dict:
        return {
            "bucket": self.bucket,
            "key": self.key,
            "size": self.size,
            "etag": self.etag,
            "sha256": self.sha256,
            "elapsed_seconds": round(self.elapsed, 2),
            "multipart": self.multipart,
            "parts_total": self.parts_total,
            "parts_uploaded": self.parts_uploaded,
            "parts_reused": self.parts_reused,
            "upload_id": self.upload_id,
            "local": self.local,
            "resumed": self.resumed,
        }

    def summary(self) -> str:
        bits = [f"{self.key}", human_bytes(self.size), f"{self.elapsed:.1f}s"]
        if self.multipart:
            bits.append(f"parts={self.parts_total} (reused {self.parts_reused})")
        if self.etag:
            bits.append(f"etag={self.etag}")
        return "  ".join(bits)


@dataclass
class ResumeState:
    endpoint: str
    bucket: str
    key: str
    upload_id: str
    size: int
    mtime_ns: int
    part_size: int
    parts: dict[int, dict] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "version": 1,
            "endpoint": self.endpoint,
            "bucket": self.bucket,
            "key": self.key,
            "upload_id": self.upload_id,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "part_size": self.part_size,
            "parts": {str(k): v for k, v in self.parts.items()},
        }

    @classmethod
    def from_json(cls, data: dict) -> ResumeState:
        return cls(
            endpoint=data["endpoint"],
            bucket=data["bucket"],
            key=data["key"],
            upload_id=data["upload_id"],
            size=int(data["size"]),
            mtime_ns=int(data["mtime_ns"]),
            part_size=int(data["part_size"]),
            parts={int(k): v for k, v in (data.get("parts") or {}).items()},
        )


class Uploader:
    def __init__(
        self,
        client: R2Client,
        *,
        state_dir: Path,
        part_size_mb: float | None = None,
        concurrency: int = 1,
        resume: bool = True,
        no_clobber: bool = True,
        sha_policy: str = "auto",
        progress_factory=None,
    ):
        self.client = client
        self.state_dir = Path(state_dir) / "uploads"
        self.part_size_mb = part_size_mb
        self.concurrency = max(1, int(concurrency))
        self.resume = resume
        self.no_clobber = no_clobber
        self.sha_policy = sha_policy
        self.progress_factory = progress_factory
        self._lock = threading.Lock()

    # ----------------------------------------------------------------- helpers

    def _state_path(self, key: str, size: int, mtime_ns: int) -> Path:
        digest = hashlib.sha1(
            f"{self.client.settings.endpoint.base_url}|{self.client.bucket()}|{key}".encode()
        ).hexdigest()[:16]
        return self.state_dir / f"{digest}-{size}-{mtime_ns:x}.json"

    def _load_state(self, key: str, size: int, mtime_ns: int) -> ResumeState | None:
        path = self._state_path(key, size, mtime_ns)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            state = ResumeState.from_json(data)
        except (OSError, ValueError, KeyError):
            return None
        if state.size != size or state.mtime_ns != mtime_ns:
            return None
        return state

    def _save_state(self, state: ResumeState) -> None:
        atomic_write_json(str(self._state_path(state.key, state.size, state.mtime_ns)),
                          state.to_json())

    def _drop_state(self, state: ResumeState) -> None:
        try:
            self._state_path(state.key, state.size, state.mtime_ns).unlink()
        except OSError:
            pass

    # ------------------------------------------------------------------ public

    def upload(
        self,
        local_path: str | os.PathLike,
        key: str | None = None,
        *,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
        wait_stable: float = 0.0,
        storage_class: str | None = None,
    ) -> UploadReceipt:
        started = time.monotonic()
        path = Path(local_path)
        if not path.is_file():
            raise UsageError(f"本地文件不存在: {path}")
        key = key or path.name

        if wait_stable > 0:
            self._wait_stable(path, wait_stable)

        stat = path.stat()
        size = stat.st_size
        plan = plan_upload(size, self.part_size_mb)
        metadata = dict(metadata or {})
        progress = self.progress_factory(f"upload {key}", size) if self.progress_factory else None

        if not plan.multipart:
            body = path.read_bytes()
            if len(body) != size:
                raise R2Error(f"读取 {path} 时长度变化（{len(body)} != {size}）",
                              code="LocalReadError")
            digest = sha256_hex(body) if self.sha_policy != "never" else None
            if digest and "sha256" not in metadata:
                metadata["sha256"] = digest
            info = self.client.put_object(
                key, body,
                content_type=content_type or content_type_for(str(path)),
                metadata=metadata or None,
                storage_class=storage_class,
                if_none_match="*" if self.no_clobber else None,
                progress=(progress.update if progress else None),
            )
            if progress:
                progress.finish()
            return UploadReceipt(
                bucket=self.client.bucket(), key=key, size=size, etag=info.etag,
                sha256=digest, elapsed=time.monotonic() - started, multipart=False,
                local=str(path), parts_total=1, parts_uploaded=1,
            )

        return self._upload_multipart(
            path, key, size, stat.st_mtime_ns, plan,
            content_type=content_type or content_type_for(str(path)),
            metadata=metadata, storage_class=storage_class,
            progress=progress, started=started,
        )

    # --------------------------------------------------------------- multipart

    def _upload_multipart(self, path: Path, key: str, size: int, mtime_ns: int,
                          plan: UploadPlan, *, content_type, metadata, storage_class,
                          progress, started) -> UploadReceipt:
        state = self._load_state(key, size, mtime_ns) if self.resume else None
        resumed = state is not None
        if state is None:
            upload_id = self.client.create_multipart(
                key, content_type=content_type, metadata=metadata or None,
                storage_class=storage_class,
            )
            state = ResumeState(
                endpoint=self.client.settings.endpoint.base_url,
                bucket=self.client.bucket(), key=key, upload_id=upload_id,
                size=size, mtime_ns=mtime_ns, part_size=plan.part_size, parts={},
            )
            self._save_state(state)
        else:
            self._reconcile(state, key)

        reusable = {number: info for number, info in state.parts.items()}
        if progress:
            progress.update(sum(int(info["size"]) for info in reusable.values()))

        pending = [n for n in range(1, plan.part_count + 1) if n not in reusable]
        uploader = self._PartUploader(self, path, key, state, plan, progress)

        if self.concurrency > 1 and len(pending) > 1:
            with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
                futures = {pool.submit(uploader.send, n): n for n in pending}
                for future in as_completed(futures):
                    future.result()
        else:
            for number in pending:
                uploader.send(number)

        parts = [
            Part(number=n, size=int(state.parts[n]["size"]), etag=state.parts[n]["etag"])
            for n in range(1, plan.part_count + 1)
        ]
        if len(parts) != plan.part_count:
            raise R2Error(f"分片不完整：期望 {plan.part_count} 片，实际 {len(parts)} 片",
                          code="IncompleteUpload", retryable=False)
        try:
            result = self.client.complete_multipart(
                key, state.upload_id, parts,
                if_none_match="*" if self.no_clobber else None,
            )
        except R2Error as exc:
            if exc.status == 412:
                self.client.abort_multipart(key, state.upload_id)
                self._drop_state(state)
                raise
            raise

        # Recompute the whole-file digest unless every byte was read this run.
        reused = len(reusable)
        sha = None
        if self.sha_policy in ("auto", "always"):
            if reused == 0 and self.concurrency == 1:
                sha = uploader.digest.hexdigest() if uploader.digest else None
            elif self.sha_policy == "always":
                sha = hash_file(str(path))
        self._drop_state(state)
        if progress:
            progress.finish()

        return UploadReceipt(
            bucket=self.client.bucket(), key=key, size=size,
            etag=result.etag, sha256=sha, elapsed=time.monotonic() - started,
            multipart=True, parts_total=plan.part_count,
            parts_uploaded=len(pending), parts_reused=reused,
            upload_id=state.upload_id, local=str(path), resumed=resumed,
        )

    def _reconcile(self, state: ResumeState, key: str) -> None:
        """Trust ListParts over local bookkeeping."""
        server: dict[int, Part] = {}
        marker = None
        while True:
            listing = self.client.list_parts(key, state.upload_id,
                                             part_number_marker=marker)
            for part in listing.parts:
                server[part.number] = part
            if not listing.is_truncated:
                break
            marker = listing.next_marker
        cleaned: dict[int, dict] = {}
        for number, info in state.parts.items():
            remote = server.get(number)
            if remote and remote.size == int(info.get("size", -1)) and \
                    (remote.etag or "") == (info.get("etag") or ""):
                cleaned[number] = info
        state.parts = cleaned
        self._save_state(state)

    def _wait_stable(self, path: Path, quiet_for: float) -> None:
        deadline = time.monotonic() + max(quiet_for * 10, 30)
        last = None
        stable_since = None
        while time.monotonic() < deadline:
            try:
                stat = path.stat()
            except OSError as exc:
                raise UsageError(f"无法读取 {path}: {exc}") from exc
            signature = (stat.st_size, stat.st_mtime_ns)
            if signature == last:
                if stable_since is None:
                    stable_since = time.monotonic()
                elif time.monotonic() - stable_since >= quiet_for:
                    return
            else:
                last = signature
                stable_since = None
            time.sleep(min(1.0, quiet_for))
        raise R2Error(f"{path} 在 {quiet_for}s 内仍在变化，拒绝上传半成品",
                      code="FileStillChanging")

    # ------------------------------------------------------------------ parts

    class _PartUploader:
        def __init__(self, owner: Uploader, path: Path, key: str, state: ResumeState,
                     plan: UploadPlan, progress):
            self.owner = owner
            self.path = path
            self.key = key
            self.state = state
            self.plan = plan
            self.progress = progress
            self.digest = hashlib.sha256() if owner.sha_policy != "never" else None
            self._digest_lock = threading.Lock()
            self._sequential = threading.current_thread() is threading.main_thread()

        def send(self, number: int) -> None:
            start = (number - 1) * self.plan.part_size
            length = min(self.plan.part_size, self.state.size - start)
            with open(self.path, "rb") as fh:
                fh.seek(start)
                body = fh.read(length)
            if len(body) != length:
                raise R2Error(
                    f"本地文件在读取第 {number} 片时变短（{len(body)} != {length}）",
                    code="LocalReadError",
                )
            client = self.owner.client
            if self.owner.concurrency > 1:
                client = self.owner.client.clone()
            try:
                part = client.upload_part(
                    self.key, self.state.upload_id, number, body,
                    payload_hash=sha256_hex(body), content_md5=md5_b64(body),
                    progress=(self.progress.update if self.progress else None),
                )
            finally:
                if client is not self.owner.client:
                    client.close()
            with self.owner._lock:
                self.state.parts[number] = {
                    "size": len(body),
                    "etag": part.etag,
                    "md5": md5_b64(body),
                }
                self.owner._save_state(self.state)
            if self.digest is not None:
                with self._digest_lock:
                    self.digest.update(body)
