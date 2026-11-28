"""Terminal output helpers: human tables, JSON envelopes, masking."""

from __future__ import annotations

import json
import os
import sys
import unicodedata

from .errors import AppError


def _width(text: str) -> int:
    total = 0
    for char in str(text):
        total += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return total


def _pad(text: str, width: int) -> str:
    return str(text) + " " * max(0, width - _width(text))


class Printer:
    def __init__(self, *, json_mode: bool = False, quiet: bool = False,
                 color: bool | None = None, stream=None, err_stream=None):
        self.json_mode = json_mode
        self.quiet = quiet
        self.stream = stream or sys.stdout
        self.err_stream = err_stream or sys.stderr
        if color is None:
            color = hasattr(self.stream, "isatty") and self.stream.isatty() \
                and os.environ.get("NO_COLOR") is None
        self.color = bool(color)

    # ----------------------------------------------------------------- basics
    def echo(self, text: str = "") -> None:
        if self.json_mode:
            return
        print(text, file=self.stream)

    def raw(self, text: str) -> None:
        self.stream.write(text)
        self.stream.flush()

    def info(self, text: str) -> None:
        if self.quiet:
            return
        print(text, file=self.err_stream)

    def warn(self, text: str) -> None:
        print(f"warning: {text}", file=self.err_stream)

    def detail(self, text: str) -> None:
        if self.quiet:
            return
        print(text, file=self.err_stream)

    # ------------------------------------------------------------------ JSON
    def emit(self, data, human=None) -> None:
        """Emit a success payload: JSON envelope or human rendering."""
        if self.json_mode:
            json.dump({"ok": True, "data": data}, self.stream, ensure_ascii=False,
                      indent=2, sort_keys=False, default=str)
            self.stream.write("\n")
            return
        if human is not None:
            human()

    def emit_lines(self, lines) -> None:
        """Emit NDJSON, one object per line (used by streaming listings)."""
        if not self.json_mode:
            raise RuntimeError("emit_lines requires --json")
        for line in lines:
            json.dump(line, self.stream, ensure_ascii=False, default=str)
            self.stream.write("\n")

    # ----------------------------------------------------------------- tables
    def table(self, headers: list[str], rows: list[list[str]], *, align_right=(),
              indent: int = 0) -> None:
        if self.json_mode:
            return
        str_rows = [[str(cell) for cell in row] for row in rows]
        widths = [_width(h) for h in headers]
        for row in str_rows:
            for index, cell in enumerate(row):
                widths[index] = max(widths[index], _width(cell))
        prefix = " " * indent
        header = prefix + "  ".join(_pad(h, widths[i]) for i, h in enumerate(headers))
        self.echo(header.rstrip())
        self.echo(prefix + "  ".join("-" * widths[i] for i in range(len(headers))))
        for row in str_rows:
            cells = []
            for index, cell in enumerate(row):
                if index in align_right:
                    cells.append(" " * max(0, widths[index] - _width(cell)) + cell)
                else:
                    cells.append(_pad(cell, widths[index]))
            self.echo((prefix + "  ".join(cells)).rstrip())

    # ----------------------------------------------------------------- errors
    def error(self, exc: AppError) -> None:
        payload = {"ok": False, "error": {"type": type(exc).__name__,
                                           "message": exc.message}}
        if hasattr(exc, "to_dict"):
            payload["error"].update(exc.to_dict())  # type: ignore[union-attr]
        hint = exc.hint_text() if hasattr(exc, "hint_text") else exc.hint
        if hint:
            payload["error"]["hint"] = hint
        if self.json_mode:
            json.dump(payload, self.err_stream, ensure_ascii=False, indent=2)
            self.err_stream.write("\n")
            return
        print(f"error: {exc}", file=self.err_stream)
        if hint:
            print(f"  hint: {hint}", file=self.err_stream)


def confirm(prompt: str, *, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print(f"{prompt} -- 非交互环境需要加 --yes 确认。", file=sys.stderr)
        return False
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")
