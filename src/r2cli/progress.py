"""Single-line progress reporting on stderr (auto-off for non-TTY and --json)."""

from __future__ import annotations

import sys
import time

from .util import human_bytes, human_duration


class Progress:
    def __init__(self, label: str, total: int | None, *, enabled: bool | None = None,
                 stream=None, min_interval: float = 0.1):
        self.label = label
        self.total = total or 0
        self.stream = stream or sys.stderr
        if enabled is None:
            enabled = hasattr(self.stream, "isatty") and self.stream.isatty()
        self.enabled = bool(enabled)
        self.done = 0
        self._start = time.monotonic()
        self._last_draw = 0.0
        self._min_interval = min_interval
        self._closed = False
        self._note = ""

    # ------------------------------------------------------------------ events
    def update(self, n: int) -> None:
        self.done += int(n)
        now = time.monotonic()
        if now - self._last_draw >= self._min_interval:
            self._last_draw = now
            self._draw()

    def note(self, text: str) -> None:
        self._note = text
        if self.enabled:
            self._draw()

    def finish(self, suffix: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        if not self.enabled:
            return
        elapsed = max(1e-6, time.monotonic() - self._start)
        rate = self.done / elapsed
        line = (f"\r{self.label}  {human_bytes(self.done)}  {elapsed:.1f}s  "
                f"{human_bytes(rate)}/s{suffix}")
        self.stream.write(line + " " * 8 + "\n")
        self.stream.flush()

    def close(self) -> None:
        if not self._closed and self.enabled:
            self.stream.write("\n")
            self.stream.flush()
        self._closed = True

    # ------------------------------------------------------------------ render
    def _draw(self) -> None:
        if not self.enabled:
            return
        elapsed = max(1e-6, time.monotonic() - self._start)
        rate = self.done / elapsed
        if self.total:
            pct = min(100.0, 100.0 * self.done / self.total)
            rest = self.total - self.done
            eta = human_duration(rest / rate) if rate > 0 else "?"
            body = (f"{self.label}  {pct:5.1f}%  {human_bytes(self.done)}/"
                    f"{human_bytes(self.total)}  {human_bytes(rate)}/s  ETA {eta}")
        else:
            body = f"{self.label}  {human_bytes(self.done)}  {human_bytes(rate)}/s"
        if self._note:
            body += f"  [{self._note}]"
        width = 110
        if len(body) > width:
            body = body[: width - 1] + "…"
        self.stream.write("\r" + body + " " * max(0, width - len(body)))
        self.stream.flush()


def progress_factory(enabled: bool, stream=None):
    def factory(label: str, total: int | None) -> Progress:
        return Progress(label, total, enabled=enabled, stream=stream)
    return factory
