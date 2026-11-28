# r2-cli — a CLI for Cloudflare R2

[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

`r2-cli` is a command line client for **Cloudflare R2**, speaking its
S3-compatible API.

```
r2-cli check
r2-cli ls --delimiter / -l
r2-cli upload backup.tar.zst --part-size 32MiB
r2-cli mpu abort --all --yes
r2-cli sync ./dist r2://bucket/site --delete
```

---

## Features

| Area | Commands | S3 operations |
|---|---|---|
| Credentials & config | `config show/init/path` | — |
| Preflight | `check [--deep] [--read-only]` | HeadBucket, ListBuckets, write probe, part probe |
| Buckets | `bucket list/create/delete/head/location` | 6 bucket-level calls |
| Browse | `ls [prefix] [-l] [-d /] [--all]` | ListObjectsV2 with pagination |
| Metadata | `stat KEY` | HeadObject |
| Upload | `put FILE`, `upload FILE` | PutObject, full multipart flow |
| Download | `get KEY -o FILE`, `download KEY` | GetObject, Range resume, parallel segments |
| Delete | `rm KEY...` | DeleteObject / DeleteObjects (≤1000, Content-MD5) |
| Copy / move | `cp`, `mv` | CopyObject, UploadPartCopy for large objects |
| Integrity | `verify FILE [--sample N]` | byte-for-byte or sampled windows |
| Multipart cleanup | `mpu list`, `mpu abort` | ListMultipartUploads, AbortMultipartUpload |
| Mirroring | `sync DIR r2://bucket/prefix [--delete]` | List + batched upload/delete |
| CORS | `cors get/put/rm` | Get/Put/DeleteBucketCors |
| Lifecycle | `lifecycle get/put/rm` | Get/Put/DeleteBucketLifecycleConfiguration |
| Presigned URLs | `presign get\|put KEY --expires 3600` | query-string SigV4 |
| Size accounting | `du [prefix]` | List aggregation |
| Throughput | `bench [--size 8] [--proxy-compare]` | measured put/get |

## Install

Python ≥ 3.11.

```bash
pipx install r2-cli          # once published
# or from a checkout of this repository:
python3 -m venv .venv && .venv/bin/pip install -e .

# Windows
py -3.11 -m venv .venv
.venv\Scripts\pip install -e .
```

`r2-cli --version` should answer.

## Configure

Resolution order, highest first:

1. flags: `--endpoint`, `--account-id`, `--access-key`, `--secret-key`, `--bucket`
2. environment: `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
   `R2_BUCKET`, `R2_REGION` (also accepts `AWS_ACCESS_KEY_ID`,
   `AWS_SECRET_ACCESS_KEY`, `AWS_ENDPOINT_URL_S3`)
3. `~/.config/r2-cli/config.toml` (`%APPDATA%\r2-cli\config.toml` on Windows)
4. legacy `~/.r2/credentials.json` (UTF-8 BOM tolerated)

```bash
r2-cli config init                  # interactive; the secret is not echoed
r2-cli config init --from ~/.r2/credentials.json
r2-cli config show                  # prints every value and where it came from
```

Resulting file (mode 600):

```toml
[profiles.default]
endpoint = "https://<account_id>.r2.cloudflarestorage.com"
access_key_id = "…"
secret_access_key = "…"
bucket = "mybucket"
region = "auto"
```

Multiple accounts:

```bash
r2-cli config init --profile work --endpoint ... --access-key ... --secret-key ...
r2-cli --profile work ls
```

Create tokens in **R2 → Manage R2 API Tokens** with `Object Read & Write`
(optionally scoped to one bucket). The `cfut_…` token on the same page is for the
Cloudflare REST API and is *not* used by the S3 endpoint.

## Quick start

```bash
# 1. Verify credentials, bucket access and multipart permission
r2-cli check
r2-cli check --deep          # adds a 5 MiB part upload probe

# 2. Browse
r2-cli ls --delimiter / -l
r2-cli du photos/ --json

# 3. Small files
r2-cli put ./notes.md --key docs/notes.md --meta source=laptop
r2-cli stat docs/notes.md
r2-cli get docs/notes.md -o ./notes.md

# 4. Big files (resume by re-running the same command)
r2-cli upload ./backup.tar.zst --part-size 32MiB
#   Ctrl-C halfway; run it again and the receipt shows parts=N (reused K)

# 5. Verify (R2 has no versioning, so prove it before trusting a copy)
r2-cli verify ./backup.tar.zst --key backup.tar.zst           # full byte compare
r2-cli verify ./backup.tar.zst --key backup.tar.zst --sample 5 # 5 windows, quick
```

Non-ASCII, spaces and `+` in keys are supported end to end.

## Command reference

Global flags (before or after the subcommand):

```
--config PATH  --profile NAME  --bucket NAME  --endpoint URL  --account-id ID
--access-key AK  --secret-key SK  --session-token TOKEN  --region REGION
--timeout SECONDS  --retries N  --proxy URL  --no-proxy  --insecure
--state-dir DIR  --json  -q/--quiet  -v/-vv  --no-color  --yes
```

| Command | Notes | Useful flags |
|---|---|---|
| `r2-cli check` | credential/permission self-test | `--deep`, `--read-only` |
| `r2-cli ls [prefix]` | list objects | `-l`, `-d/--delimiter`, `--max N`, `--all` |
| `r2-cli stat KEY` | object metadata | — |
| `r2-cli put FILE` | single-file upload | `--key`, `--meta k=v`, `--force`, `--dry-run` |
| `r2-cli get KEY` | download | `-o FILE\|-`, `--range a-b`, `--force`, `--concurrency N` |
| `r2-cli upload FILE` | resumable upload | `--part-size`, `--concurrency`, `--no-resume`, `--wait-stable S`, `--sha256/--no-sha256` |
| `r2-cli download KEY` | resumable download | `-o`, `--force`, `--concurrency` |
| `r2-cli rm KEY...` | delete (batched) | `--yes`, `--dry-run` |
| `r2-cli cp SRC DST` | server-side copy | `--replace-metadata`, `--meta`, `--simple` |
| `r2-cli mv SRC DST` | copy + delete source | — |
| `r2-cli verify FILE` | compare remote with local | `--key`, `--sample N` |
| `r2-cli mpu list\|abort` | inspect/abort open uploads | `--prefix`, `--all`, `--id`, `--key`, `--older-than 7d` |
| `r2-cli bucket …` | bucket management | `--yes`, `--force` |
| `r2-cli cors get\|put\|rm` | XML or JSON input | — |
| `r2-cli lifecycle get\|put\|rm` | prefix-based expiry | — |
| `r2-cli presign get\|put KEY` | temporary URL | `--expires 3600` (≤ 7 days) |
| `r2-cli sync DIR r2://b/p` | mirror a directory | `--delete`, `--force`, `--dry-run`, `--concurrency` |
| `r2-cli du [prefix]` | object count and bytes | — |
| `r2-cli bench` | throughput measurement | `--size MiB`, `--proxy-compare` |

## Behaviour

### Safe by default

- `put` / `upload` never overwrite unless you pass `--force`. The condition is
  `If-None-Match: *` on `PutObject`, and on **CompleteMultipartUpload** for
  multipart uploads (R2 ignores it on Create).
- `rm`, `bucket delete`, `mpu abort` and `sync --delete` ask for confirmation;
  in a non-interactive shell they require `--yes`.
- `--dry-run` is available on every mutating command.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | general error |
| 2 | usage / configuration error |
| 3 | not found (`NoSuchKey`, `NoSuchBucket`, `NoSuchUpload`) |
| 4 | authentication / permission (403 family) |
| 5 | precondition or verification failure (412) |
| 6 | network retries exhausted |
| 7 | partial failure (batch delete / sync) |

### JSON

- Single-result commands print `{"ok": true, "data": {...}}` on stdout.
- `ls --json` is **NDJSON**: one object (`{"key","size","etag","last_modified"}`)
  or one prefix (`{"prefix": "..."}`) per line, so large buckets stream fine.
- Failures print `{"ok": false, "error": {code, message, http_status,
  request_id, hint}}` on stderr and exit with the code above.

### Resumable uploads

State lives in `<state-dir>/uploads/` (default `~/.local/state/r2-cli`), keyed by
endpoint + bucket + key + size + mtime. On resume the tool reconciles with
**ListParts**, not with local bookkeeping: a part is reused only when both size
and ETag match. Interrupted uploads (Ctrl-C, network drop, killed process) are
picked up by re-running the same command; `--no-resume` throws the bookmark away.
The object is invisible until Complete succeeds, so replacing a file is atomic.

### Downloads

`get`/`download` performs a `HEAD` first, writes `<file>.part`, resumes with
`Range: bytes=<received>-`, and renames on success. `--concurrency > 1` switches
to parallel ranged segments with their own completion record. Short reads are
retried, never saved.

### Verification

`verify` compares streamed remote bytes with local bytes and computes SHA-256 on
both sides. `--sample N` compares N one-MiB windows at deterministic offsets —
useful when downlink is slow and a full read would take hours. Remember that a
multipart ETag is `md5(md5s)-N`, *not* the file MD5; the tool does not pretend
otherwise.

### Retries and proxies

- `HTTP(S)_PROXY` / `ALL_PROXY` are honoured by default (`NO_PROXY` respected,
  loopback bypassed). `--no-proxy` forces a direct connection; `--proxy URL`
  overrides.
- Connections are reused: a cold TLS handshake is the most expensive part of a
  request on a high-latency link.
- Idempotent calls retry on 429/5xx/timeouts with exponential backoff and jitter
  (4 attempts by default, `Retry-After` respected). `CreateMultipartUpload` and
  `CompleteMultipartUpload` are never retried blindly; auth errors are never
  retried at all.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `403 SignatureDoesNotMatch` | secret has stray whitespace, or proxy mangles the request | run `-vv` to print the exact request line; re-create the token |
| `403 RequestTimeTooSkewed` | clock drift > 15 min | sync the system clock |
| `400 InvalidRequest: Missing x-amz-content-sha256` | a hand-rolled client, not this tool | send the header |
| Uploads stall then reset | middlebox / proxy resetting large TLS transfers | `--no-proxy`, or a different proxy |
| First request takes seconds | WSL2 with MTU 9000 and blocked ICMP (PMTUD black hole) | `sudo ip link set eth0 mtu 1500`, or use a proxy |
| `precondition failed` on upload | object exists | `--force` or a different key |
| Delete returns `MalformedXML` | not this tool; `DeleteObjects` needs `Content-MD5` | use `r2-cli rm` |

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q          # 51 offline tests, ~20 s
.venv/bin/ruff check src tests
```

The offline suite runs against an in-process fake S3 (`tests/fake_s3.py`) that
verifies SigV4 the way R2 does, enforces `x-amz-content-sha256` and `Content-MD5`,
and can inject 500s, truncated bodies and resets. Protocol regressions are caught
without touching a real bucket.

CI runs lint and tests on Python 3.11–3.13 (see `.github/workflows/ci.yml`).

## Contributing

Bug reports, failing tests and small focused PRs are welcome. Please read
[CONTRIBUTING.md](CONTRIBUTING.md) first — it is short.

## License

MIT — see [LICENSE](LICENSE).
