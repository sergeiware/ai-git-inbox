"""Lifecycle receipts: their paths, records, the pending set, the writer and the reader.

A receipt is one JSON file in the `recipient-state/1` shape at

    <inbox_dir>/_receipts/<YYYY-MM-DD>/<message-dir>/<slug>@<machine>.<event>.json

on the ACTING machine's own inbox ref. No machine writes another machine's ref. The path is
deterministic, so a receipt is written at most once: a second write of the same (message,
recipient, event) leaves the tip tree unchanged and pushes nothing. A failed push loses nothing:
the writer keeps the pending set on disk and folds it into the next write.

The pending set keeps the FIRST record queued for each receipt path, so a receipt retried after
a failed push keeps the `at` and evidence it was built with.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from git_inbox import state as rs
from git_inbox.config import Layout
from git_inbox.envelope import DEFAULT_LAYOUT, receipt_day
from git_inbox.journal import DEFAULT_HOLDER, RECEIPTS_PENDING, LockBusy, Spool
from git_inbox.sender import InboxSender

RUNG = rs.RUNG_GIT_INBOX
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
LEGACY_DIR_PREFIX = "legacy-"
RECEIPTS_PENDING_FLUSH = "receipts-pending-flush.jsonl"
PENDING_BUSY = "pending-receipts-busy"


def iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def receipt_dir_name(message_id: str) -> str:
    """The message id itself, or `legacy-<16 hex>` for an id that is not one path segment."""
    if _SAFE_SEGMENT_RE.match(message_id):
        return message_id
    return LEGACY_DIR_PREFIX + hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:16]


def message_receipts_dir(message_id: str, layout: Layout = DEFAULT_LAYOUT) -> str:
    directory = receipt_dir_name(message_id)
    return f"{layout.receipts_root}/{receipt_day(directory, layout)}/{directory}"


def receipt_path(
    message_id: str, recipient: str, event: str, layout: Layout = DEFAULT_LAYOUT
) -> str:
    return f"{message_receipts_dir(message_id, layout)}/{recipient}.{event}.json"


def is_receipt_path(path: str, layout: Layout = DEFAULT_LAYOUT) -> bool:
    return path.startswith(f"{layout.receipts_root}/") and path.endswith(".json")


def build(
    *,
    message_id: str,
    recipient: str,
    event: str,
    at: str,
    message_ref: str = "",
    evidence: Mapping[str, Any] | None = None,
) -> rs.RecipientRecord:
    return rs.RecipientRecord(
        rung=RUNG,
        message_id=message_id,
        recipient=recipient,
        event=event,
        at=at,
        extra={"message_ref": message_ref, "evidence": dict(evidence or {})},
    )


def render(record: rs.RecipientRecord) -> str:
    return json.dumps(record.as_dict(), indent=2, sort_keys=True) + "\n"


def parse(text: str) -> rs.RecipientRecord:
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise rs.RecordError("not JSON") from exc
    return rs.RecipientRecord.from_dict(raw)


def _key(record: rs.RecipientRecord) -> tuple[str, str, str]:
    return (record.message_id, record.recipient, record.event)


@dataclass(frozen=True)
class PendingReceipts:
    """`<state_dir>/receipts-pending.jsonl`: receipts built but not yet on the remote."""

    path: Path
    lock_timeout_s: float | None = None
    holder: str = DEFAULT_HOLDER

    @property
    def spool(self) -> Spool:
        return Spool(self.path, self.lock_timeout_s, self.holder, PENDING_BUSY)

    def locked(
        self, wait_s: float | None = None, *, holder: str | None = None
    ) -> contextlib.AbstractContextManager[None]:
        return self.spool.locked(wait_s, holder=holder)

    def load(self) -> list[rs.RecipientRecord]:
        """Every well-formed pending receipt; a torn or malformed line is skipped."""
        records = []
        for raw in self.spool.load():
            with contextlib.suppress(rs.RecordError):
                records.append(rs.RecipientRecord.from_dict(raw))
        return records

    def save(self, records: Iterable[rs.RecipientRecord]) -> None:
        self.spool.save(record.as_dict() for record in records)

    def merge(self, records: Iterable[rs.RecipientRecord]) -> list[rs.RecipientRecord]:
        """Fold `records` in, keeping the first record per receipt path. Hold the lock to call."""
        previous = self.load()
        by_key: dict[tuple[str, str, str], rs.RecipientRecord] = {}
        for record in [*previous, *records]:
            by_key.setdefault(_key(record), record)
        merged = list(by_key.values())
        if merged != previous:
            self.save(merged)
        return merged

    def enqueue(self, records: Iterable[rs.RecipientRecord]) -> None:
        with self.locked():
            self.merge(records)

    @contextlib.contextmanager
    def flushing(self, records: list[rs.RecipientRecord]) -> Iterator[None]:
        """Journal `records` as unconfirmed output, then move them into the pending set.

        Before the body runs they go to `receipts-pending-flush.jsonl`; after it they join the
        pending set and leave the flush journal. Neither step holds the lock across the body.
        """
        staged = PendingReceipts(
            self.path.with_name(RECEIPTS_PENDING_FLUSH),
            lock_timeout_s=self.lock_timeout_s,
            holder=self.holder,
        )
        keys = {_key(record) for record in records}
        with self.locked():
            staged.merge(records)
        yield
        with self.locked():
            self.merge(records)
            unconfirmed = staged.load()
            remaining = [record for record in unconfirmed if _key(record) not in keys]
            if remaining != unconfirmed:
                staged.save(remaining)


@dataclass(frozen=True)
class WriteOutcome:
    """What one write left on the remote. `committed` are the paths new on the tip.

    `durable` is False only when the receipts could not even be journalled (the pending lock
    stayed busy), so nothing of this write survives the process.
    """

    committed: tuple[str, ...] = ()
    pending: int = 0
    reason: str = ""
    commit: str = ""
    durable: bool = True

    @property
    def ok(self) -> bool:
        return not self.reason


@dataclass
class ReceiptWriter:
    """Commit receipts to this machine's inbox ref, carrying the pending set across failures.

    Give it `state_dir` (the pending set is `<state_dir>/receipts-pending.jsonl`) or a
    `PendingReceipts` of your own. `subject_prefix` goes before `receipts: <n>` in the commit
    subject. `layout` places the receipt paths; unset, it is the sender's.
    """

    sender: InboxSender
    state_dir: Path | None = None
    pending: PendingReceipts = None  # type: ignore[assignment]
    subject_prefix: str = ""
    layout: Layout | None = None

    def __post_init__(self) -> None:
        if self.pending is None:
            if self.state_dir is None:
                raise TypeError("ReceiptWriter needs state_dir or pending")
            self.pending = PendingReceipts(self.state_dir / RECEIPTS_PENDING)

    def _path(self, record: rs.RecipientRecord) -> str:
        layout = self.layout or self.sender.layout
        return receipt_path(record.message_id, record.recipient, record.event, layout)

    def _subject(self, count: int) -> str:
        label = f"{self.subject_prefix} receipts" if self.subject_prefix else "receipts"
        return f"{label}: {count}"

    def queue(self, records: Iterable[rs.RecipientRecord], *, wait_s: float | None = None) -> None:
        """Add `records` to the pending set without pushing; the next write sends them.

        `wait_s` bounds the wait for the pending lock; `LockBusy` leaves the set as it was.
        """
        records = list(records)
        if not records:
            return
        with self.pending.locked(wait_s):
            self.pending.merge(records)

    def commit(
        self,
        records: Iterable[rs.RecipientRecord],
        *,
        now: dt.datetime | None = None,
        wait_s: float | None = None,
    ) -> WriteOutcome:
        incoming = list(records)
        try:
            with self.pending.locked(wait_s):
                files = {self._path(r): render(r) for r in self.pending.merge(incoming)}
        except LockBusy as exc:
            return WriteOutcome(pending=len(incoming), reason=str(exc), durable=False)
        if not files:
            return WriteOutcome()
        outcome = self.sender.commit_files(files, subject=self._subject(len(files)), now=now)
        if not outcome.sent:
            return WriteOutcome(pending=len(files), reason=outcome.reason)
        written = tuple(p for p in outcome.path.split(",") if p)
        try:
            with self.pending.locked(wait_s):
                self.pending.save(r for r in self.pending.load() if self._path(r) not in files)
        except LockBusy as exc:
            return WriteOutcome(
                committed=written, pending=len(files), reason=str(exc), commit=outcome.commit
            )
        return WriteOutcome(committed=written, commit=outcome.commit)
