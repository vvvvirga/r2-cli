# r2-cli — Cloudflare R2 命令行工具

[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[English](README.md) | 简体中文

`r2-cli` 通过 S3 兼容 API 操作 **Cloudflare R2**。

```
r2-cli check
r2-cli ls --delimiter / -l
r2-cli upload backup.tar.zst --part-size 32MiB
r2-cli mpu abort --all --yes
r2-cli sync ./dist r2://bucket/site --delete
```

---

## 功能

| 领域 | 命令 | 依赖的 S3 操作 |
|---|---|---|
| 凭证与配置 | `config show/init/path` | — |
| 预检 | `check [--deep] [--read-only]` | HeadBucket、ListBuckets、写探针、分片探针 |
| 桶 | `bucket list/create/delete/head/location` | 6 个桶级调用 |
| 浏览 | `ls [prefix] [-l] [-d /] [--all]` | ListObjectsV2（自动翻页） |
| 元信息 | `stat KEY` | HeadObject |
| 上传 | `put FILE`、`upload FILE` | PutObject、分片全流程 |
| 下载 | `get KEY -o FILE`、`download KEY` | GetObject、Range 续传、并发分段 |
| 删除 | `rm KEY...` | DeleteObject / DeleteObjects（≤1000，带 Content-MD5） |
| 复制/移动 | `cp`、`mv` | CopyObject；大对象走 UploadPartCopy |
| 校验 | `verify FILE [--sample N]` | 全量逐字节或抽样窗口 |
| 分片治理 | `mpu list`、`mpu abort` | ListMultipartUploads、AbortMultipartUpload |
| 目录镜像 | `sync DIR r2://bucket/prefix [--delete]` | List + 批量上传/删除 |
| CORS | `cors get/put/rm` | Get/Put/DeleteBucketCors |
| 生命周期 | `lifecycle get/put/rm` | Get/Put/DeleteBucketLifecycleConfiguration |
| 预签名 | `presign get\|put KEY --expires 3600` | 查询串 SigV4 |
| 容量统计 | `du [prefix]` | List 聚合 |
| 吞吐测量 | `bench [--size 8] [--proxy-compare]` | 实测 put/get |

## 安装

要求 Python ≥ 3.11。

```bash
pipx install r2-cli          # 发布后
# 或在仓库目录里：
python3 -m venv .venv && .venv/bin/pip install -e .

# Windows
py -3.11 -m venv .venv
.venv\Scripts\pip install -e .
```

## 配置

优先级从高到低：

1. 命令行参数：`--endpoint`、`--account-id`、`--access-key`、`--secret-key`、`--bucket`
2. 环境变量：`R2_ENDPOINT`、`R2_ACCESS_KEY_ID`、`R2_SECRET_ACCESS_KEY`、`R2_BUCKET`、`R2_REGION`
   （也接受 `AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY`、`AWS_ENDPOINT_URL_S3`）
3. `~/.config/r2-cli/config.toml`（Windows：`%APPDATA%\r2-cli\config.toml`）
4. 旧格式 `~/.r2/credentials.json`（带 UTF-8 BOM 也能读）

```bash
r2-cli config init                  # 交互式，secret 不回显
r2-cli config init --from ~/.r2/credentials.json
r2-cli config show                  # 打印每个值以及它来自哪一层
```

写出的文件（权限 600）：

```toml
[profiles.default]
endpoint = "https://<account_id>.r2.cloudflarestorage.com"
access_key_id = "…"
secret_access_key = "…"
bucket = "mybucket"
region = "auto"
```

多账号：

```bash
r2-cli config init --profile work --endpoint ... --access-key ... --secret-key ...
r2-cli --profile work ls
```

令牌在 **R2 → Manage R2 API Tokens** 里创建，权限选 `Object Read & Write`（可限定单桶）。同页的 `cfut_…` 是 Cloudflare REST API 令牌，S3 端点用不到。

## 快速开始

```bash
# 1. 自检：凭证、桶、权限、分片
r2-cli check
r2-cli check --deep          # 额外做一次 5 MiB 分片上传探针

# 2. 浏览
r2-cli ls --delimiter / -l
r2-cli du photos/ --json

# 3. 小文件
r2-cli put ./notes.md --key docs/notes.md --meta source=laptop
r2-cli stat docs/notes.md
r2-cli get docs/notes.md -o ./notes.md

# 4. 大文件（中断后重跑同一条命令即可续传）
r2-cli upload ./backup.tar.zst --part-size 32MiB
#   Ctrl-C；再跑一次，回执会显示 parts=N (reused K)

# 5. 校验（R2 无版本控制，复制前后都值得证明一下）
r2-cli verify ./backup.tar.zst --key backup.tar.zst            # 全量逐字节
r2-cli verify ./backup.tar.zst --key backup.tar.zst --sample 5 # 抽 5 个窗口，快
```

中文、空格、`+` 的 key 全链路可用。

## 命令参考

全局参数（可放在子命令前或后）：

```
--config PATH  --profile NAME  --bucket NAME  --endpoint URL  --account-id ID
--access-key AK  --secret-key SK  --session-token TOKEN  --region REGION
--timeout SECONDS  --retries N  --proxy URL  --no-proxy  --insecure
--state-dir DIR  --json  -q/--quiet  -v/-vv  --no-color  --yes
```

| 命令 | 说明 | 常用参数 |
|---|---|---|
| `r2-cli check` | 凭证/权限自检 | `--deep`、`--read-only` |
| `r2-cli ls [prefix]` | 列出对象 | `-l`、`-d/--delimiter`、`--max N`、`--all` |
| `r2-cli stat KEY` | 对象元信息 | — |
| `r2-cli put FILE` | 上传单文件 | `--key`、`--meta k=v`、`--force`、`--dry-run` |
| `r2-cli get KEY` | 下载 | `-o FILE\|-`、`--range a-b`、`--force`、`--concurrency N` |
| `r2-cli upload FILE` | 可续传上传 | `--part-size`、`--concurrency`、`--no-resume`、`--wait-stable S`、`--sha256/--no-sha256` |
| `r2-cli download KEY` | 可续传下载 | `-o`、`--force`、`--concurrency` |
| `r2-cli rm KEY...` | 删除（批量） | `--yes`、`--dry-run` |
| `r2-cli cp SRC DST` | 服务端复制 | `--replace-metadata`、`--meta`、`--simple` |
| `r2-cli mv SRC DST` | 复制后删源 | — |
| `r2-cli verify FILE` | 校验远端与本地一致 | `--key`、`--sample N` |
| `r2-cli mpu list\|abort` | 盘点/清理未完成上传 | `--prefix`、`--all`、`--id`、`--key`、`--older-than 7d` |
| `r2-cli bucket …` | 桶管理 | `--yes`、`--force` |
| `r2-cli cors get\|put\|rm` | CORS（XML 或 JSON） | — |
| `r2-cli lifecycle get\|put\|rm` | 按前缀过期 | — |
| `r2-cli presign get\|put KEY` | 临时授权 URL | `--expires 3600`（≤ 7 天） |
| `r2-cli sync DIR r2://b/p` | 目录镜像 | `--delete`、`--force`、`--dry-run`、`--concurrency` |
| `r2-cli du [prefix]` | 对象数与总大小 | — |
| `r2-cli bench` | 吞吐实测 | `--size MiB`、`--proxy-compare` |

## 行为约定

### 安全默认

- `put` / `upload` 默认不覆盖：单次 PUT 带 `If-None-Match: *`；分片上传把条件放在 **CompleteMultipartUpload**（R2 会忽略 Create 上的条件）。覆盖需要显式 `--force`。
- `rm`、`bucket delete`、`mpu abort`、`sync --delete` 需要确认；非交互环境必须 `--yes`。
- 所有写操作都支持 `--dry-run`。

### 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 一般错误 |
| 2 | 用法/配置错误 |
| 3 | 不存在（NoSuchKey/NoSuchBucket/NoSuchUpload） |
| 4 | 鉴权/权限（403 系列） |
| 5 | 前置条件或校验失败（412） |
| 6 | 网络重试耗尽 |
| 7 | 部分失败（批量删除/同步） |

### JSON 输出

- 单结果命令：stdout 输出 `{"ok": true, "data": {...}}`。
- `ls --json`：**NDJSON**，每行一个对象（`{"key","size","etag","last_modified"}`）或一个目录前缀（`{"prefix": "..."}`），大桶不会撑爆内存。
- 失败：stderr 输出 `{"ok": false, "error": {code, message, http_status, request_id, hint}}`，退出码同上。

### 断点续传

状态在 `<state-dir>/uploads/`（默认 `~/.local/state/r2-cli`），按 endpoint + bucket + key + size + mtime 索引。恢复时以 **ListParts** 为准：只有尺寸和 ETag 都吻合的分片才会被复用，本地记录不作数。中断（Ctrl-C、断网、进程被杀）后重跑同一条命令即可；`--no-resume` 丢弃书签。Complete 成功前对象对读方不可见，因此同名替换是原子的。

### 下载

`get`/`download` 先 `HEAD` 拿真实大小，写 `<file>.part`，用 `Range: bytes=<已收>-` 续传，成功后 rename。`--concurrency > 1` 改为并发分段，各段完成情况单独记录。短读会重试，绝不落盘。

### 校验

`verify` 流式比对远端与本地字节，并同时计算两边 SHA-256。`--sample N` 在确定性偏移上取 N 个 1 MiB 窗口 —— 下行慢、全量回读要几个小时时很有用。注意分片对象的 ETag 是 `md5(md5s)-N`，不是文件 MD5，工具不会假装它是。

### 重试与代理

- 默认沿用 `HTTP(S)_PROXY` / `ALL_PROXY`（尊重 `NO_PROXY`，本机地址直连）。`--no-proxy` 强制直连，`--proxy URL` 指定代理。
- 连接复用：在高延迟链路上，冷 TLS 握手往往是一个请求里最贵的部分。
- 幂等请求遇 429/5xx/超时按指数退避重试（默认 4 次，尊重 `Retry-After`）。`CreateMultipartUpload` 与 `CompleteMultipartUpload` 不盲重试；鉴权错误从不重试。

## 排错

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `403 SignatureDoesNotMatch` | secret 带多余空白；或代理改写了请求 | `-vv` 打印实际请求行；重建令牌 |
| `403 RequestTimeTooSkewed` | 时钟偏差 > 15 分钟 | 校准系统时间 |
| 上传卡住后被重置 | 中间设备/代理重置大流量 TLS | `--no-proxy` 或换代理 |
| 首个请求要好几秒 | WSL2 MTU 9000 且 ICMP 被封（PMTUD 黑洞） | `sudo ip link set eth0 mtu 1500`，或走代理 |
| 上传报 `precondition failed` | 对象已存在 | `--force` 或换 key |

## 开发

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q          # 51 个离线用例，约 20 秒
.venv/bin/ruff check src tests
```

离线用例跑在进程内的假 S3（`tests/fake_s3.py`）上：它按 R2 的规则校验 SigV4、强制 `x-amz-content-sha256` 与 `Content-MD5`，并能注入 500、截断与重置。协议层回归不需要真桶。

CI 在 Python 3.11–3.13 上跑 lint 与测试（见 `.github/workflows/ci.yml`）。

## 贡献

欢迎 bug 报告、失败的测试用例和小而聚焦的 PR。动手前请先读 [CONTRIBUTING.md](CONTRIBUTING.md)，很短。

## 许可证

MIT，见 [LICENSE](LICENSE)。
