# Contributing

Thanks for taking a look. This is a small tool and the rules are short.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q
.venv/bin/ruff check src tests
```

## Ground rules

- **All network access goes through `transport.py`.** Do not call `urllib` or
  `http.client` from command or engine code.
- **Every behaviour change needs a test.** Offline tests use the fake S3 in
  `tests/fake_s3.py`. If the behaviour depends on a real bucket, describe how you
  verified it in the PR; do not commit credentials or test data.
- **Keep secrets out.** No access keys in code, tests, fixtures or logs. Error
  messages must never include the `Authorization` header.
- **Exit codes are API.** If you add a failure mode, map it onto an existing code
  in `src/r2cli/errors.py` or propose a new one explicitly.

## Tests

- `tests/fake_s3.py` checks SigV4 the way R2 does: if canonicalization changes,
  tests fail immediately rather than after a manual upload.
- It can inject `500`s, truncated bodies and resets (`store.fail_queue`,
  `store.truncate_next`) — use those instead of mocking internals.
- A new S3 action should get: one client test against the fake, and one CLI test
  when the command surface changes.

## Style

- `ruff check` must pass; line length 100; `from __future__ import annotations`
  in every module.
- Public functions get type hints; data containers are `dataclass(slots=True)`.
- Keep one language per message and keep `--json` payloads language-neutral.

## Pull requests

1. One topic per PR; include a short "why" in the description.
2. If user-visible flags changed, update both `README.md` and
   `README.zh-CN.md`.
3. CI must be green.

## Reporting bugs

Include: `r2-cli --version`, the command you ran (with secrets removed), the full
error output, and whether a proxy is involved. `-vv` prints each request line,
which is usually enough to diagnose a signature problem.
