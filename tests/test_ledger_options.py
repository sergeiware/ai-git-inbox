"""The delivered ledger's options for a host that runs its own loop over it: lock waits and
their refusals, lock order, unreadable wording, unlocked and sliced reads, and the spool hooks.
Every default is the standalone watcher's."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from git_inbox.journal import LockBusy, SpoolUnreadable
from git_inbox.watch import (
    LEDGER_BUSY,
    LEDGER_DEADLINE,
    LEDGER_LOCK_TIMEOUT,
    Ledger,
    LedgerUnreadable,
    LedgerView,
    fold,
)

HOLD = """
import sys
from pathlib import Path
from git_inbox.watch import Ledger
import os
with Ledger(Path(sys.argv[1])).locked():
    print(f"held {os.getpid()}", flush=True)
    sys.stdin.readline()
"""


class Refused(Exception):
    def __init__(self, lock: Path, reason: str) -> None:
        super().__init__(reason)
        self.lock, self.reason = lock, reason


class HostUnreadable(LedgerUnreadable):
    pass


@pytest.fixture
def ledger_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "delivered.jsonl"


@pytest.fixture
def held_elsewhere(ledger_path: Path) -> Iterator[subprocess.Popen]:
    """Another process holding the ledger's lock until the test ends."""
    child = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(ledger_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout is not None
    word, pid = child.stdout.readline().split()
    assert word == "held"
    child.holder_pid = int(pid)
    yield child
    assert child.stdin is not None
    child.stdin.write("\n")
    child.stdin.close()
    child.wait(timeout=30)


def _records(*ids: str) -> list[dict]:
    return [{"id": i, "outcome": "written", "at": "2026-12-12T08:00:00Z"} for i in ids]


def test_given_a_lock_held_past_the_bound_when_no_option_is_set_then_lockbusy_names_the_holder(
    ledger_path: Path, held_elsewhere: subprocess.Popen
) -> None:
    with pytest.raises(LockBusy) as refused, Ledger(ledger_path).locked(0.2):
        pass

    assert str(refused.value) == (
        f"spool-busy: delivered.jsonl.lock held by pid={held_elsewhere.holder_pid} "
        "caller=git-inbox after 0.2s"
    )


@pytest.mark.parametrize(
    ("options", "call", "reason"),
    [
        ({}, {"blocking": False}, LEDGER_BUSY),
        ({}, {"wait_s": 0.2}, LEDGER_LOCK_TIMEOUT),
        ({"lock_wait_s": 0.2}, {}, LEDGER_LOCK_TIMEOUT),
        ({"deadline_in": 0.2}, {}, LEDGER_DEADLINE),
    ],
)
def test_given_a_lock_held_past_the_bound_when_a_busy_error_is_set_then_it_raises_with_the_reason(
    ledger_path: Path, held_elsewhere: subprocess.Popen, options: dict, call: dict, reason: str
) -> None:
    if "deadline_in" in options:
        options = {"deadline": time.monotonic() + options["deadline_in"]}
    ledger = Ledger(ledger_path, busy_error=Refused, **options)
    started = time.monotonic()

    with pytest.raises(Refused) as refused:
        with ledger.locked(**call):
            ledger.append(_records("m-1"))

    assert time.monotonic() - started < 5
    assert (refused.value.lock, refused.value.reason) == (
        ledger_path.with_name("delivered.jsonl.lock"),
        reason,
    )
    assert not ledger_path.exists()


def test_given_a_lock_order_reason_when_the_lock_is_held_elsewhere_then_it_is_tried_once(
    ledger_path: Path, held_elsewhere: subprocess.Popen
) -> None:
    ledger = Ledger(
        ledger_path,
        lock_wait_s=3.0,
        lock_order=lambda: "ledger-after-host-lock",
        busy_error=Refused,
    )
    started = time.monotonic()

    with pytest.raises(Refused) as refused, ledger.locked():
        pass

    assert time.monotonic() - started < 1
    assert refused.value.reason == "ledger-after-host-lock"


def test_given_a_lock_order_reason_when_this_thread_already_holds_the_ledger_then_it_is_reused(
    ledger_path: Path,
) -> None:
    asked: list[str] = []

    def order() -> str:
        asked.append("asked")
        return "ledger-after-host-lock" if len(asked) > 1 else ""

    ledger = Ledger(ledger_path, lock_order=order, busy_error=Refused)
    with ledger.locked():
        ledger.append(_records("m-1"))

    assert asked == ["asked"]
    assert [r["id"] for r in ledger.records()] == ["m-1"]


def test_given_an_infinite_wait_when_the_holder_releases_then_the_lock_is_taken(
    ledger_path: Path,
) -> None:
    ledger = Ledger(ledger_path, lock_wait_s=math.inf)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with Ledger(ledger_path).locked():
            held.set()
            release.wait(30)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert held.wait(10)
    threading.Timer(0.3, release.set).start()
    started = time.monotonic()
    ledger.append(_records("m-1"))

    assert time.monotonic() - started >= 0.2
    thread.join(10)
    assert [r["id"] for r in ledger.records()] == ["m-1"]


def _corrupt(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    first, second = (json.dumps(r) for r in _records("m-1", "m-2"))
    path.write_text(f"{first}\nnot json\n{second}\n", encoding="utf-8")


def test_given_a_corrupt_middle_line_when_read_then_the_default_names_the_file_and_line(
    ledger_path: Path,
) -> None:
    _corrupt(ledger_path)

    with pytest.raises(LedgerUnreadable) as refused:
        Ledger(ledger_path).read()

    assert str(refused.value) == f"{ledger_path} unreadable (line 2 is not JSON)"


@pytest.mark.parametrize("read", ["read", "read_snapshot", "records", "sliced", "compact"])
def test_given_a_corrupt_middle_line_when_a_host_names_its_error_then_every_read_raises_it(
    ledger_path: Path, read: str
) -> None:
    _corrupt(ledger_path)
    ledger = Ledger(
        ledger_path,
        unreadable=HostUnreadable,
        unreadable_label="ledger-unreadable",
        compact_above=0,
    )
    calls = {
        "sliced": lambda: ledger.sliced(lambda _r: True),
        "compact": lambda: ledger.compact(retention_days=30, now=dt.datetime.now(dt.UTC)),
    }

    with pytest.raises(HostUnreadable, match=r"^ledger-unreadable \(line 2 is not JSON\)$"):
        calls.get(read, getattr(ledger, read))()


def test_given_a_directory_where_the_ledger_is_when_read_then_it_is_unreadable_not_empty(
    ledger_path: Path,
) -> None:
    ledger_path.mkdir(parents=True)

    with pytest.raises(
        SpoolUnreadable, match=r"^ledger-unreadable \((IsADirectoryError|PermissionError)\)$"
    ):
        Ledger(ledger_path, unreadable_label="ledger-unreadable").read()


def test_given_lock_reads_when_the_lock_is_held_elsewhere_then_read_waits_and_the_snapshot_does_not(
    ledger_path: Path,
) -> None:
    Ledger(ledger_path).append(_records("m-1"))
    ledger = Ledger(ledger_path, lock_reads=True, lock_wait_s=0.2, busy_error=Refused)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with Ledger(ledger_path).locked():
            held.set()
            release.wait(30)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert held.wait(10)
    try:
        assert ledger.read_snapshot().done_ids == {"m-1"}
        with pytest.raises(Refused):
            ledger.read()
        assert Ledger(ledger_path).read().done_ids == {"m-1"}
    finally:
        release.set()
        thread.join(10)


def test_given_a_predicate_when_sliced_then_every_record_of_each_named_id_comes_back_in_order(
    ledger_path: Path,
) -> None:
    ledger = Ledger(ledger_path)
    ledger.append(
        [
            {"id": "m-1", "outcome": "written", "targets": ["alpha"]},
            {"id": "m-2", "outcome": "written", "targets": ["beta"]},
            {"id": "m-1", "slug": "alpha", "outcome": "delivered"},
        ]
    )

    sliced = ledger.sliced(lambda r: "alpha" in r.get("targets", []))

    assert [(r["id"], r["outcome"]) for r in sliced] == [
        ("m-1", "written"),
        ("m-1", "delivered"),
    ]


def test_given_spool_hooks_when_appended_then_holder_line_stays_and_fsync_and_mode_are_the_hosts(
    ledger_path: Path,
) -> None:
    synced: list[int] = []

    def note(fd: int) -> None:
        os.write(fd, b"pid=1 host-loop\n")

    ledger = Ledger(ledger_path, note_holder=note, fsync=synced.append, mode=0o600)
    ledger.append(_records("m-1"))

    assert ledger_path.with_name("delivered.jsonl.lock").read_text() == "pid=1 host-loop\n"
    assert len(synced) == 1
    if os.name != "nt":
        assert ledger_path.stat().st_mode & 0o777 == 0o600


def test_given_no_spool_hooks_when_appended_then_the_holder_line_is_cleared_on_release(
    ledger_path: Path,
) -> None:
    Ledger(ledger_path).append(_records("m-1"))

    assert ledger_path.with_name("delivered.jsonl.lock").read_text() == ""


def test_given_no_records_when_appended_then_no_file_is_written(ledger_path: Path) -> None:
    Ledger(ledger_path).append([])

    assert not ledger_path.exists()


def test_given_compaction_bounds_on_the_ledger_when_compact_names_none_then_they_apply(
    ledger_path: Path,
) -> None:
    old = "2026-01-01T00:00:00Z"
    ledger = Ledger(ledger_path, compact_above=4, compact_keep=2)
    ledger.append(
        [{"id": f"2026-01-01T0000Z-m-{n}", "outcome": "written", "at": old} for n in range(5)]
    )

    assert ledger.compact(retention_days=30, now=dt.datetime(2026, 12, 12, tzinfo=dt.UTC))
    assert [r["id"] for r in ledger.records()] == ["2026-01-01T0000Z-m-3", "2026-01-01T0000Z-m-4"]


def test_given_records_folded_one_at_a_time_when_compared_then_the_view_is_the_ledgers(
    ledger_path: Path,
) -> None:
    records = [
        {"id": "m-1", "outcome": "written", "targets": ["alpha"], "blob": "b1", "pending": []},
        {"id": "m-1", "slug": "alpha", "outcome": "delivered", "via": "read"},
        {"id": "m-2", "outcome": "held", "held": ["beta"]},
    ]
    ledger = Ledger(ledger_path, read_via="read")
    ledger.append(records)
    view = LedgerView(lines=len(records))

    for record in records:
        fold(view, record, "read")

    assert view == ledger.read()
    assert view.read_claims == {("m-1", "alpha")}


@pytest.mark.parametrize("raw", [b"\xff\xfe", b'{"id": "m-1"}\n\xff\xfe', b'\xff\n{"id": "m-1"}\n'])
def test_given_bytes_that_are_not_utf8_when_read_strictly_then_even_a_last_line_is_unreadable(
    ledger_path: Path, raw: bytes
) -> None:
    ledger_path.parent.mkdir(parents=True)
    ledger_path.write_bytes(raw)

    with pytest.raises(LedgerUnreadable, match=r"\(line \d is not UTF-8\)$"):
        Ledger(ledger_path).read()
