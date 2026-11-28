"""Download engine: resumable single stream, or parallel ranged segments."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from .client import R2Client
from .errors import R2Error
from .util import atomic_write_json, human_bytes

CHUNK = 1024 * 1024
SEGMENT_SIZE = 16 * 1024 * 1024


@dataclass(slots=True)
class DownloadReceipt:
    bucket: str
    key: str
    path: str
    size: int
    etag: str | None
    elapsed: float
    resumed_from: int = 0
    segments: int = 1

    def to_dict(self) -> dict:
        return {
            "bucket": self.bucket, "key": self.key, "path": self.path,
            "size": self.size, "etag": self.etag,
            "elapsed_seconds": round(self.elapsed, 2),
            "resumed_from": self.resumed_from, "segments": self.segments,
        }

    def summary(self) -> str:
        return f"{self.key} -> {self.path}  {human_bytes(self.size)}  {self.elapsed:.1f}s"


class Downloader:
    def __init__(self, client: R2Client, *, state_dir: Path, concurrency: int = 1,
                 resume: bool = True, progress_factory=None):
        self.client = client
        self.state_dir = Path(state_dir) / "downloads"
        self.concurrency = max(1, int(concurrency))
        self.resume = resume
        self.progress_factory = progress_factory

    # ------------------------------------------------------------------ public

    def download(self, key: str, dest: str | os.PathLike, *,
                 force: bool = True) -> DownloadReceipt:
        started = time.monotonic()
        info = self.client.head_object(key)
        dest = Path(dest)
        if dest.exists() and not force:
            raise R2Error(f"本地已存在 {dest}，加 --force 覆盖", code="LocalExists")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        progress = self.progress_factory(f"download {key}", info.size) \
            if self.progress_factory else None

        if self.concurrency > 1 and info.size > SEGMENT_SIZE:
            receipt = self._download_segmented(key, info, part, dest, progress, started)
        else:
            receipt = self._download_stream(key, info, part, dest, progress, started)
        if progress:
            progress.finish()
        return receipt

    def stream(self, key: str, sink) -> int:
        """Stream an object into a binary file-like object; returns bytes written."""
        resp = self.client.get_object(key)
        written = 0
        try:
            for chunk in resp.iter_chunks(CHUNK):
                sink.write(chunk)
                written += len(chunk)
        finally:
            resp.close()
        sink.flush()
        return written

    # ------------------------------------------------------------------ serial

    def _download_stream(self, key, info, part: Path, dest: Path, progress, started):
        received = 0
        resumed_from = 0
        meta_path = part.with_name(part.name + ".json")
        if self.resume and part.exists() and meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            if meta.get("etag") == info.etag and int(meta.get("size", -1)) == info.size:
                received = part.stat().st_size
                if 0 < received <= info.size:
                    resumed_from = received
                else:
                    received = 0
        if received == 0:
            part.write_bytes(b"")
        atomic_write_json(str(meta_path), {"etag": info.etag, "size": info.size,
                                           "key": key})
        if progress and received:
            progress.update(received)

        while received < info.size:
            range_header = f"bytes={received}-" if received else None
            resp = self.client.get_object(key, range_header=range_header)
            if range_header and resp.status != 206:
                resp.close()
                part.write_bytes(b"")
                received = 0
                continue
            try:
                with open(part, "ab") as fh:
                    for chunk in resp.iter_chunks(CHUNK):
                        fh.write(chunk)
                        received += len(chunk)
                        if progress:
                            progress.update(len(chunk))
            except R2Error as exc:
                if not exc.retryable:
                    raise
                if progress:
                    progress.note(f"retrying after {exc.code}")
                continue

        if part.stat().st_size != info.size:
            raise R2Error(
                f"下载长度不符：{part.stat().st_size} != {info.size}",
                code="IncompleteBody", retryable=True,
            )
        os.replace(part, dest)
        try:
            meta_path.unlink()
        except OSError:
            pass
        return DownloadReceipt(self.client.bucket(), key, str(dest), info.size,
                               info.etag, time.monotonic() - started,
                               resumed_from, 1)

    # -------------------------------------------------------------- segmented

    def _download_segmented(self, key, info, part: Path, dest: Path, progress, started):
        size = info.size
        seg_size = max(SEGMENT_SIZE, -(-size // (self.concurrency * 4)))
        segments = [i for i in range(-(-size // seg_size))]
        meta_path = part.with_name(part.name + ".json")
        done: set[int] = set()
        if self.resume and part.exists() and meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if meta.get("etag") == info.etag and int(meta.get("size", -1)) == size \
                        and int(meta.get("seg_size", -1)) == seg_size:
                    done = {int(i) for i in meta.get("done", [])}
            except (OSError, ValueError):
                done = set()
        if not part.exists() or not done:
            with open(part, "wb") as fh:
                fh.truncate(size)
        completed_bytes = sum(self._seg_len(i, seg_size, size) for i in done)
        atomic_write_json(str(meta_path), {"etag": info.etag, "size": size,
                                           "seg_size": seg_size, "done": sorted(done)})
        if progress and completed_bytes:
            progress.update(completed_bytes)

        done_lock = threading.Lock()
        write_lock = threading.Lock()

        def fetch(index: int) -> None:
            start = index * seg_size
            end = min(start + seg_size, size) - 1
            resp = self.client.clone().get_object(
                key, range_header=f"bytes={start}-{end}")
            payload = bytearray()
            try:
                for chunk in resp.iter_chunks(CHUNK):
                    payload.extend(chunk)
            finally:
                resp.close()
            if len(payload) != end - start + 1:
                raise R2Error(f"分段 {index} 长度不符", code="IncompleteBody",
                              retryable=True)
            with write_lock, open(part, "r+b") as fh:
                fh.seek(start)
                fh.write(payload)
            with done_lock:
                done.add(index)
                atomic_write_json(str(meta_path), {
                    "etag": info.etag, "size": size, "seg_size": seg_size,
                    "done": sorted(done),
                })
            if progress:
                progress.update(len(payload))

        pending = [i for i in segments if i not in done]
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            futures = {pool.submit(fetch, i): i for i in pending}
            for future in as_completed(futures):
                future.result()

        if part.stat().st_size != size:
            raise R2Error(f"下载后文件大小不符：{part.stat().st_size} != {size}",
                          code="IncompleteBody")
        os.replace(part, dest)
        try:
            meta_path.unlink()
        except OSError:
            pass
        return DownloadReceipt(self.client.bucket(), key, str(dest), size, info.etag,
                               time.monotonic() - started,
                               completed_bytes, len(segments))

    @staticmethod
    def _seg_len(index: int, seg_size: int, size: int) -> int:
        start = index * seg_size
        return min(seg_size, size - start)


def download_digest(client: R2Client, key: str) -> tuple[int, str]:
    """Stream an object and return (size, sha256) without touching disk."""
    resp = client.get_object(key)
    digest = hashlib.sha256()
    total = 0
    try:
        for chunk in resp.iter_chunks(CHUNK):
            digest.update(chunk)
            total += len(chunk)
    finally:
        resp.close()
    return total, digest.hexdigest()
