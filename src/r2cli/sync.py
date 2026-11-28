"""Directory synchronisation between a local tree and an R2 prefix.

Deliberately conservative: size is the comparison key, deletions only happen with
--delete, and every action is printable with --dry-run before anything mutates.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .client import R2Client
from .output import Printer
from .upload import Uploader

SKIP_NAMES = {".git", ".DS_Store", "node_modules", "__pycache__"}


@dataclass(slots=True)
class SyncAction:
    kind: str            # "upload" | "delete"
    key: str
    local: str | None = None
    size: int = 0
    reason: str = ""

    def describe(self) -> str:
        if self.kind == "upload":
            return f"upload  {self.local} -> {self.key}  ({self.size} bytes, {self.reason})"
        return f"delete  {self.key}  ({self.size} bytes, {self.reason})"


def normalize_prefix(prefix: str) -> str:
    if not prefix:
        return ""
    return prefix if prefix.endswith("/") else prefix + "/"


def list_remote(client: R2Client, prefix: str) -> dict:
    remote = {}
    token = None
    while True:
        page = client.list_objects_v2(prefix, max_keys=1000, continuation_token=token)
        for obj in page.objects:
            remote[obj.key] = obj
        if not page.is_truncated or not page.next_token:
            break
        token = page.next_token
    return remote


def scan_local(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_NAMES)
        for name in filenames:
            if name in SKIP_NAMES:
                continue
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            if _skip(rel):
                continue
            files[rel] = path
    return files


def _skip(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return (name.startswith(".r2cli-") or name.endswith((".part", ".part.json")))


def build_plan(remote: dict, local: dict[str, Path], prefix: str, *,
               delete: bool = False, force: bool = False) -> list[SyncAction]:
    prefix = normalize_prefix(prefix)
    actions: list[SyncAction] = []
    for rel, path in sorted(local.items()):
        key = prefix + rel
        size = path.stat().st_size
        current = remote.get(key)
        if current is None:
            actions.append(SyncAction("upload", key, str(path), size, "missing remotely"))
        elif current.size != size:
            actions.append(SyncAction("upload", key, str(path), size,
                                      f"size {current.size} -> {size}"))
        elif force:
            actions.append(SyncAction("upload", key, str(path), size, "forced"))
    if delete:
        local_keys = {prefix + rel for rel in local}
        for key, obj in sorted(remote.items()):
            if key not in local_keys:
                actions.append(SyncAction("delete", key, None, obj.size,
                                          "missing locally"))
    return actions


def apply_plan(client: R2Client, actions: list[SyncAction], prefix: str, *,
               state_dir: Path, concurrency: int = 1, progress_factory=None,
               printer: Printer | None = None) -> dict:
    uploader = Uploader(
        client, state_dir=state_dir, concurrency=concurrency,
        no_clobber=False, sha_policy="auto", progress_factory=progress_factory,
    )
    uploaded, deleted, failures = 0, 0, []
    for action in actions:
        if action.kind != "upload":
            continue
        if printer:
            printer.detail(f"upload {action.local} -> {action.key}")
        try:
            uploader.upload(action.local, action.key)
            uploaded += 1
        except Exception as exc:  # keep going; report at the end
            failures.append({"action": action.describe(), "error": str(exc)})

    to_delete = [a.key for a in actions if a.kind == "delete"]
    for start in range(0, len(to_delete), 1000):
        chunk = to_delete[start:start + 1000]
        for result in client.delete_objects(chunk):
            if result.ok:
                deleted += 1
            else:
                failures.append({"action": f"delete {result.key}",
                                 "error": f"{result.code} {result.message or ''}".strip()})
    return {"uploaded": uploaded, "deleted": deleted, "failures": failures,
            "planned": len(actions)}
