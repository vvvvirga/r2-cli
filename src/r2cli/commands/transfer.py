"""Transfer commands: upload, download, verify, mpu, bench."""

from __future__ import annotations

import dataclasses
import os
import time
from pathlib import Path

from ..client import R2Client
from ..download import Downloader
from ..errors import EXIT_PARTIAL, EXIT_USAGE, R2Error, UsageError
from ..output import confirm
from ..upload import Uploader, plan_upload
from ..util import format_time, human_bytes, parse_duration
from ..verify import verify_file
from .common import Context, make_context, parse_meta, parse_part_size

# ---------------------------------------------------------------------- upload

def cmd_upload(args, printer) -> int:
    ctx = make_context(args, printer)
    path = Path(args.file)
    if not path.is_file():
        raise UsageError(f"本地文件不存在: {path}")
    key = args.key or path.name
    metadata = parse_meta(args.meta)
    part_size_mb = parse_part_size(args.part_size)
    plan = plan_upload(path.stat().st_size, part_size_mb)
    if args.dry_run:
        printer.emit({"key": key, "size": plan.size, "multipart": plan.multipart,
                      "part_size": plan.part_size, "part_count": plan.part_count,
                      "dry_run": True},
                     human=lambda: printer.echo(
                         f"would upload {path} -> {key}  {human_bytes(plan.size)}  "
                         f"parts={plan.part_count} x {human_bytes(plan.part_size)}"))
        return 0

    uploader = Uploader(
        ctx.client,
        state_dir=ctx.settings.state_dir,
        part_size_mb=part_size_mb,
        concurrency=args.concurrency,
        resume=not args.no_resume,
        no_clobber=not args.force,
        sha_policy=args.sha,
        progress_factory=ctx.progress,
    )
    receipt = uploader.upload(
        path, key,
        content_type=args.content_type,
        metadata=metadata or None,
        wait_stable=args.wait_stable,
    )
    printer.emit(receipt.to_dict(), human=lambda: printer.echo(receipt.summary()))
    if receipt.sha256 and not printer.json_mode and not printer.quiet:
        printer.info(f"sha256 {receipt.sha256}")
    return 0


# -------------------------------------------------------------------- download

def cmd_download(args, printer) -> int:
    ctx = make_context(args, printer)
    dest = args.output or Path(args.key).name
    if not dest:
        raise UsageError("无法从 key 推导文件名，请用 -o 指定")
    downloader = Downloader(
        ctx.client,
        state_dir=ctx.settings.state_dir,
        concurrency=args.concurrency,
        resume=not args.no_resume,
        progress_factory=ctx.progress,
    )
    receipt = downloader.download(args.key, dest, force=args.force)
    printer.emit(receipt.to_dict(), human=lambda: printer.echo(receipt.summary()))
    return 0


# ---------------------------------------------------------------------- verify

def cmd_verify(args, printer) -> int:
    ctx = make_context(args, printer)
    key = args.key or Path(args.file).name
    result = verify_file(ctx.client, args.file, key, sample=args.sample or 0,
                         progress_factory=ctx.progress)

    def human() -> None:
        status = "VERIFIED" if result.match else "MISMATCH"
        extra = f"  windows={result.windows_checked}" if args.sample else ""
        printer.echo(f"{status}  {result.key}  remote={human_bytes(result.remote_size)} "
                     f"local={human_bytes(result.local_size)}{extra}")
        if result.sha256_local:
            printer.echo(f"sha256 local  {result.sha256_local}")
            printer.echo(f"sha256 remote {result.sha256_remote}")
        for mismatch in result.mismatches:
            printer.echo(f"diff at offset {mismatch['offset']} length {mismatch['length']}")

    data = result.to_dict()
    data["sample"] = bool(args.sample)
    printer.emit(data, human)
    if result.match:
        return 0
    if not printer.json_mode:
        printer.info("校验失败：远端内容与本地文件不一致")
    return 5


# ------------------------------------------------------------------------- mpu

def cmd_mpu(args, printer) -> int:
    ctx = make_context(args, printer)
    action = args.mpu_action
    if action == "list":
        uploads = _all_uploads(ctx, args.prefix)
        payload = {"uploads": [
            {"key": upload.key, "upload_id": upload.upload_id,
             "initiated": upload.initiated.isoformat() if upload.initiated else None}
            for upload in uploads
        ]}

        def human() -> None:
            if not uploads:
                printer.echo("没有未完成的分片上传。")
                return
            printer.table(["INITIATED", "UPLOAD ID", "KEY"], [
                [format_time(upload.initiated), upload.upload_id[:16], upload.key]
                for upload in uploads
            ])
        printer.emit(payload, human)
        return 0

    if action == "abort":
        uploads = _all_uploads(ctx, args.prefix)
        if args.older_than:
            cutoff = time.time() - parse_duration(args.older_than)
            uploads = [u for u in uploads
                       if u.initiated and u.initiated.timestamp() < cutoff]
        if args.key:
            uploads = [u for u in uploads if u.key == args.key]
        if args.upload_id:
            uploads = [u for u in uploads if u.upload_id == args.upload_id]
        if not (args.all or args.key or args.upload_id):
            raise UsageError("mpu abort 需要 --all、--key 或 --id 指定目标")
        if not uploads:
            printer.emit({"aborted": 0, "keys": []},
                         human=lambda: printer.echo("没有匹配的未完成上传。"))
            return 0
        if args.dry_run:
            printer.emit({"would_abort": [u.upload_id for u in uploads], "dry_run": True},
                         human=lambda: [printer.echo(f"would abort {u.key} {u.upload_id}")
                                        for u in uploads])
            return 0
        if not confirm(f"终止 {len(uploads)} 个未完成的分片上传？", assume_yes=args.yes):
            printer.info("已取消")
            return EXIT_USAGE
        aborted, failures = 0, []
        for upload in uploads:
            try:
                ctx.client.abort_multipart(upload.key, upload.upload_id)
                aborted += 1
                if not printer.json_mode:
                    printer.echo(f"aborted {upload.key} {upload.upload_id[:16]}")
            except R2Error as exc:
                failures.append({"key": upload.key, "upload_id": upload.upload_id,
                                 "error": str(exc)})
        payload = {"aborted": aborted, "failures": failures}
        printer.emit(payload, human=lambda: None)
        return EXIT_PARTIAL if failures else 0
    raise UsageError(f"未知的 mpu 子命令: {action}")


def _all_uploads(ctx: Context, prefix: str | None):
    uploads = []
    key_marker = upload_id_marker = None
    while True:
        page, truncated, next_key, next_id = ctx.client.list_multipart_uploads(
            prefix=prefix, key_marker=key_marker, upload_id_marker=upload_id_marker,
            max_uploads=1000,
        )
        uploads.extend(page)
        if not truncated or not (next_key or next_id):
            break
        key_marker, upload_id_marker = next_key, next_id
    return uploads


# ------------------------------------------------------------------------ bench

def cmd_bench(args, printer) -> int:
    ctx = make_context(args, printer)
    size_mb = max(1, int(args.size))
    payload = os.urandom(min(size_mb, 256) * 1024 * 1024)
    key = f"_r2cli-bench/{int(time.time())}.bin"
    results = []

    targets = [(("current"), ctx.client)]
    if args.proxy_compare:
        from ..transport import resolve_proxy
        using_proxy = resolve_proxy(ctx.settings.proxy, ctx.settings.endpoint.host) is not None
        alt_setting = "none" if using_proxy else "env"
        alt_settings = dataclasses.replace(ctx.settings, proxy=alt_setting)
        targets.append((f"{'direct' if using_proxy else 'proxy'}", R2Client(alt_settings)))

    try:
        for label, client in targets:
            started = time.monotonic()
            client.put_object(key, payload, content_type="application/octet-stream",
                              if_none_match="*")
            up = time.monotonic() - started
            started = time.monotonic()
            resp = client.get_object(key)
            total = 0
            try:
                for chunk in resp.iter_chunks():
                    total += len(chunk)
            finally:
                resp.close()
            down = time.monotonic() - started
            results.append({
                "mode": label,
                "size": len(payload),
                "upload_seconds": round(up, 3),
                "upload_mib_s": round(len(payload) / up / 1024 / 1024, 2),
                "download_seconds": round(down, 3),
                "download_mib_s": round(total / down / 1024 / 1024, 2),
            })
    finally:
        try:
            ctx.client.delete_object(key)
        except R2Error:
            pass
        for _, client in targets[1:]:
            client.close()

    def human() -> None:
        printer.table(["MODE", "SIZE", "UP s", "UP MiB/s", "DOWN s", "DOWN MiB/s"], [
            [r["mode"], human_bytes(r["size"]), f"{r['upload_seconds']:.2f}",
             f"{r['upload_mib_s']:.2f}", f"{r['download_seconds']:.2f}",
             f"{r['download_mib_s']:.2f}"] for r in results
        ], align_right=(1, 2, 3, 4, 5))
        if not args.proxy_compare:
            printer.info("提示：加 --proxy-compare 可对比直连与代理的实测吞吐。")

    printer.emit({"results": results}, human)
    return 0
