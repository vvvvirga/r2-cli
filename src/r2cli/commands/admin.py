"""Bucket-level, configuration and sync commands."""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

from .. import xmlconfig
from ..config import (
    LEGACY_CONFIG,
    default_config_path,
    write_toml_config,
)
from ..errors import EXIT_PARTIAL, EXIT_USAGE, R2Error, UsageError
from ..output import confirm
from ..sync import apply_plan, build_plan, list_remote, normalize_prefix, scan_local
from ..util import format_time, human_bytes, mask_secret
from .common import Context, make_context, split_remote

# ----------------------------------------------------------------------- bucket

def cmd_bucket(args, printer) -> int:
    ctx = make_context(args, printer)
    action = args.bucket_action
    if action == "list":
        buckets = ctx.client.list_buckets()
        payload = {"buckets": [
            {"name": b.name, "creation_date": b.creation_date.isoformat() if b.creation_date else None}
            for b in buckets
        ]}

        def human() -> None:
            printer.table(["CREATED", "NAME"], [
                [format_time(b.creation_date), b.name] for b in buckets
            ])
        printer.emit(payload, human)
        return 0

    if action in ("create", "delete", "head", "location"):
        name = args.name or ctx.settings.require_bucket()
    if action == "create":
        ctx.client.create_bucket(name)
        printer.emit({"created": name}, human=lambda: printer.echo(f"created {name}"))
        return 0
    if action == "head":
        exists = ctx.client.head_bucket(name)
        printer.emit({"bucket": name, "exists": exists},
                     human=lambda: printer.echo(
                         f"{name}: {'exists' if exists else 'missing or no permission'}"))
        return 0 if exists else 3
    if action == "location":
        location = ctx.client.get_bucket_location(name)
        printer.emit({"bucket": name, "location": location},
                     human=lambda: printer.echo(f"{name}: {location or '(unknown)'}  "
                                                f"(signing region stays auto)"))
        return 0
    if action == "delete":
        uploads = []
        try:
            uploads, *_ = ctx.client.list_multipart_uploads()
        except R2Error:
            pass
        if uploads and not args.force:
            raise UsageError(
                f"{name} 还有 {len(uploads)} 个未完成的分片上传：先 `r2-cli mpu abort --prefix '' --all`"
                "（或加 --force 跳过检查）"
            )
        if not confirm(f"删除桶 {name}（必须已清空）？", assume_yes=args.yes):
            printer.info("已取消")
            return EXIT_USAGE
        ctx.client.delete_bucket(name)
        printer.emit({"deleted": name}, human=lambda: printer.echo(f"deleted {name}"))
        return 0
    raise UsageError(f"未知的 bucket 子命令: {action}")


# ------------------------------------------------------------------ cors/生命周期

def _get_config(ctx: Context, printer, kind: str, getter, root_tag: str) -> int:
    try:
        xml = getter()
    except R2Error as exc:
        if exc.status == 404:
            printer.emit({kind: None, "configured": False},
                         human=lambda: printer.echo(f"{kind}: 未配置"))
            return 0
        raise
    if printer.json_mode:
        parsed = xmlconfig.xml_to_obj(xml)
        inner = parsed.get(root_tag, parsed)
        printer.emit({"configured": True, kind: inner})
    elif sys.stdout.isatty():
        sys.stdout.write(xmlconfig.pretty(xml))
    else:
        sys.stdout.write(xml.decode("utf-8", errors="replace"))
        if not xml.endswith(b"\n"):
            sys.stdout.write("\n")
    return 0


def cmd_cors(args, printer) -> int:
    ctx = make_context(args, printer)
    if args.action == "get":
        return _get_config(ctx, printer, "cors", ctx.client.get_bucket_cors,
                           "CORSConfiguration")
    if args.action == "put":
        raw = Path(args.file).read_bytes()
        xml = xmlconfig.parse_config_input(raw, "CORSConfiguration")
        ctx.client.put_bucket_cors(xml)
        printer.emit({"cors": "updated"}, human=lambda: printer.echo("cors: updated"))
        return 0
    if args.action == "rm":
        if not confirm("删除 CORS 配置？", assume_yes=args.yes):
            return EXIT_USAGE
        ctx.client.delete_bucket_cors()
        printer.emit({"cors": "deleted"}, human=lambda: printer.echo("cors: deleted"))
        return 0
    raise UsageError(f"未知的 cors 子命令: {args.action}")


def cmd_lifecycle(args, printer) -> int:
    ctx = make_context(args, printer)
    if args.action == "get":
        return _get_config(ctx, printer, "lifecycle", ctx.client.get_bucket_lifecycle,
                           "LifecycleConfiguration")
    if args.action == "put":
        raw = Path(args.file).read_bytes()
        xml = xmlconfig.parse_config_input(raw, "LifecycleConfiguration")
        ctx.client.put_bucket_lifecycle(xml)
        printer.emit({"lifecycle": "updated"},
                     human=lambda: printer.echo("lifecycle: updated"))
        return 0
    if args.action == "rm":
        if not confirm("删除生命周期配置？", assume_yes=args.yes):
            return EXIT_USAGE
        ctx.client.delete_bucket_lifecycle()
        printer.emit({"lifecycle": "deleted"},
                     human=lambda: printer.echo("lifecycle: deleted"))
        return 0
    raise UsageError(f"未知的 lifecycle 子命令: {args.action}")


# ---------------------------------------------------------------------- presign

def cmd_presign(args, printer) -> int:
    ctx = make_context(args, printer)
    url = ctx.client.presigned_url(args.method, args.key, expires=args.expires)
    printer.emit({"url": url, "method": args.method.upper(), "key": args.key,
                  "expires": args.expires},
                 human=lambda: printer.echo(url))
    return 0


# --------------------------------------------------------------------------- du

def cmd_du(args, printer) -> int:
    ctx = make_context(args, printer)
    prefix = args.prefix or ""
    total = 0
    count = 0
    token = None
    while True:
        page = ctx.client.list_objects_v2(prefix, max_keys=1000, continuation_token=token)
        for obj in page.objects:
            total += obj.size
            count += 1
        if not page.is_truncated or not page.next_token:
            break
        token = page.next_token
    payload = {"prefix": prefix, "objects": count, "bytes": total,
               "human": human_bytes(total)}
    printer.emit(payload, human=lambda: printer.echo(
        f"{prefix or '(root)'}  {count} objects  {human_bytes(total)}"))
    return 0


# ------------------------------------------------------------------------- sync

def cmd_sync(args, printer) -> int:
    ctx = make_context(args, printer)
    local_root = Path(args.local).expanduser()
    if not local_root.is_dir():
        raise UsageError(f"本地目录不存在: {local_root}")
    bucket, prefix = split_remote(args.remote, ctx.settings.bucket)
    prefix = normalize_prefix(prefix)
    remote = list_remote(_client_for(ctx, bucket), prefix)
    local = scan_local(local_root)
    plan = build_plan(remote, local, prefix, delete=args.delete, force=args.force)

    if not plan:
        printer.emit({"planned": 0, "uploaded": 0, "deleted": 0, "failures": []},
                     human=lambda: printer.echo("已同步，无需改动。"))
        return 0

    if args.dry_run:
        def show() -> None:
            for action in plan:
                printer.echo(action.describe())
            printer.echo(f"planned {len(plan)} action(s)")
        printer.emit({"planned": len(plan),
                      "actions": [action.describe() for action in plan],
                      "dry_run": True}, show)
        return 0

    deletes = [a for a in plan if a.kind == "delete"]
    uploads = [a for a in plan if a.kind == "upload"]
    if deletes and not confirm(f"同步包含 {len(deletes)} 个远端删除，继续？",
                              assume_yes=args.yes):
        printer.info("已取消")
        return EXIT_USAGE
    if not printer.json_mode:
        printer.info(f"上传 {len(uploads)} 个，删除 {len(deletes)} 个")

    summary = apply_plan(
        _client_for(ctx, bucket), plan, prefix,
        state_dir=ctx.settings.state_dir,
        concurrency=args.concurrency,
        progress_factory=ctx.progress,
        printer=printer,
    )
    printer.emit(summary, human=lambda: printer.echo(
        f"done: uploaded={summary['uploaded']} deleted={summary['deleted']} "
        f"failed={len(summary['failures'])}"))
    return EXIT_PARTIAL if summary["failures"] else 0


def _client_for(ctx: Context, bucket: str | None):
    if bucket is None or bucket == ctx.settings.bucket:
        return ctx.client
    from dataclasses import replace

    from ..client import R2Client
    settings = replace(ctx.settings, bucket=bucket)
    return R2Client(settings)


# ----------------------------------------------------------------------- config

def cmd_config(args, printer) -> int:
    action = args.config_action
    if action == "path":
        payload = {"config": str(default_config_path()),
                   "legacy": str(LEGACY_CONFIG),
                   "config_exists": default_config_path().exists(),
                   "legacy_exists": LEGACY_CONFIG.exists()}
        printer.emit(payload, human=lambda: (
            printer.echo(f"config  {payload['config']}"
                         f"{'' if payload['config_exists'] else '  (不存在)'}"),
            printer.echo(f"legacy  {payload['legacy']}"
                         f"{'' if payload['legacy_exists'] else '  (不存在)'}"),
        ))
        return 0

    if action == "init":
        return _config_init(args, printer)

    if action == "show":
        ctx = make_context(args, printer, require_credentials=False)
        data = ctx.settings.described()

        def human() -> None:
            printer.table(["FIELD", "VALUE"], [
                ["endpoint", data["endpoint"]],
                ["bucket", data["bucket"] or "(unset)"],
                ["region", data["region"]],
                ["access_key_id", data["access_key_id"] or "(unset)"],
                ["secret_access_key", data["secret_access_key"]],
                ["proxy", data["proxy"]],
                ["timeout", f"{data['timeout']}s"],
                ["retries", data["retries"]],
                ["config_path", data["config_path"] or "(none)"],
                ["state_dir", data["state_dir"]],
            ])
            printer.info("取值来源：")
            for key, layer in sorted(data["source"].items()):
                printer.info(f"  {key:20} {layer}")
        printer.emit(data, human)
        return 0
    raise UsageError(f"未知的 config 子命令: {action}")


def _config_init(args, printer) -> int:
    interactive = sys.stdin.isatty()
    values = {
        "endpoint": getattr(args, "endpoint", None),
        "account_id": getattr(args, "account_id", None),
        "access_key_id": getattr(args, "access_key", None),
        "secret_access_key": getattr(args, "secret_key", None),
        "bucket": getattr(args, "bucket", None),
        "region": getattr(args, "region", None),
    }
    if getattr(args, "from_file", None):
        # Import an existing JSON credential file (UTF-8 BOM tolerated).
        source = Path(args.from_file).expanduser()
        try:
            from ..util import read_json_file
            raw = read_json_file(str(source))
        except (OSError, ValueError) as exc:
            raise UsageError(f"无法读取 {source}: {exc}") from exc
        for target, keys in (
            ("endpoint", ("endpoint", "endpoint_url")),
            ("account_id", ("account_id",)),
            ("access_key_id", ("access_key", "access_key_id", "aws_access_key_id")),
            ("secret_access_key", ("secret_key", "secret_access_key", "aws_secret_access_key")),
            ("bucket", ("bucket",)),
            ("region", ("region",)),
        ):
            if values[target]:
                continue
            for key in keys:
                if raw.get(key):
                    values[target] = str(raw[key])
                    break
        if not printer.json_mode:
            printer.info(f"从 {source} 导入配置")
    if not values["endpoint"] and not values["account_id"]:
        if not interactive:
            raise UsageError("config init 需要 --endpoint 或 --account-id")
        answer = input("endpoint (https://<account>.r2.cloudflarestorage.com): ").strip()
        if answer:
            values["endpoint"] = answer
        else:
            values["account_id"] = input("account id (32 位十六进制): ").strip()
    if not values["access_key_id"]:
        if not interactive:
            raise UsageError("config init 需要 --access-key")
        values["access_key_id"] = input("access key id: ").strip()
    if not values["secret_access_key"]:
        if not interactive:
            raise UsageError("config init 需要 --secret-key")
        values["secret_access_key"] = getpass.getpass("secret access key (不回显): ").strip()
    if not values["bucket"] and interactive:
        values["bucket"] = input("bucket（可留空）: ").strip() or None

    path = Path(getattr(args, "config", None) or default_config_path()).expanduser()
    profile = getattr(args, "profile", None) or "default"
    write_toml_config(path, profile, {k: v for k, v in values.items() if v})
    if not printer.json_mode:
        printer.echo(f"已写入 {path}（profile={profile}，权限 600）")
        printer.echo(f"access key {values['access_key_id']}  secret {mask_secret(values['secret_access_key'])}")
    printer.emit({"config": str(path), "profile": profile},
                 human=lambda: None)
    return 0
