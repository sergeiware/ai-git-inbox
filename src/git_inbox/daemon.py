"""The standalone watcher daemon: poll at the configured interval until stopped."""

from __future__ import annotations

import threading
from collections.abc import Callable

from git_inbox.watch import PollReport, Watcher


def run(
    watcher: Watcher,
    *,
    interval_s: float,
    stop: threading.Event | None = None,
    max_polls: int | None = None,
    on_poll: Callable[[PollReport], None] = lambda _report: None,
) -> int:
    """Poll, then wait `interval_s`, until `stop` is set or `max_polls` ran. Returns the count."""
    stop = stop or threading.Event()
    polls = 0
    while not stop.is_set():
        on_poll(watcher.poll())
        polls += 1
        if max_polls is not None and polls >= max_polls:
            break
        stop.wait(interval_s)
    return polls
