"""Command-line entry point: argument tree, dispatch and exit codes."""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .errors import AppError
from .output import Printer


def _add_common(parser: argparse.ArgumentParser) -> None:
    """Global options usable before or after the subcommand.

    Defaults are SUPPRESS so a subparser copy cannot overwrite a value that was
    already parsed by the top-level parser.
    """
    suppress = argparse.SUPPRESS
    group = parser.add_argument_group("global options")
    group.add_argument("--config", metavar="PATH", default=suppress,
                       help="配置文件路径（默认 ~/.config/r2-cli/config.toml）")
    group.add_argument("--profile", metavar="NAME", default=suppress,
                       help="配置里的 profile 名（默认 default）")
    group.add_argument("--bucket", metavar="NAME", default=suppress,
                       help="默认桶名")
    group.add_argument("--endpoint", metavar="URL", default=suppress,
                       help="endpoint，如 https://<account>.r2.cloudflarestorage.com")
    group.add_argument("--account-id", metavar="ID", default=suppress,
                       help="Cloudflare account id（可替代 --endpoint）")
    group.add_argument("--access-key", metavar="AK", default=suppress,
                       help="Access Key ID（不推荐，会进 shell 历史）")
    group.add_argument("--secret-key", metavar="SK", default=suppress,
                       help="Secret Access Key（不推荐）")
    group.add_argument("--session-token", metavar="TOKEN", default=suppress,
                       help="临时凭证的 session token")
    group.add_argument("--region", metavar="REGION", default=suppress,
                       help="签名 region，R2 固定用 auto")
    group.add_argument("--timeout", metavar="SECONDS", default=suppress,
                       help="单次请求读超时（默认 60）")
    group.add_argument("--retries", metavar="N", default=suppress,
                       help="失败重试次数（默认 4）")
    group.add_argument("--no-proxy", action="store_true", default=suppress,
                       help="绕过 HTTP(S)_PROXY，直连 R2")
    group.add_argument("--proxy", metavar="URL", default=suppress,
                       help="指定代理（默认沿用环境变量）")
    group.add_argument("--insecure", action="store_true", default=suppress,
                       help="跳过 TLS 证书校验（仅调试）")
    group.add_argument("--state-dir", metavar="DIR", default=suppress,
                       help="断点续传状态目录")
    group.add_argument("--json", action="store_true", default=suppress,
                       help="输出机器可读 JSON")
    group.add_argument("-q", "--quiet", action="store_true", default=suppress,
                       help="静默（只输出结果）")
    group.add_argument("-v", "--verbose", action="count", default=suppress,
                       help="更详细的日志（-vv 打印每个请求）")
    group.add_argument("--no-color", action="store_true", default=suppress,
                       help="关闭颜色")
    group.add_argument("--yes", action="store_true", default=suppress,
                       help="对破坏性操作不再询问")


def build_parser() -> argparse.ArgumentParser:
    from .commands import admin, core, transfer

    common = argparse.ArgumentParser(add_help=False)
    _add_common(common)

    parser = argparse.ArgumentParser(
        prog="r2-cli",
        description="Cloudflare R2 命令行工具（S3 兼容 API）",
        epilog=(
            "示例:\n"
            "  r2-cli check\n"
            "  r2-cli ls --delimiter / -l\n"
            "  r2-cli put ./notes.md --key docs/notes.md\n"
            "  r2-cli upload backup.tar.zst --part-size 32MiB   # 断点续传\n"
            "  r2-cli get backup.tar.zst -o ./backup.tar.zst --resume\n"
            "  r2-cli verify ./backup.tar.zst --key backup.tar.zst --sample 5\n"
            "  r2-cli mpu list && r2-cli mpu abort --all --yes\n"
            "  r2-cli sync ./dist r2://mybucket/site --delete --dry-run\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"r2-cli {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # ------------------------------------------------------------- diagnostics
    p = sub.add_parser("check", parents=[common],
                       help="连通性、桶存在性、读写与分片权限自检")
    p.add_argument("--read-only", action="store_true", help="只做读检查，不写探针")
    p.add_argument("--deep", action="store_true", help="额外做一次分片上传探针（传 5 MiB）")
    p.set_defaults(func=core.cmd_check)

    # ------------------------------------------------------------------ objects
    p = sub.add_parser("ls", parents=[common], help="列出对象（ListObjectsV2）")
    p.add_argument("prefix", nargs="?", default="", help="只列这个前缀下的对象")
    p.add_argument("-l", "--long", action="store_true", help="显示时间/大小/ETag")
    p.add_argument("-d", "--delimiter", metavar="CHAR", default=None,
                   help="按分隔符折叠（常用 / ）")
    p.add_argument("--max", type=int, metavar="N", default=None,
                   help="最多列出 N 条")
    p.add_argument("--all", action="store_true", help="自动翻页列出全部")
    p.set_defaults(func=core.cmd_ls)

    p = sub.add_parser("stat", parents=[common], help="对象元信息（HeadObject）")
    p.add_argument("key")
    p.set_defaults(func=core.cmd_stat)

    p = sub.add_parser("put", parents=[common], help="上传单个文件（小文件单次 PUT，大文件自动分片）")
    p.add_argument("file")
    p.add_argument("--key", help="远端 key（默认文件名）")
    p.add_argument("--content-type")
    p.add_argument("--meta", action="append", metavar="K=V", help="自定义元数据，可重复")
    p.add_argument("--force", action="store_true", help="允许覆盖已存在的对象")
    p.add_argument("--part-size", metavar="SIZE", help="分片大小（如 32MiB）")
    p.add_argument("--no-sha256", action="store_true", help="不计算整文件 SHA-256")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=core.cmd_put)

    p = sub.add_parser("get", parents=[common], help="下载对象（可断点续传）")
    p.add_argument("key")
    p.add_argument("-o", "--output", metavar="FILE", help="输出文件，'-' 表示 stdout")
    p.add_argument("--range", metavar="A-B", help="只取字节区间")
    p.add_argument("--force", action="store_true", help="允许覆盖本地文件")
    p.add_argument("--concurrency", type=int, default=1, help="并发分段数")
    p.add_argument("--no-resume", action="store_true", help="忽略本地 .part 断点")
    p.set_defaults(func=core.cmd_get)

    p = sub.add_parser("rm", parents=[common], help="删除对象（批量走 DeleteObjects）")
    p.add_argument("keys", nargs="+")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=core.cmd_rm)

    p = sub.add_parser("cp", parents=[common], help="服务端复制对象（大对象自动分片复制）")
    p.add_argument("src", help="r2://bucket/key 或 key")
    p.add_argument("dst", help="r2://bucket/key 或 key")
    p.add_argument("--replace-metadata", action="store_true")
    p.add_argument("--meta", action="append", metavar="K=V")
    p.add_argument("--content-type")
    p.add_argument("--simple", action="store_true", help="强制单次 CopyObject")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=core.cmd_cp)

    p = sub.add_parser("mv", parents=[common], help="移动对象（复制后删除源）")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=core.cmd_mv)

    # ----------------------------------------------------------------- transfer
    p = sub.add_parser("upload", parents=[common],
                       help="上传文件（分片 + 断点续传 + 原子替换）")
    p.add_argument("file")
    p.add_argument("--key", help="远端 key（默认文件名）")
    p.add_argument("--part-size", metavar="SIZE", help="分片大小（默认 32MiB，最小 5MiB）")
    p.add_argument("--concurrency", type=int, default=1, help="并行分片数（默认 1，串行通常最快）")
    p.add_argument("--no-resume", action="store_true", help="忽略已有断点，重新开始")
    p.add_argument("--wait-stable", metavar="SECONDS", type=float, default=0.0,
                   help="等文件 N 秒不再变化再开始")
    p.add_argument("--force", action="store_true", help="允许覆盖已存在的对象")
    p.add_argument("--meta", action="append", metavar="K=V")
    p.add_argument("--content-type")
    p.add_argument("--sha256", dest="sha", action="store_const", const="always",
                   default="auto", help="续传时也计算整文件 SHA-256")
    p.add_argument("--no-sha256", dest="sha", action="store_const", const="never",
                   help="完全不计算 SHA-256")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=transfer.cmd_upload)

    p = sub.add_parser("download", parents=[common],
                       help="下载对象（Range 断点续传 / 并发分段）")
    p.add_argument("key")
    p.add_argument("-o", "--output", metavar="FILE")
    p.add_argument("--force", action="store_true", help="允许覆盖本地文件")
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--no-resume", action="store_true")
    p.set_defaults(func=transfer.cmd_download)

    p = sub.add_parser("verify", parents=[common],
                       help="校验本地文件与远端对象一致（全量或抽样）")
    p.add_argument("file")
    p.add_argument("--key", help="远端 key（默认文件名）")
    p.add_argument("--sample", type=int, default=0,
                   help="只抽查 N 个 1MiB 窗口（默认 0 = 全量）")
    p.set_defaults(func=transfer.cmd_verify)

    mpu = sub.add_parser("mpu", parents=[common], help="未完成分片上传的盘点与清理")
    mpu_sub = mpu.add_subparsers(dest="mpu_action", metavar="<list|abort>")
    p = mpu_sub.add_parser("list", parents=[common], help="列出未完成的分片上传")
    p.add_argument("--prefix", default=None)
    p.set_defaults(func=transfer.cmd_mpu, mpu_action="list")
    p = mpu_sub.add_parser("abort", parents=[common], help="终止未完成的分片上传")
    p.add_argument("--all", action="store_true", help="终止所有匹配的未完成上传")
    p.add_argument("--id", dest="upload_id", help="按 uploadId 终止")
    p.add_argument("--key", help="只终止这个 key 的上传")
    p.add_argument("--prefix", default=None)
    p.add_argument("--older-than", metavar="DURATION", help="只处理早于该时长的（如 1d）")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=transfer.cmd_mpu, mpu_action="abort")

    p = sub.add_parser("bench", parents=[common], help="实测上行/下行吞吐（可对比代理）")
    p.add_argument("--size", type=int, default=8, metavar="MiB")
    p.add_argument("--proxy-compare", action="store_true")
    p.set_defaults(func=transfer.cmd_bench)

    # -------------------------------------------------------------- bucket/admin
    bucket = sub.add_parser("bucket", parents=[common], help="桶管理")
    bucket_sub = bucket.add_subparsers(dest="bucket_action", metavar="<action>")
    for action, help_text in (("list", "列出所有桶"), ("create", "创建桶"),
                              ("delete", "删除空桶"), ("head", "检查桶是否存在"),
                              ("location", "查看桶所在地域")):
        p = bucket_sub.add_parser(action, parents=[common], help=help_text)
        if action != "list":
            p.add_argument("name", nargs="?", help="桶名（默认 --bucket）")
        if action == "delete":
            p.add_argument("--force", action="store_true", help="跳过未完成分片上传检查")
        p.set_defaults(func=admin.cmd_bucket, bucket_action=action)

    p = sub.add_parser("cors", parents=[common], help="CORS 配置（浏览器直传前置条件）")
    cors_sub = p.add_subparsers(dest="action", metavar="<get|put|rm>")
    cors_sub.add_parser("get", parents=[common]).set_defaults(func=admin.cmd_cors, action="get")
    put = cors_sub.add_parser("put", parents=[common])
    put.add_argument("file", help="XML 或 JSON 文件")
    put.set_defaults(func=admin.cmd_cors, action="put")
    cors_sub.add_parser("rm", parents=[common]).set_defaults(func=admin.cmd_cors, action="rm")

    p = sub.add_parser("lifecycle", parents=[common], help="生命周期（按前缀自动过期/删除）")
    lc_sub = p.add_subparsers(dest="action", metavar="<get|put|rm>")
    lc_sub.add_parser("get", parents=[common]).set_defaults(func=admin.cmd_lifecycle, action="get")
    put = lc_sub.add_parser("put", parents=[common])
    put.add_argument("file", help="XML 或 JSON 文件")
    put.set_defaults(func=admin.cmd_lifecycle, action="put")
    lc_sub.add_parser("rm", parents=[common]).set_defaults(func=admin.cmd_lifecycle, action="rm")

    p = sub.add_parser("presign", parents=[common], help="生成预签名 URL（临时授权）")
    presign_sub = p.add_subparsers(dest="method", metavar="<get|put>")
    for method in ("get", "put"):
        sp = presign_sub.add_parser(method, parents=[common])
        sp.add_argument("key")
        sp.add_argument("--expires", type=int, default=3600,
                        help="有效期秒数（1..604800，默认 3600）")
        sp.set_defaults(func=admin.cmd_presign, method=method)

    p = sub.add_parser("du", parents=[common], help="统计前缀下的对象数与总大小")
    p.add_argument("prefix", nargs="?", default="")
    p.set_defaults(func=admin.cmd_du)

    p = sub.add_parser("sync", parents=[common], help="本地目录与 R2 前缀双向对齐")
    p.add_argument("local", help="本地目录")
    p.add_argument("remote", help="r2://bucket/prefix 或 prefix")
    p.add_argument("--delete", action="store_true", help="删除本地不存在的远端对象")
    p.add_argument("--force", action="store_true", help="同尺寸也重传")
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=admin.cmd_sync)

    cfg = sub.add_parser("config", parents=[common], help="配置查看与初始化")
    cfg_sub = cfg.add_subparsers(dest="config_action", metavar="<show|init|path>")
    cfg_sub.add_parser("show", parents=[common]).set_defaults(func=admin.cmd_config,
                                                              config_action="show")
    cfg_sub.add_parser("path", parents=[common]).set_defaults(func=admin.cmd_config,
                                                              config_action="path")
    init = cfg_sub.add_parser("init", parents=[common],
                              help="写入配置文件（不传参数则交互式询问）")
    init.add_argument("--from", dest="from_file", metavar="JSON",
                      help="从旧格式 JSON 凭证文件导入（如 ~/.r2/credentials.json）")
    init.set_defaults(func=admin.cmd_config, config_action="init")

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Global options use SUPPRESS defaults so subparser copies cannot clobber them.
    for name, default in (("yes", False), ("json", False), ("quiet", False),
                          ("no_color", False), ("no_proxy", False),
                          ("insecure", False), ("verbose", 0)):
        if not hasattr(args, name):
            setattr(args, name, default)
    printer = Printer(
        json_mode=getattr(args, "json", False),
        quiet=getattr(args, "quiet", False),
        color=False if getattr(args, "no_color", False) else None,
    )
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 2
    try:
        return int(func(args, printer) or 0)
    except AppError as exc:
        printer.error(exc)
        return exc.exit_code
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        printer.info("interrupted")
        return 130


def main_entry() -> int:
    try:
        code = main()
    except SystemExit as exc:  # argparse --help/--version
        return int(exc.code or 0)
    return code


if __name__ == "__main__":
    sys.exit(main())
