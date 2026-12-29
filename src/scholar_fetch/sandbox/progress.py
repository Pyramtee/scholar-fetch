"""Thread-safe, machine-readable download progress events.

The adapter writes rate-limited ``PROGRESS {...}`` JSON lines to stderr.  The
host process is responsible for rendering those events as a TTY progress bar.
``speed`` is bytes per second and ``eta`` is seconds (or ``None`` when there is
not enough information yet).
"""

from __future__ import annotations

import json
import sys
import threading
import time
from typing import Callable, TextIO


class Progress:
    """Accumulate transferred bytes and emit rate-limited progress events.

    Progress is disabled for non-TTY streams and ``quiet`` jobs.  ``verbose``
    controls diagnostics, not the default terminal progress display.  A host
    that has already determined TTY availability can set ``job['progress_tty']``
    to override the stream check; this is useful when the adapter's stderr is a
    pipe inside the sandbox.
    """

    _EMIT_INTERVAL = 0.05

    def __init__(
        self,
        job: dict[str, object],
        total: int,
        stream: TextIO | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise ValueError("progress total must be a non-negative integer")
        self.total = total
        self.done = 0
        self._stream = sys.stderr if stream is None else stream
        self._clock = time.monotonic if clock is None else clock
        self._lock = threading.Lock()
        configured_tty = job.get("progress_tty")
        if configured_tty is None:
            try:
                tty = bool(self._stream.isatty())
            except (AttributeError, OSError, ValueError):
                tty = False
        else:
            tty = bool(configured_tty)
        self._enabled = tty and not bool(job.get("quiet"))
        self._started = self._clock() if self._enabled else 0.0
        self._last_emitted: float | None = None
        self._last_event: dict[str, object] | None = None
        self._closed = False

    def advance(self, amount: int) -> None:
        """Record newly transferred bytes and emit an update."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError("progress amount must be a non-negative integer")
        with self._lock:
            self.done = min(self.total, self.done + amount)
            self._emit_locked(force=self.done >= self.total)

    def resume(self, amount: int) -> None:
        """Exclude already downloaded bytes from the expected transfer total."""

        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError("progress resume amount must be a non-negative integer")
        with self._lock:
            if amount > self.total:
                raise ValueError("progress resume amount exceeds total")
            self.total -= amount
            self._emit_locked(force=True)

    def add_total(self, amount: int) -> None:
        """Increase the expected total, e.g. when a server ignores Range."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError("progress amount must be a non-negative integer")
        if not amount:
            return
        with self._lock:
            self.total += amount
            self._emit_locked(force=True)

    def close(self) -> None:
        """Flush the latest state, even if the update interval has not elapsed."""

        with self._lock:
            if self._closed:
                return
            if (
                self._last_event is not None
                and self._last_event["done"] == self._last_event["total"]
            ):
                self._closed = True
                return
            self._emit_locked(force=True)
            self._closed = True

    def __enter__(self) -> Progress:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def _emit_locked(self, *, force: bool = False) -> None:
        if not self._enabled or self._closed:
            return
        now = self._clock()
        if (
            not force
            and self._last_emitted is not None
            and now - self._last_emitted < self._EMIT_INTERVAL
        ):
            return
        elapsed = max(0.0, now - self._started)
        speed = self.done / elapsed if elapsed > 0 else 0.0
        if self.done >= self.total:
            eta = 0.0
        elif self.done > 0 and speed > 0:
            eta = (self.total - self.done) / speed
        else:
            eta = None
        event: dict[str, object] = {
            "done": self.done,
            "total": self.total,
            "speed": round(speed, 2),
            "eta": None if eta is None else round(eta, 1),
        }
        try:
            self._stream.write("PROGRESS " + json.dumps(event) + "\n")
            self._stream.flush()
            self._last_emitted = now
            self._last_event = event
        except (OSError, ValueError):
            # A closed progress stream must never fail an otherwise valid download.
            self._enabled = False
