"""Small JSONL files under the state dir, read and rewritten under one lock.

Three spools use it: `send-pending.jsonl` (a send journaled before its first write, removed once
the store confirms it), `receipts-pending.jsonl` (receipts a failed push left behind) and the
watcher's `delivered.jsonl` ledger. The lock is held to read and to rewrite, never across a push.
A rewrite is atomic (temp + fsync + rename) and leaves the file 0600. An append first truncates a
torn last line (the fragment of a crashed append), so the new record never joins it into a
corrupt middle line.

The lock is an exclusive `flock` on `<spool>.lock`, or a one-byte `msvcrt` lock where there is no
`fcntl` (Windows), taken past the holder line so a waiter can still read it. The holder writes
`pid=<pid> caller=<holder>` into the lock file, so a caller still waiting past its bound is
refused with `LockBusy` naming who holds it. A host that keeps its own holder line, its own
refusal type or its own fsync passes `note_holder`, `busy` or `fsync`; an infinite wait blocks in
the lock call rather than polling.
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import fcntl as _fcntl
except ImportError:  # Windows
    _fcntl = None  # type: ignore[assignment]
try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]

SEND_PENDING = "send-pending.jsonl"
RECEIPTS_PENDING = "receipts-pending.jsonl"
DELIVERED = "delivered.jsonl"
DEFAULT_LOCK_TIMEOUT_S = 10.0
DEFAULT_HOLDER = "git-inbox"
_LOCK_POLL_S = 0.05
_MAX_HOLDER_LEN = 200
_BYTE_LOCK_OFFSET = 1 << 20
_PROC_LOCKS_MIN_FIELDS = 6
_BUSY_ERRNOS = (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK)


class LockBusy(OSError):
    """The spool's lock stayed held past the wait."""


class SpoolUnreadable(RuntimeError):
    """A strict load met a line it cannot read anywhere but at the torn tail."""


def _try_lock(fd: int) -> bool:
    """Take the exclusive lock without blocking; False when another holder has it."""
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        else:
            os.lseek(fd, _BYTE_LOCK_OFFSET, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        if isinstance(exc, BlockingIOError) or exc.errno in _BUSY_ERRNOS:
            return False
        raise
    return True


def _lock_blocking(fd: int) -> None:
    _fcntl.flock(fd, _fcntl.LOCK_EX)


def _unlock(fd: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
    else:
        os.lseek(fd, _BYTE_LOCK_OFFSET, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)


def _proc_locks_holder(lock_path: Path) -> str:
    """`pid=<n>` of the flock holder from /proc/locks, or "" where that is unreadable."""
    try:
        st = lock_path.stat()
        target = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
        lines = Path("/proc/locks").read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, AttributeError):
        return ""
    for line in lines:
        parts = line.split()
        if len(parts) >= _PROC_LOCKS_MIN_FIELDS and parts[1] == "FLOCK" and parts[5] == target:
            return f"pid={parts[4]}"
    return ""


def lock_holder(lock_path: Path) -> str:
    """The holder line in `lock_path`, else the /proc/locks pid, else "unknown"."""
    try:
        text = lock_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        text = ""
    first = text.splitlines()[0].strip() if text else ""
    if first:
        return first[:_MAX_HOLDER_LEN]
    return _proc_locks_holder(lock_path) or "unknown"


def _write_holder(fd: int, line: str) -> None:
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, line.encode("utf-8"))


@dataclass
class Spool:
    path: Path
    lock_timeout_s: float | None = None
    holder: str = DEFAULT_HOLDER
    busy_label: str = "spool-busy"
    #: Called with the held lock's descriptor in place of writing `pid=<pid> caller=<holder>`;
    #: the line it writes is left in place when the lock is released.
    note_holder: Callable[[int], None] | None = None
    #: Called in place of `os.fsync`.
    fsync: Callable[[int], None] | None = None
    #: The error a strict load raises, and the words before its `(<detail>)`; empty words read
    #: `<path> unreadable`.
    unreadable: type[SpoolUnreadable] = SpoolUnreadable
    unreadable_label: str = ""
    #: Permission bits an append sets on the file; None leaves them as created.
    mode: int | None = None

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    @contextlib.contextmanager
    def locked(
        self,
        wait_s: float | None = None,
        *,
        holder: str | None = None,
        busy: Callable[[Path], BaseException] | None = None,
    ) -> Iterator[None]:
        """Hold the lock, waiting at most `wait_s`, else `lock_timeout_s`, else 10 s.

        Past that bound it raises `busy(<lock file>)`, else `LockBusy`: `<busy_label>: <lock
        file> held by <holder> after <wait>s`. A wait of 0 tries once; an infinite one blocks.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if wait_s is None:
            wait_s = DEFAULT_LOCK_TIMEOUT_S if self.lock_timeout_s is None else self.lock_timeout_s
        lock_path = self.lock_path
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if math.isinf(wait_s) and _fcntl is not None:
                _lock_blocking(fd)
            else:
                self._wait(fd, wait_s, busy)
            if self.note_holder is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                self.note_holder(fd)
            else:
                _write_holder(fd, f"pid={os.getpid()} caller={holder or self.holder}\n")
            try:
                yield
            finally:
                if self.note_holder is None:
                    _write_holder(fd, "")
                _unlock(fd)
        finally:
            os.close(fd)

    def _wait(self, fd: int, wait_s: float, busy: Callable[[Path], BaseException] | None) -> None:
        deadline = time.monotonic() + max(0.0, wait_s)
        while not _try_lock(fd):
            left = deadline - time.monotonic()
            if left <= 0:
                if busy is not None:
                    raise busy(self.lock_path)
                raise LockBusy(
                    f"{self.busy_label}: {self.lock_path.name} held by "
                    f"{lock_holder(self.lock_path)} after {wait_s:g}s"
                )
            time.sleep(min(_LOCK_POLL_S, left))

    def _fsync(self, fd: int) -> None:
        (self.fsync or os.fsync)(fd)

    def _unreadable(self, detail: str) -> SpoolUnreadable:
        return self.unreadable(f"{self.unreadable_label or f'{self.path} unreadable'} ({detail})")

    def read_lines(self, *, strict: bool = False) -> list[bytes]:
        """The file's lines, unparsed; [] when it is absent. `strict` as :meth:`load`."""
        try:
            return self.path.read_bytes().splitlines()
        except FileNotFoundError:
            return []
        except OSError as exc:
            if not strict:
                raise
            raise self._unreadable(type(exc).__name__) from exc

    def iter_records(self, lines: list[bytes], *, strict: bool = False) -> Iterator[dict[str, Any]]:
        """Each line's record, parsed as it is reached, so a caller need not hold them all.

        Records are written as ASCII JSON, so a torn tail is still valid UTF-8: `strict` raises
        for a line that is not, wherever it is."""
        for number, line in enumerate(lines, start=1):
            try:
                record = json.loads(line.decode("utf-8"))
            except UnicodeDecodeError:
                if strict:
                    raise self._unreadable(f"line {number} is not UTF-8") from None
                record = None
            except ValueError:
                record = None
            if isinstance(record, dict):
                yield record
            elif strict and number < len(lines):
                raise self._unreadable(f"line {number} is not JSON")

    def load(self, *, strict: bool = False) -> list[dict[str, Any]]:
        """Every record in order. Lenient by default: an unreadable line is skipped.

        `strict` skips only a torn LAST line and raises :class:`SpoolUnreadable` for any other
        line that is not a JSON object, and for a file it cannot read: a reader that would
        rebuild its state from a partial fold must stop instead.
        """
        return list(self.iter_records(self.read_lines(strict=strict), strict=strict))

    def save(self, records: Iterable[dict[str, Any]]) -> None:
        """Atomic, fsynced rewrite into a 0600 file; a crash leaves the previous file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                self._fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def append(self, records: Iterable[dict[str, Any]]) -> None:
        """Append whole lines; a reader never sees a partial record of an earlier append."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(json.dumps(r, sort_keys=True) + "\n" for r in records)
        self._drop_torn_tail()
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            self._fsync(handle.fileno())
        if self.mode is not None:
            os.chmod(self.path, self.mode)

    def _drop_torn_tail(self) -> None:
        try:
            handle = open(self.path, "r+b")
        except FileNotFoundError:
            return
        with handle:
            if handle.seek(0, os.SEEK_END) == 0:
                return
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) == b"\n":
                return
            handle.seek(0)
            handle.truncate(handle.read().rfind(b"\n") + 1)


def send_queue(state_dir: Path) -> Spool:
    return Spool(state_dir / SEND_PENDING)


def queue_send(state_dir: Path, *, message_id: str, path: str, text: str, at: str) -> None:
    spool = send_queue(state_dir)
    with spool.locked():
        kept = [r for r in spool.load() if r.get("id") != message_id]
        spool.save([*kept, {"id": message_id, "path": path, "text": text, "queued_at": at}])


def unqueue_send(state_dir: Path, ids: set[str]) -> None:
    spool = send_queue(state_dir)
    with spool.locked():
        spool.save(r for r in spool.load() if r.get("id") not in ids)
