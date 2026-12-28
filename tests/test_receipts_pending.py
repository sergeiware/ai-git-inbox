"""The receipts pending set and writer: merge order, the lock and its refusal, durability."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import git

from git_inbox import config as cfg
from git_inbox import journal, receipts
from git_inbox import state as rs
from git_inbox.gitrun import GitResult, run_git
from git_inbox.sender import InboxSender
from git_inbox.store import GitStore

MESSAGE_ID = "2026-01-02T0304Z-example-alpha-example-host-a-0a1b"
RECIPIENT = "example-beta@example-host-b"
REF = "refs/heads/git-inbox/example-host-b"
BOUND_S = 0.15
UNBOUNDED_S = 5.0


def _record(at: str = "2026-01-02T03:05:00Z", event: str = rs.EVENT_READ) -> rs.RecipientRecord:
    return receipts.build(
        message_id=MESSAGE_ID, recipient=RECIPIENT, event=event, at=at, evidence={"at": at}
    )


def _sender(repo: Path, runner=run_git) -> InboxSender:
    return InboxSender(
        repo=repo,
        machine="example-host-b",
        runner=runner,
        retention_days=None,
        sleep=lambda _s: None,
    )


def _offline(args, repo, stdin=None, *, timeout_s=None):
    if args[0] == "ls-remote":
        return GitResult(rc=128, err="fatal: unable to access remote\n")
    return run_git(args, repo, stdin, timeout_s=timeout_s)


class _NoPush:
    layout = receipts.DEFAULT_LAYOUT

    def commit_files(self, *_a, **_k):
        raise AssertionError("queue must not push")


def test_given_a_receipt_retried_later_when_the_push_lands_then_the_first_record_is_on_the_ref(
    clone_b, remote, tmp_path
):
    state = tmp_path / "state"
    first, retry = _record("2026-01-02T03:05:00Z"), _record("2026-01-02T03:09:00Z")

    failed = receipts.ReceiptWriter(sender=_sender(clone_b, _offline), state_dir=state).commit(
        [first]
    )
    landed = receipts.ReceiptWriter(sender=_sender(clone_b), state_dir=state).commit([retry])

    assert not failed.ok and failed.durable
    assert landed.ok and len(landed.committed) == 1
    stored = receipts.parse(git(remote, "show", f"{REF}:{landed.committed[0]}") + "\n")
    assert stored == first


def test_given_a_held_pending_lock_when_inspected_then_the_lock_file_names_the_pid_and_caller(
    tmp_path,
):
    pending = receipts.PendingReceipts(tmp_path / journal.RECEIPTS_PENDING, holder="notifier")
    lock_path = pending.spool.lock_path

    with pending.locked():
        held = lock_path.read_text(encoding="utf-8")
    released = lock_path.read_text(encoding="utf-8")

    assert held == f"pid={os.getpid()} caller=notifier\n"
    assert released == ""


def test_given_a_held_lock_when_a_commit_waits_past_its_bound_then_it_refuses_naming_the_holder(
    tmp_path,
):
    state = tmp_path / "state"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                f"""
                import os
                import sys
                from pathlib import Path
                from git_inbox import receipts
                pending = receipts.PendingReceipts(Path({str(state / journal.RECEIPTS_PENDING)!r}))
                with pending.locked(holder="stuck-notifier"):
                    print(os.getpid(), flush=True)
                    sys.stdin.readline()
                """
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        holder_pid = int(holder.stdout.readline())
        writer = receipts.ReceiptWriter(sender=_NoPush(), state_dir=state)
        started = time.monotonic()
        outcome = writer.commit([_record()], wait_s=BOUND_S)
        waited = time.monotonic() - started
    finally:
        holder.communicate("\n", timeout=UNBOUNDED_S)

    assert outcome.reason == (
        f"pending-receipts-busy: receipts-pending.jsonl.lock held by pid={holder_pid} "
        f"caller=stuck-notifier after {BOUND_S:g}s"
    )
    assert (outcome.ok, outcome.durable, outcome.pending) == (False, False, 1)
    assert BOUND_S <= waited < UNBOUNDED_S
    assert writer.pending.load() == []


@pytest.mark.skipif(not Path("/proc/locks").exists(), reason="reads the holder from /proc/locks")
def test_given_a_lock_held_without_a_holder_line_when_refused_then_it_names_the_flock_pid(
    tmp_path,
):
    import fcntl

    pending = receipts.PendingReceipts(tmp_path / journal.RECEIPTS_PENDING, lock_timeout_s=BOUND_S)
    pending.path.parent.mkdir(parents=True, exist_ok=True)
    with pending.spool.lock_path.open("a+") as raw:
        fcntl.flock(raw, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(journal.LockBusy) as busy, pending.locked():
            pass
        fcntl.flock(raw, fcntl.LOCK_UN)

    assert f"held by pid={os.getpid()} after {BOUND_S:g}s" in str(busy.value)


def test_given_a_held_lock_when_queued_with_a_bound_then_it_raises_then_queues_without_a_push(
    tmp_path,
):
    writer = receipts.ReceiptWriter(sender=_NoPush(), state_dir=tmp_path)

    started = time.monotonic()
    with writer.pending.locked(), pytest.raises(journal.LockBusy):
        writer.queue([_record()], wait_s=BOUND_S)
    assert time.monotonic() - started < UNBOUNDED_S
    assert writer.pending.load() == []

    writer.queue([_record()], wait_s=BOUND_S)
    assert writer.pending.load() == [_record()]


def test_given_receipts_flushing_when_the_body_runs_then_they_wait_in_the_flush_journal_first(
    tmp_path,
):
    pending = receipts.PendingReceipts(tmp_path / journal.RECEIPTS_PENDING)
    flush = receipts.PendingReceipts(tmp_path / receipts.RECEIPTS_PENDING_FLUSH)
    records = [_record(), _record(event=rs.EVENT_TAKEN)]

    with pending.flushing(records):
        during = (flush.load(), pending.load())
        with pending.locked(wait_s=0):
            pass

    assert during == (records, [])
    assert (flush.load(), pending.load()) == ([], records)


def test_given_a_rewrite_of_the_pending_set_when_saved_then_it_is_fsynced_and_0600(
    tmp_path, monkeypatch
):
    pending = receipts.PendingReceipts(tmp_path / journal.RECEIPTS_PENDING)
    pending.path.write_text("", encoding="utf-8")
    pending.path.chmod(0o644)
    synced: list[str] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        synced.append(os.readlink(f"/proc/self/fd/{fd}") if Path("/proc/self/fd").exists() else "")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    old_umask = os.umask(0)
    try:
        pending.save([_record()])
    finally:
        os.umask(old_umask)

    if os.name != "nt":
        assert stat.S_IMODE(pending.path.stat().st_mode) == 0o600
    assert len(synced) == 1 and synced[0] != str(pending.path)
    assert pending.load() == [_record()]


class _ByteLocks:
    """`msvcrt.locking` on one byte, backed by flock so two descriptors really contend."""

    LK_UNLCK, LK_NBLCK = 0, 2

    def __init__(self) -> None:
        import fcntl

        self._fcntl = fcntl
        self.calls: list[tuple[int, int, int]] = []

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        self.calls.append((mode, os.lseek(fd, 0, os.SEEK_CUR), nbytes))
        if mode == self.LK_UNLCK:
            self._fcntl.flock(fd, self._fcntl.LOCK_UN)
            return
        try:
            self._fcntl.flock(fd, self._fcntl.LOCK_EX | self._fcntl.LOCK_NB)
        except BlockingIOError:
            raise OSError(errno.EACCES, "Permission denied") from None


@pytest.mark.skipif(os.name == "nt", reason="drives the Windows branch through a flock-backed fake")
def test_given_no_fcntl_when_two_writers_contend_then_the_byte_lock_excludes_and_refuses_the_second(
    tmp_path, monkeypatch
):
    locks = _ByteLocks()
    monkeypatch.setattr(journal, "_fcntl", None)
    monkeypatch.setattr(journal, "_msvcrt", locks)
    path = tmp_path / journal.RECEIPTS_PENDING
    first = receipts.PendingReceipts(path, holder="notifier")
    second = receipts.PendingReceipts(path, lock_timeout_s=BOUND_S, holder="cli")

    with first.locked(), pytest.raises(journal.LockBusy) as busy, second.locked():
        pass
    with second.locked():
        pass

    assert "held by pid=" in str(busy.value) and "caller=notifier" in str(busy.value)
    assert {(mode, offset, nbytes) for mode, offset, nbytes in locks.calls} == {
        (locks.LK_NBLCK, journal._BYTE_LOCK_OFFSET, 1),
        (locks.LK_UNLCK, journal._BYTE_LOCK_OFFSET, 1),
    }


def test_given_a_pending_file_with_a_torn_multibyte_tail_when_loaded_then_the_whole_lines_load(
    tmp_path,
):
    pending = receipts.PendingReceipts(tmp_path / journal.RECEIPTS_PENDING)
    pending.save([_record()])
    with pending.path.open("ab") as handle:
        handle.write(b'{"torn": "\xe2\x82')

    assert pending.load() == [_record()]


@pytest.mark.parametrize(
    ("toml", "subject"),
    [
        ("", "receipts: 1"),
        ('receipts_subject_prefix = "example-inbox"\n', "example-inbox receipts: 1"),
    ],
)
def test_given_a_receipts_subject_prefix_when_a_receipt_is_put_then_the_commit_subject_carries_it(
    clone_b, remote, tmp_path, toml, subject
):
    config_file = tmp_path / "git-inbox.toml"
    config_file.write_text(
        f'host = "example-host-b"\nstate_dir = "{(tmp_path / "state").as_posix()}"\n{toml}',
        encoding="utf-8",
    )
    store = GitStore(repo=clone_b, config=cfg.load(clone_b, env={}, path=config_file))

    outcome = store.put_receipt(MESSAGE_ID, RECIPIENT, rs.EVENT_READ, {})

    assert outcome.written
    assert git(remote, "log", "-1", "--format=%s", REF) == subject


def test_given_neither_a_state_dir_nor_a_pending_set_when_a_writer_is_built_then_it_refuses():
    with pytest.raises(TypeError, match="state_dir or pending"):
        receipts.ReceiptWriter(sender=SimpleNamespace())


def test_given_a_writer_layout_and_a_sender_without_one_when_committed_then_paths_use_the_writers(
    tmp_path,
):
    pushed: dict[str, str] = {}

    def commit_files(files, *, subject, now=None):
        pushed.update(files)
        return SimpleNamespace(sent=True, path=",".join(files), commit="c0ffee", reason="")

    layout = receipts.Layout(inbox_dir="example/inbox")
    writer = receipts.ReceiptWriter(
        sender=SimpleNamespace(commit_files=commit_files), state_dir=tmp_path, layout=layout
    )

    outcome = writer.commit([_record()])

    expected = receipts.receipt_path(MESSAGE_ID, RECIPIENT, rs.EVENT_READ, layout)
    assert expected.startswith("example/inbox/_receipts/")
    assert (outcome.committed, list(pushed)) == ((expected,), [expected])
