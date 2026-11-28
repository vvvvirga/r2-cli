"""Shared plumbing for command implementations."""

from __future__ import annotations

import sys
from dataclasses import dataclass

from ..client import R2Client
from ..config import Settings, resolve_settings
from ..errors import UsageError
from ..output import Printer
from ..progress import Progress
from ..util import is_tty, parse_size

OVERRIDE_MAP = {
    "config": "config",
    "profile": "profile",
    "bucket": "bucket",
    "endpoint": "endpoint",
    "account_id": "account_id",
    "access_key": "access_key_id",
    "secret_key": "secret_access_key",
    "session_token": "session_token",
    "region": "region",
    "timeout": "timeout",
    "retries": "retries",
    "proxy": "proxy",
    "no_proxy": "no_proxy",
    "insecure": "insecure",
    "state_dir": "state_dir",
}


@dataclass
class Context:
    settings: Settings
    printer: Printer
    client: R2Client

    def progress(self, label: str, total: int | None) -> Progress:
        enabled = (not self.printer.quiet) and (not self.printer.json_mode) \
            and is_tty(self.printer.err_stream)
        return Progress(label, total, enabled=enabled, stream=self.printer.err_stream)

    @property
    def json(self) -> bool:
        return self.printer.json_mode


def make_context(args, printer: Printer, *, require_credentials: bool = True) -> Context:
    overrides = {}
    for arg_name, key in OVERRIDE_MAP.items():
        value = getattr(args, arg_name, None)
        if value not in (None, "", False):
            overrides[key] = value
    if getattr(args, "verbose", 0) and args.verbose >= 2:
        overrides["debug"] = True
    settings = resolve_settings(overrides, require_credentials=require_credentials)
    return Context(settings=settings, printer=printer, client=R2Client(settings))


def parse_meta(pairs) -> dict[str, str]:
    meta: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise UsageError(f"--meta 需要 k=v 形式，收到 {item!r}")
        key, _, value = item.partition("=")
        key = key.strip()
        if not key:
            raise UsageError(f"--meta 的键不能为空: {item!r}")
        meta[key] = value
    return meta


def parse_part_size(text) -> float | None:
    if text is None:
        return None
    try:
        value = parse_size(text)
    except ValueError as exc:
        raise UsageError(f"--part-size 需要大小（如 32MiB），收到 {text!r}") from exc
    return value / (1024 * 1024)


def parse_range_header(text: str | None) -> str | None:
    if not text:
        return None
    value = text.strip()
    if value.startswith("bytes="):
        return value
    if "-" not in value:
        raise UsageError(f"--range 需要 a-b 形式，收到 {text!r}")
    return f"bytes={value}"


def split_remote(value: str, default_bucket: str | None) -> tuple[str, str]:
    """Accept r2://bucket/key, s3://bucket/key or a bare key."""
    for scheme in ("r2://", "s3://"):
        if value.startswith(scheme):
            rest = value[len(scheme):]
            bucket, _, key = rest.partition("/")
            if not bucket or not key:
                raise UsageError(f"远端 URI 需要 {scheme}bucket/key 形式: {value!r}")
            return bucket, key
    if not default_bucket:
        raise UsageError(f"无法确定桶名：给 {value!r} 加 r2://bucket/ 前缀，或用 --bucket")
    return default_bucket, value


def out_is_tty(stream=None) -> bool:
    return is_tty(stream or sys.stdout)
