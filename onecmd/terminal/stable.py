"""Terminal output stability helpers.

Extracted from onecmd.manager.queue so they can be used without the old
manager layer.  A "backend" here is anything with ``capture(term_id)``.

  wait_stable(backend, term_id, ...)        -> final output once it stops changing
  has_pending_command(baseline, output)     -> text typed at a prompt, Enter not registered
"""
from __future__ import annotations

import threading
import time
from typing import Protocol

DEFAULT_STABLE_SECONDS: float = 5.0
STABILITY_POLL: float = 0.5
MAX_STABILITY_WAIT: float = 300.0


class CaptureBackend(Protocol):
    def capture(self, term_id: str) -> str | None: ...


def wait_stable(
    backend: CaptureBackend, terminal_id: str,
    stable_seconds: float = DEFAULT_STABLE_SECONDS,
    cancel_event: threading.Event | None = None,
    max_wait: float = MAX_STABILITY_WAIT,
    baseline: str | None = None,
) -> str:
    """Wait until terminal output stops changing.  Returns final output.

    If *baseline* is provided, output must first differ from it before
    stability timing begins (prevents premature "stable" on laggy terminals).
    """
    start = time.time()
    prev_output: str | None = None
    last_change = start
    saw_change = baseline is None

    while True:
        if cancel_event and cancel_event.is_set():
            return backend.capture(terminal_id) or ""
        if time.time() - start > max_wait:
            return backend.capture(terminal_id) or ""
        output = backend.capture(terminal_id) or ""
        if not saw_change:
            if output != baseline:
                saw_change = True
                last_change = time.time()
                prev_output = output
        elif output != prev_output:
            last_change = time.time()
            prev_output = output
        elif time.time() - last_change >= stable_seconds:
            return output
        if cancel_event:
            cancel_event.wait(STABILITY_POLL)
        else:
            time.sleep(STABILITY_POLL)


def has_pending_command(baseline: str, output: str) -> bool:
    """Detect keys typed at a prompt but not submitted (no Enter)."""
    base_lines = baseline.rstrip("\n").split("\n")
    out_lines = output.rstrip("\n").split("\n")
    if not base_lines or not out_lines:
        return False
    if len(base_lines) == len(out_lines):
        bl, ol = base_lines[-1].rstrip(), out_lines[-1].rstrip()
        if len(ol) > len(bl) and ol.startswith(bl):
            return True
    return False
