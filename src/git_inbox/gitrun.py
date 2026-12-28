"""The default `GitRunner`: one bounded, non-interactive git call that never raises.

A timeout or a missing git is an `rc` like any other. Text mode is UTF-8 on every OS, with CRLF
folded to LF and undecodable bytes replaced, so a peer's message cannot make the runner raise.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

DEFAULT_GIT_TIMEOUT_S = 60.0
NON_INTERACTIVE_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
TIMEOUT_RC = 124


@dataclass(frozen=True)
class GitResult:
    rc: int
    out: str = ""
    err: str = ""
    #: stdout as git wrote it, set when `stdin` was bytes: a reader that counts bytes
    #: (`cat-file --batch`) passes its request as bytes.
    raw: bytes = b""


class GitRunner(Protocol):
    def __call__(
        self,
        args: list[str],
        repo: Path,
        stdin: str | bytes | None = None,
        *,
        timeout_s: float | None = None,
    ) -> GitResult: ...


def run_git(
    args: list[str],
    repo: Path,
    stdin: str | bytes | None = None,
    *,
    timeout_s: float | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> GitResult:
    env = {**os.environ, **(extra_env or {}), **NON_INTERACTIVE_GIT_ENV}
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            ["git", *args],
            cwd=str(repo),
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            **_OWN_GROUP,
        )
    except OSError as exc:
        return GitResult(rc=127, err=f"{type(exc).__name__}: {exc.strerror or exc}")
    try:
        stdout, stderr = proc.communicate(
            input=stdin.encode("utf-8") if isinstance(stdin, str) else stdin,
            timeout=DEFAULT_GIT_TIMEOUT_S if timeout_s is None else timeout_s,
        )
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        return GitResult(rc=TIMEOUT_RC, err=f"git {args[0]} timed out")
    except BaseException:
        _kill_tree(proc)
        raise

    def text(raw: bytes) -> str:
        return raw.decode("utf-8", errors="replace").replace("\r\n", "\n")

    return GitResult(
        rc=proc.returncode,
        out=text(stdout).strip(),
        err=text(stderr),
        raw=stdout if isinstance(stdin, bytes) else b"",
    )


#: Git runs in its own process group (POSIX session, Windows process group), so a timeout can
#: stop every process it started, helpers and hooks included, not only git itself.
_OWN_GROUP: dict = (
    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    if sys.platform == "win32"
    else {"start_new_session": True}
)
#: How long a killed git's pipes are waited on before the call returns without them.
KILL_GRACE_S = 2.0


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop `proc` and everything it started, then reap it; never waits past KILL_GRACE_S.

    A timeout that killed only git left a helper or a hook it started holding the output
    pipes; on Windows the runner then read them until that process finished. The pipes are
    left to the reader threads rather than closed: on Windows a close blocks while another
    thread's read of the same pipe is pending, and the reads end once the group is gone.
    """
    try:
        if sys.platform == "win32":
            subprocess.Popen(  # noqa: S603, S607 - fixed argv, no shell
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).wait(timeout=KILL_GRACE_S)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=KILL_GRACE_S)


class DeadlineExceeded(Exception):
    """A read ran past the deadline :func:`deadline_runner` set, so its answer is unknown."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        super().__init__(f"deadline exceeded ({seconds:g}s)")


def deadline_runner(runner: GitRunner, seconds: float) -> GitRunner:
    """`runner` with one deadline, `seconds` from now, over every call it makes.

    Each call is bounded by what is left of the deadline when its own bound is longer. A call
    that starts after the deadline, or that returns past it, raises :class:`DeadlineExceeded`,
    so a read never folds an answer that finished late.
    """
    deadline = time.monotonic() + seconds

    def bounded(
        args: list[str],
        repo: Path,
        stdin: str | bytes | None = None,
        *,
        timeout_s: float | None = None,
    ) -> GitResult:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DeadlineExceeded(seconds)
        result = runner(
            args,
            repo,
            stdin,
            timeout_s=remaining if timeout_s is None else min(remaining, timeout_s),
        )
        if time.monotonic() >= deadline:
            raise DeadlineExceeded(seconds)
        return result

    return bounded


_URL_USERINFO = re.compile(r"(://)[^/@\s]+@")
#: Upper bound on a refusal reason, so one refused push cannot flood a log.
REFUSAL_REASON_MAX = 300
_REFUSAL_SEPARATOR = " ... "
_ACTIONABLE_LINE = re.compile(r"\b(?:error|fatal|rejected|refused|denied)\b", re.IGNORECASE)


def _clip(line: str, budget: int) -> str:
    return line if len(line) <= budget else line[: budget - 3] + "..."


def _clip_cause(line: str) -> str:
    """A cause line within the bound, keeping its closing `(detail)` whole when that fits."""
    prefix, opening, detail = line.partition(" (")
    if opening and detail.endswith(")") and len(detail) < REFUSAL_REASON_MAX:
        room = REFUSAL_REASON_MAX - len(detail) - len(opening)
        return f"{_clip(prefix, room)} ({detail}" if room >= len("...") else f"({detail}"
    return _clip(line, REFUSAL_REASON_MAX)


def refusal_reason(result: GitResult) -> str:
    """A failed call's first and last non-empty stderr lines, one line, URL userinfo masked.

    A refusing hook prints its own reason first and git prints `error: failed to push some
    refs` last, so the last line alone names the push and loses the cause. When the first line
    is only a notice, the cause sits between them, so a `cannot lock ref` line anywhere, else the
    first middle line naming an error, fatal, rejection, refusal or denial, is kept too and has
    first claim on the bound.
    """
    lines = [
        _URL_USERINFO.sub(r"\1<redacted>@", line.strip())
        for line in result.err.splitlines()
        if line.strip()
    ]
    if not lines:
        return str(result.rc)
    cause = next((line for line in lines if "cannot lock ref" in line.lower()), None)
    if cause is None:
        cause = next(
            (
                line
                for line in lines[1:-1]
                if _ACTIONABLE_LINE.search(line) or "cannot lock" in line.lower()
            ),
            None,
        )
    if cause is not None:
        head = [lines[0]] if lines[0] != cause else []
        tail = [lines[-1]] if lines[-1] != cause else []
        context = len(head) + len(tail)
        remaining = REFUSAL_REASON_MAX - len(cause) - context * len(_REFUSAL_SEPARATOR)
        if remaining < context * len("..."):
            return _clip_cause(cause)
        if tail:
            tail = [_clip(tail[0], remaining - len(head) * len("..."))]
            remaining -= len(tail[0])
        return _REFUSAL_SEPARATOR.join([*(_clip(line, remaining) for line in head), cause, *tail])
    kept = [lines[0]] if len(lines) == 1 else [lines[0], lines[-1]]
    budget = (REFUSAL_REASON_MAX - len(_REFUSAL_SEPARATOR) * (len(kept) - 1)) // len(kept)
    return _REFUSAL_SEPARATOR.join(_clip(line, budget) for line in kept)
