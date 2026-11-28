"""Core object commands: check, ls, stat, put, get, rm, cp, mv."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

from ..download import Downloader
from ..errors import (
    EXIT_AUTH,
    EXIT_ERROR,
    EXIT_PARTIAL,
    EXIT_USAGE,
    R2Error,
    UsageError,
)
from ..models import ObjectInfo
from ..output import confirm
from ..upload import Uploader, plan_upload
from ..util import format_time, human_bytes
from .common import (
    Context,
    make_context,
    parse_meta,
    parse_part_size,
    parse_range_header,
    split_remote,
)

COPY_SIMPLE_LIMIT = 512 * 1024 * 1024
COPY_PART_SIZE = 256 * 1024 * 1024


# ----------------------------------------------------------------------- check

def cmd_check(args, printer) -> int:
    ctx = make_context(args, printer)
    bucket = ctx.settings.require_bucket()
    checks: list[dict] = []
    auth_failure = False

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})
        if not printer.json_mode:
            printer.echo(f"[{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))

    def fail(name: str, exc: R2Error) -> None:
        nonlocal auth_failure
        if exc.exit_code == EXIT_AUTH:
            auth_failure = True
        record(name, False, str(exc))

    if not printer.json_mode:
        described = ctx.settings.described()
        printer.echo(f"endpoint  {described['endpoint']}")
        printer.echo(f"bucket    {bucket}")
        printer.echo(f"access key {described['access_key_id']}  proxy={described['proxy']}")

    exists = False
    try:
        exists = ctx.client.head_bucket(bucket)
        record("bucket exists", exists,
               "" if exists else "桶不存在或令牌无权访问（HEAD 403) ")
    except R2Error as exc:
        fail("bucket exists", exc)

    if exists:
        try:
            names = [b.name for b in ctx.client.list_buckets()]
            record("list buckets", True, f"{len(names)} 个桶")
        except R2Error as exc:
            record("list buckets", True, f"不可用（{exc.code or exc.status}），不影响对象操作")

        if not args.read_only:
            key = f"_r2cli-probe/{uuid.uuid4().hex}.txt"
            payload = b"r2-cli write probe\n"
            try:
                ctx.client.put_object(key, payload, content_type="text/plain",
                                      if_none_match="*")
                head = ctx.client.head_object(key)
                ok = head.size == len(payload)
                record("write probe (PUT/HEAD)", ok,
                       "" if ok else f"长度不符 {head.size} != {len(payload)}")
                ctx.client.delete_object(key)
            except R2Error as exc:
                fail("write probe (PUT/HEAD)", exc)

        if args.deep:
            probe_key = f"_r2cli-probe/{uuid.uuid4().hex}.mpu"
            upload_id = None
            try:
                upload_id = ctx.client.create_multipart(probe_key)
                ctx.client.upload_part(probe_key, upload_id, 1, b"\0" * (5 * 1024 * 1024))
                listed = ctx.client.list_parts(probe_key, upload_id)
                record("multipart probe", bool(listed.parts),
                       f"{len(listed.parts)} part(s)")
                ctx.client.abort_multipart(probe_key, upload_id)
            except R2Error as exc:
                fail("multipart probe", exc)
                if upload_id:
                    try:
                        ctx.client.abort_multipart(probe_key, upload_id)
                    except R2Error:
                        pass

    ok = all(check["ok"] for check in checks) if checks else False
    payload = {"endpoint": ctx.settings.endpoint.base_url, "bucket": bucket,
               "checks": checks, "ok": ok}
    printer.emit(payload, human=lambda: printer.echo(
        "全部通过。" if ok else "存在问题，见上面的 FAIL。"))
    if ok:
        return 0
    return EXIT_AUTH if auth_failure else EXIT_ERROR


# -------------------------------------------------------------------------- ls

def cmd_ls(args, printer) -> int:
    ctx = make_context(args, printer)
    prefix = args.prefix or ""
    delimiter = args.delimiter
    entries, truncated = _collect_ls(ctx.client, prefix, delimiter, args.max,
                                    bool(args.all))
    prefixes = [name for name, obj in entries if obj is None]
    objects = [obj for _, obj in entries if obj is not None]

    if printer.json_mode:
        lines = []
        for common in prefixes:
            lines.append({"prefix": common})
        for obj in objects:
            lines.append(_object_dict(obj))
        printer.emit_lines(lines)
    elif args.long:
        rows: list[list[str]] = []
        for common in prefixes:
            rows.append(["-", "-", "PRE", common])
        for obj in objects:
            rows.append([
                format_time(obj.last_modified),
                human_bytes(obj.size),
                (obj.etag or "")[:8],
                obj.key,
            ])
        printer.table(["MODIFIED", "SIZE", "ETAG", "KEY"], rows, align_right=(1,))
    else:
        for common in prefixes:
            printer.echo(common)
        for obj in objects:
            printer.echo(obj.key)

    if truncated and not printer.quiet:
        printer.info("（还有更多，用 --all 全部列出）")
    return 0


def _collect_ls(client, prefix: str, delimiter, max_keys: int | None,
                all_pages: bool) -> tuple[list[tuple[str, ObjectInfo | None]], bool]:
    """Collect listing entries, following continuation tokens as needed.

    Returns ([(common_prefix, None) | ("", ObjectInfo)], truncated).
    """
    entries: list[tuple[str, ObjectInfo | None]] = []
    token = None
    collected = 0
    while True:
        if all_pages:
            want = 1000
        elif max_keys:
            want = min(1000, max_keys - collected)
        else:
            want = 1000
        if want <= 0:
            return entries, True
        page = client.list_objects_v2(prefix, delimiter=delimiter, max_keys=want,
                                      continuation_token=token)
        entries.extend((common, None) for common in page.prefixes)
        entries.extend(("", obj) for obj in page.objects)
        collected += len(page.objects) + len(page.prefixes)
        if not page.is_truncated or not page.next_token:
            return entries, False
        if not all_pages and (not max_keys or collected >= max_keys):
            return entries, True
        token = page.next_token


def _object_dict(obj: ObjectInfo) -> dict:
    return {
        "key": obj.key,
        "size": obj.size,
        "etag": obj.etag,
        "last_modified": obj.last_modified.isoformat() if obj.last_modified else None,
        "storage_class": obj.storage_class,
    }


# ------------------------------------------------------------------------ stat

def cmd_stat(args, printer) -> int:
    ctx = make_context(args, printer)
    info = ctx.client.head_object(args.key)
    data = _object_dict(info)
    data.update({
        "content_type": info.content_type,
        "cache_control": info.cache_control,
        "metadata": info.metadata,
    })

    def human() -> None:
        printer.table(["FIELD", "VALUE"], [
            ["key", info.key],
            ["size", f"{human_bytes(info.size)} ({info.size} bytes)"],
            ["etag", info.etag or "-"],
            ["last_modified", format_time(info.last_modified)],
            ["content_type", info.content_type or "-"],
            ["storage_class", info.storage_class or "-"],
            ["cache_control", info.cache_control or "-"],
        ])
        for key, value in sorted(info.metadata.items()):
            printer.echo(f"meta.{key} = {value}")

    printer.emit(data, human)
    return 0


# ------------------------------------------------------------------------- put

def cmd_put(args, printer) -> int:
    ctx = make_context(args, printer)
    path = Path(args.file)
    key = args.key or path.name
    metadata = parse_meta(args.meta)
    part_size_mb = parse_part_size(getattr(args, "part_size", None))
    if not path.is_file():
        raise UsageError(f"本地文件不存在: {path}")
    plan = plan_upload(path.stat().st_size, part_size_mb)
    if args.dry_run:
        payload = {"key": key, "size": plan.size, "multipart": plan.multipart,
                   "part_size": plan.part_size, "part_count": plan.part_count,
                   "dry_run": True}
        printer.emit(payload, human=lambda: printer.echo(
            f"would upload {path} -> {key}  {human_bytes(plan.size)}  "
            f"{'multipart' if plan.multipart else 'single PUT'}"))
        return 0

    uploader = Uploader(
        ctx.client,
        state_dir=ctx.settings.state_dir,
        part_size_mb=part_size_mb,
        no_clobber=not args.force,
        sha_policy="never" if args.no_sha256 else "auto",
        progress_factory=ctx.progress,
    )
    receipt = uploader.upload(path, key, content_type=args.content_type,
                              metadata=metadata or None)
    printer.emit(receipt.to_dict(), human=lambda: printer.echo(receipt.summary()))
    return 0


# ------------------------------------------------------------------------- get

def cmd_get(args, printer) -> int:
    ctx = make_context(args, printer)
    key = args.key
    range_header = parse_range_header(args.range)
    dest = args.output
    if dest is None:
        dest = Path(key).name if not key.endswith("/") else ""
    if dest == "-":
        if printer.json_mode:
            raise UsageError("--json 不能与输出到 stdout 同时使用")
        resp = ctx.client.get_object(key, range_header=range_header)
        written = 0
        try:
            for chunk in resp.iter_chunks():
                sys.stdout.buffer.write(chunk)
                written += len(chunk)
        finally:
            resp.close()
        sys.stdout.buffer.flush()
        return 0
    if not dest:
        raise UsageError("无法从 key 推导文件名，请用 -o 指定")

    if range_header:
        resp = ctx.client.get_object(key, range_header=range_header)
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as fh:
            for chunk in resp.iter_chunks():
                fh.write(chunk)
        resp.close()
        printer.emit({"key": key, "path": str(target), "range": range_header},
                     human=lambda: printer.echo(f"{key} [{range_header}] -> {target}"))
        return 0

    downloader = Downloader(
        ctx.client,
        state_dir=ctx.settings.state_dir,
        concurrency=args.concurrency,
        resume=not args.no_resume,
        progress_factory=ctx.progress,
    )
    receipt = downloader.download(key, dest, force=args.force)
    printer.emit(receipt.to_dict(), human=lambda: printer.echo(receipt.summary()))
    return 0


# -------------------------------------------------------------------------- rm

def cmd_rm(args, printer) -> int:
    ctx = make_context(args, printer)
    keys = list(dict.fromkeys(args.keys))
    if not keys:
        raise UsageError("至少要给一个 key")
    if args.dry_run:
        printer.emit({"would_delete": keys},
                     human=lambda: [printer.echo(f"would delete {k}") for k in keys])
        return 0
    if not confirm(f"删除 {len(keys)} 个对象（不可恢复，R2 无版本控制）？",
                   assume_yes=args.yes):
        printer.info("已取消")
        return EXIT_USAGE
    failures: list[dict] = []
    deleted = 0
    for start in range(0, len(keys), 1000):
        chunk = keys[start:start + 1000]
        results = ctx.client.delete_objects(chunk)
        for result in results:
            if result.ok:
                deleted += 1
            else:
                failures.append({"key": result.key, "code": result.code,
                                 "message": result.message})
    payload = {"deleted": deleted, "failures": failures}
    printer.emit(payload, human=lambda: (
        printer.echo(f"deleted {deleted} object(s)"),
        *[printer.echo(f"FAILED {item['key']}: {item['code']} {item['message'] or ''}")
          for item in failures],
    ))
    return EXIT_PARTIAL if failures else 0


# -------------------------------------------------------------------------- cp

def cmd_cp(args, printer) -> int:
    ctx = make_context(args, printer)
    src_bucket, src_key = split_remote(args.src, ctx.settings.bucket)
    dst_bucket, dst_key = split_remote(args.dst, ctx.settings.bucket)
    if src_bucket == dst_bucket and src_key == dst_key:
        raise UsageError("源和目标是同一个对象")
    info = ctx.client.head_object(src_key, src_bucket)
    metadata = parse_meta(args.meta) if args.replace_metadata else None
    if args.dry_run:
        printer.emit({"source": f"r2://{src_bucket}/{src_key}",
                      "destination": f"r2://{dst_bucket}/{dst_key}",
                      "size": info.size, "dry_run": True},
                     human=lambda: printer.echo(
                         f"would copy r2://{src_bucket}/{src_key} -> "
                         f"r2://{dst_bucket}/{dst_key}  {human_bytes(info.size)}"))
        return 0

    if info.size > COPY_SIMPLE_LIMIT and not args.simple:
        receipt = _multipart_copy(ctx, info, src_bucket, src_key, dst_bucket, dst_key,
                                  metadata, args.content_type)
    else:
        result = ctx.client.copy_object(
            src_key, dst_key, src_bucket=src_bucket, dst_bucket=dst_bucket,
            replace_metadata=args.replace_metadata, metadata=metadata,
            content_type=args.content_type,
        )
        receipt = {"etag": result.etag, "mode": "single", "size": info.size}
    payload = {"source": f"r2://{src_bucket}/{src_key}",
               "destination": f"r2://{dst_bucket}/{dst_key}", **receipt}
    printer.emit(payload, human=lambda: printer.echo(
        f"copied {src_key} -> {dst_key}  {human_bytes(info.size)}  etag={receipt.get('etag')}"))
    return 0


def _multipart_copy(ctx: Context, info: ObjectInfo, src_bucket: str, src_key: str,
                    dst_bucket: str, dst_key: str, metadata, content_type) -> dict:
    # CopyObject on multi-GB objects tends to be cut by middleboxes (see notes §11.12),
    # so large copies go through UploadPartCopy instead.
    upload_id = ctx.client.create_multipart(
        dst_key, bucket=dst_bucket,
        content_type=content_type or info.content_type,
        metadata=metadata or info.metadata,
    )
    parts = []
    try:
        for number, start in enumerate(range(0, info.size, COPY_PART_SIZE), start=1):
            end = min(start + COPY_PART_SIZE, info.size) - 1
            parts.append(ctx.client.upload_part_copy(
                dst_key, upload_id, number, src_key,
                src_bucket=src_bucket, dst_bucket=dst_bucket,
                range_header=f"bytes={start}-{end}",
            ))
        result = ctx.client.complete_multipart(dst_key, upload_id, parts,
                                               bucket=dst_bucket)
    except R2Error:
        try:
            ctx.client.abort_multipart(dst_key, upload_id, bucket=dst_bucket)
        except R2Error:
            pass
        raise
    return {"etag": result.etag, "mode": "multipart", "size": info.size,
            "parts": len(parts)}


# -------------------------------------------------------------------------- mv

def cmd_mv(args, printer) -> int:
    ctx = make_context(args, printer)
    src_bucket, src_key = split_remote(args.src, ctx.settings.bucket)
    dst_bucket, dst_key = split_remote(args.dst, ctx.settings.bucket)
    if args.dry_run:
        printer.emit({"would_move": [f"r2://{src_bucket}/{src_key}",
                                     f"r2://{dst_bucket}/{dst_key}"],
                      "dry_run": True},
                     human=lambda: printer.echo(
                         f"would move r2://{src_bucket}/{src_key} -> "
                         f"r2://{dst_bucket}/{dst_key}"))
        return 0
    info = ctx.client.head_object(src_key, src_bucket)
    result = ctx.client.copy_object(
        src_key, dst_key, src_bucket=src_bucket, dst_bucket=dst_bucket,
        replace_metadata=False, content_type=None,
    )
    ctx.client.delete_object(src_key, src_bucket)
    payload = {"source": f"r2://{src_bucket}/{src_key}",
               "destination": f"r2://{dst_bucket}/{dst_key}",
               "size": info.size, "etag": result.etag}
    printer.emit(payload, human=lambda: printer.echo(
        f"moved {src_key} -> {dst_key}  {human_bytes(info.size)}"))
    return 0
