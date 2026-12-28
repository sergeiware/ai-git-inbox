"""The watcher loop: fetch, enumerate, dedupe against the ledger, match, hold, deliver.

One poll fetches every inbox ref into the read namespace, then reads the tips it has; a fetch
failure is recorded in `status.json` as `remote: unreachable (<reason>)`, never as "no
messages". Each message id is settled at most once in `delivered.jsonl`.

A machine command (`RE: session: ...` addressed to `*@<this host>`) is applied after the hold
check, under the ledger lock: a poll that finds the id already settled returns, otherwise it
appends `session-attempted` before it calls the `MachineCommandHandler`. A crash after that
reservation leaves the id settled, so no restart runs the command again. With no handler the id
is settled once as `session-unsupported-machine-command`, with no other side effect. A machine
command with no `FROM:` is settled as `session-refused` and runs nothing, whatever the hold policy
admits: a host-wide command needs a sender to answer for it.

The ledger is read strictly: only a torn last line is skipped, and any other unreadable line
raises :class:`LedgerUnreadable`, because a partial fold would deliver everything again. Past
`ledger_compact_above` lines it is compacted without changing its fold.

A host that runs its own loop over the same ledger configures :class:`Ledger` rather than
rewriting it: how long a lock wait may last (`lock_wait_s`, `deadline`, `blocking=False`), a
`lock_order` hook that refuses to wait while the host holds a lock that must come after this
one, the error a refused wait raises (`busy_error`), the unreadable error and its words, whether
reads take the lock (`lock_reads`), and the holder line, fsync and file mode of its spool.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from git_inbox.address import WILDCARD
from git_inbox.config import Config
from git_inbox.envelope import (
    SENT_FORMAT,
    Envelope,
    EnvelopeError,
    file_stamp,
    match_recipients,
    parse_envelope,
)
from git_inbox.journal import DELIVERED, Spool, SpoolUnreadable
from git_inbox.ports import MACHINE_TARGET, DeliveryLayer, Notice, Ports
from git_inbox.receipts import iso
from git_inbox.store import GitStore, InboxFile

OUTCOME_WRITTEN = "written"
OUTCOME_HELD = "held"
OUTCOME_PENDING = "pending"
OUTCOME_EXPIRED = "expired"
OUTCOME_NOT_FOR_MACHINE = "not-for-this-machine"
OUTCOME_REFUSED_OVERSIZE = "refused(oversize)"
OUTCOME_SESSION_ATTEMPTED = "session-attempted"
OUTCOME_UNSUPPORTED_COMMAND = "session-unsupported-machine-command"
OUTCOME_SESSION_REFUSED = "session-refused"
#: Per-target records a consumer appends after a line is written: a claim settles it as
#: `delivered`, the pending TTL as `expired-unclaimed`. Each names one `slug`.
OUTCOME_DELIVERED = "delivered"
OUTCOME_EXPIRED_UNCLAIMED = "expired-unclaimed"
SETTLED_OUTCOMES = frozenset({OUTCOME_DELIVERED, OUTCOME_EXPIRED_UNCLAIMED})
OUTCOME_LAUNCH_ATTEMPTED = "launch-attempted"
HOOK_FLOOR = "hook"
REASON_NO_HOOK_FLOOR = "delivery omits the hook floor"
REASON_REPEATED_LAYER = "delivery lists a layer twice"
REASON_HELD = "sender not admitted by the hold policy"
DEFAULT_DELIVERY = ("hook",)
STATUS_NAME = "status.json"
PENDING_CLOCK_SENT = "sent"
OVERSIZE_DELIVER = "deliver"
LedgerUnreadable = SpoolUnreadable
#: The reason a refused ledger wait passes to `busy_error`: `blocking=False` met a held lock, a
#: `wait_s` or `lock_wait_s` bound ran out, or the ledger's `deadline` passed.
LEDGER_BUSY = "ledger-busy"
LEDGER_LOCK_TIMEOUT = "ledger-lock-timeout"
LEDGER_DEADLINE = "ledger-deadline"
DEFAULT_COMPACT_ABOVE = 10_000
DEFAULT_COMPACT_KEEP = 5_000
_SENT_FORMATS = (SENT_FORMAT, "%Y-%m-%dT%H:%MZ", "%Y-%m-%dT%H:%M:%SZ")
_ledger_holds = threading.local()


@dataclass
class LedgerView:
    """The ledger folded per id, and per `(id, slug)` pair."""

    done_ids: set[str] = field(default_factory=set)
    #: Blobs of files whose id is done.
    done_blobs: set[str] = field(default_factory=set)
    first_at: dict[str, str] = field(default_factory=dict)
    outcomes: dict[str, str] = field(default_factory=dict)
    #: id -> every slug delivered to or held for, so a re-evaluation only adds.
    reached: dict[str, set[str]] = field(default_factory=dict)
    written_ids: set[str] = field(default_factory=set)
    written_pairs: set[tuple[str, str]] = field(default_factory=set)
    #: Pairs written more than once.
    rewritten: set[tuple[str, str]] = field(default_factory=set)
    claimed: set[tuple[str, str]] = field(default_factory=set)
    #: Claimed pairs whose claim came through the ledger's `read_via`.
    read_claims: set[tuple[str, str]] = field(default_factory=set)
    expired_unclaimed: set[tuple[str, str]] = field(default_factory=set)
    #: Pending targets that expired before any line was written.
    expired_targets: set[tuple[str, str]] = field(default_factory=set)
    #: Pairs held now: a later write of the pair releases it.
    held: set[tuple[str, str]] = field(default_factory=set)
    launch_attempted: set[str] = field(default_factory=set)
    #: id -> (source, path, blob) of the file its first record names.
    files: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    lines: int = 0


@dataclass
class Ledger:
    path: Path
    #: The `via` a `delivered` record carries when a read, not a take, claimed it.
    read_via: str = ""
    #: The wait for a held lock when `locked` names none: None is the spool's 10 s, `math.inf`
    #: waits until it is free.
    lock_wait_s: float | None = None
    #: A `time.monotonic()` moment past which a held lock is given up (`LEDGER_DEADLINE`).
    deadline: float | None = None
    #: Asked before a wait for a lock this thread does not hold: a non-empty reason means the
    #: caller holds a lock that comes after this one, so the lock is tried once, never waited
    #: for, and a refusal carries that reason.
    lock_order: Callable[[], str] | None = None
    #: Builds the error a refused wait raises from `(lock file, reason)`; None raises the
    #: spool's `LockBusy`.
    busy_error: Callable[[Path, str], BaseException] | None = None
    unreadable: type[SpoolUnreadable] = LedgerUnreadable
    #: The words before `(<detail>)` in an unreadable error; empty reads `<path> unreadable`.
    unreadable_label: str = ""
    #: Take the lock for `read`, `records` and `sliced`; `read_snapshot` never takes it.
    lock_reads: bool = False
    note_holder: Callable[[int], None] | None = None
    fsync: Callable[[int], None] | None = None
    mode: int | None = None
    compact_above: int = DEFAULT_COMPACT_ABOVE
    compact_keep: int = DEFAULT_COMPACT_KEEP

    @property
    def spool(self) -> Spool:
        return Spool(
            self.path,
            note_holder=self.note_holder,
            fsync=self.fsync,
            unreadable=self.unreadable,
            unreadable_label=self.unreadable_label,
            mode=self.mode,
        )

    @contextlib.contextmanager
    def locked(self, wait_s: float | None = None, *, blocking: bool = True) -> Iterator[None]:
        """The ledger's flock; re-entrant on this thread, so an append inside a hold reuses it.

        A `lock_order` reason or `blocking=False` tries the lock once; else it waits `wait_s`,
        else until `deadline`, else `lock_wait_s`. A refusal raises `busy_error(lock, reason)`.
        """
        key = str(self.path.resolve())
        held = getattr(_ledger_holds, "paths", frozenset())
        if key in held:
            yield
            return
        wait, reason = self._wait(wait_s, blocking)
        make = self.busy_error

        def busy(lock: Path) -> BaseException:
            assert make is not None
            return make(lock, reason)

        with self.spool.locked(wait, busy=busy if make is not None else None):
            _ledger_holds.paths = held | {key}
            try:
                yield
            finally:
                _ledger_holds.paths = held

    def _wait(self, wait_s: float | None, blocking: bool) -> tuple[float | None, str]:
        order = self.lock_order() if self.lock_order is not None else ""
        if order:
            return 0.0, order
        if not blocking:
            return 0.0, LEDGER_BUSY
        if wait_s is not None:
            return wait_s, LEDGER_LOCK_TIMEOUT
        if self.deadline is not None:
            return max(0.0, self.deadline - time.monotonic()), LEDGER_DEADLINE
        return self.lock_wait_s, LEDGER_LOCK_TIMEOUT

    def _maybe_locked(self) -> contextlib.AbstractContextManager[None]:
        return self.locked() if self.lock_reads else contextlib.nullcontext()

    def _records(self, lines: list[bytes]) -> Iterator[dict[str, Any]]:
        spool = self.spool
        for number, record in enumerate(spool.iter_records(lines, strict=True), start=1):
            if not isinstance(record.get("id"), str) or not record["id"]:
                raise spool._unreadable(f"line {number} has no id")
            yield record

    def _lines(self) -> list[bytes]:
        return self.spool.read_lines(strict=True)

    def records(self) -> list[dict[str, Any]]:
        """Every record; raises :class:`LedgerUnreadable` for any bad line but a torn tail."""
        with self._maybe_locked():
            return list(self._records(self._lines()))

    def read(self) -> LedgerView:
        with self._maybe_locked():
            return self.read_snapshot()

    def read_snapshot(self) -> LedgerView:
        """The fold without the lock: appends write whole lines and a compaction swaps the
        file, so a reader sees a fold it could have seen under the lock, a moment earlier."""
        lines = self._lines()
        view = LedgerView(lines=len(lines))
        for record in self._records(lines):
            fold(view, record, self.read_via)
        return view

    def sliced(self, names: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
        """Every record of an id some record `names`, in order. Two streamed passes over one read
        of the lines, so the whole parsed ledger is never held at once."""
        with self._maybe_locked():
            lines = self._lines()
            ids = {record["id"] for record in self._records(lines) if names(record)}
            return [record for record in self._records(lines) if record["id"] in ids]

    def append(self, records: list[dict[str, Any]]) -> None:
        """Under the lock, so a compaction's rewrite never drops a record appended meanwhile."""
        if not records:
            return
        with self.locked():
            self.spool.append(records)

    def compact(
        self,
        *,
        retention_days: int,
        now: dt.datetime,
        above: int | None = None,
        keep: int | None = None,
    ) -> bool:
        """Past `above` (else `compact_above`) records keep the newest `keep` (else
        `compact_keep`), every record newer than `retention_days` and every record of an id
        with no sender stamp (the sender never ages such a message out), then drop each repeat
        that is neither the first nor the last copy. The fold is unchanged. True when it
        rewrote the file."""
        above = self.compact_above if above is None else above
        keep = self.compact_keep if keep is None else keep
        with self.locked():
            records = list(self._records(self._lines()))
            if len(records) <= above:
                return False
            horizon = now - dt.timedelta(days=retention_days)
            cut = max(len(records) - keep, 0)
            kept = [r for r in records[:cut] if file_stamp(r["id"]) is None or _newer(r, horizon)]
            kept = _without_middle_repeats([*kept, *records[cut:]])
            if len(kept) == len(records):
                return False
            self.spool.save(kept)
            return True


def fold(view: LedgerView, record: dict[str, Any], read_via: str = "") -> None:
    """Fold one ledger record into `view`, as `Ledger.read` folds each; for a caller that keeps
    a view current across its own appends."""
    message_id = record["id"]
    outcome = str(record.get("outcome", ""))
    at = str(record.get("at", ""))
    if outcome == OUTCOME_LAUNCH_ATTEMPTED:
        view.launch_attempted.add(message_id)
        view.first_at.setdefault(message_id, at)
        return
    slug = record.get("slug")
    if isinstance(slug, str) and outcome in SETTLED_OUTCOMES:
        if outcome == OUTCOME_DELIVERED:
            view.claimed.add((message_id, slug))
            if read_via and record.get("via") == read_via:
                view.read_claims.add((message_id, slug))
        else:
            view.expired_unclaimed.add((message_id, slug))
        return
    view.first_at.setdefault(message_id, at)
    view.outcomes[message_id] = outcome
    targets = [str(s) for s in record.get("targets") or []]
    held = [str(s) for s in record.get("held") or []]
    view.reached.setdefault(message_id, set()).update(targets, held)
    if targets:
        view.written_ids.add(message_id)
    for target in targets:
        pair = (message_id, target)
        if pair in view.written_pairs:
            view.rewritten.add(pair)
        view.written_pairs.add(pair)
    view.held.difference_update((message_id, t) for t in targets)
    view.held.update((message_id, h) for h in held)
    view.expired_targets.update((message_id, str(s)) for s in record.get("expired") or [])
    blob = record.get("blob")
    if isinstance(blob, str) and blob:
        view.files.setdefault(
            message_id, (str(record.get("source", "")), str(record.get("path", "")), blob)
        )
    if record.get("pending") or record.get("partial"):
        view.done_ids.discard(message_id)
        return
    view.done_ids.add(message_id)
    if isinstance(blob, str) and blob:
        view.done_blobs.add(blob)


def _newer(record: dict[str, Any], horizon: dt.datetime) -> bool:
    at = record.get("at")
    moment = _parse_at(at) if isinstance(at, str) else None
    return moment is not None and moment >= horizon


def _without_middle_repeats(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A repeat differs only in `at`: its first copy keeps `first_at`, its last the last write."""
    spans: dict[bytes, list[int]] = {}
    keys = []
    for index, record in enumerate(records):
        body = {k: v for k, v in record.items() if k != "at"}
        key = hashlib.blake2b(json.dumps(body, sort_keys=True).encode(), digest_size=16).digest()
        keys.append(key)
        spans.setdefault(key, [index, index])[1] = index
    return [r for i, (r, key) in enumerate(zip(records, keys, strict=True)) if i in spans[key]]


@dataclass
class PollReport:
    remote: str
    delivered: list[tuple[str, str]] = field(default_factory=list)
    outcomes: dict[str, str] = field(default_factory=dict)
    delivery_reason: str = ""
    resent: list[str] = field(default_factory=list)
    #: One record per held `(id, target)`, whether or not `write_held` wrote its file.
    held: list[dict[str, Any]] = field(default_factory=list)


def delivery_layers(
    configured: tuple[str, ...],
    available: dict[str, DeliveryLayer],
    *,
    default: tuple[str, ...] = DEFAULT_DELIVERY,
    strict: bool = False,
) -> tuple[list[DeliveryLayer], str]:
    """The ordered layers, with the hook floor: a list without it falls back to `default`.

    `strict` also refuses, to `default` with the reason, a list naming a layer not in
    `available` or naming one twice.
    """
    names, reason = configured, ""
    unknown = sorted(set(configured) - set(available))
    if strict and unknown:
        names, reason = default, f"delivery names unknown layer(s) {unknown}"
    elif strict and len(set(configured)) != len(configured):
        names, reason = default, REASON_REPEATED_LAYER
    elif HOOK_FLOOR not in configured:
        names, reason = default, REASON_NO_HOOK_FLOOR
    return [available[name] for name in names if name in available], reason


@dataclass
class Watcher:
    store: GitStore
    config: Config
    ports: Ports
    now: Callable[[], dt.datetime] = field(default=lambda: dt.datetime.now(dt.UTC))
    drain: Callable[[], list] | None = None

    @property
    def state_dir(self) -> Path:
        return self.config.state_path

    @property
    def ledger(self) -> Ledger:
        return Ledger(self.state_dir / DELIVERED)

    @property
    def host(self) -> str:
        return self.config.host

    def poll(self) -> PollReport:
        resent = []
        if self.drain is not None:
            resent = [r.message_id for r in self.drain() if getattr(r, "state", "") == "sent"]
        reason = self.store.fetch()
        report = PollReport(remote="ok" if not reason else f"unreachable ({reason})", resent=resent)
        cfg = self.config
        layers, report.delivery_reason = delivery_layers(
            cfg.delivery,
            {layer.name: layer for layer in self.ports.layers},
            default=cfg.delivery_default,
            strict=cfg.delivery_strict,
        )
        files = self.store.files(self._local()) if cfg.read_local_first else self.store.files()
        for file in files:
            self._one(file, layers, report)
        if cfg.ledger_compact_above:
            self.ledger.compact(
                above=cfg.ledger_compact_above,
                keep=cfg.ledger_compact_keep,
                retention_days=cfg.retention_days,
                now=self.now(),
            )
        if cfg.write_status:
            self._write_status(report)
        return report

    def _local(self) -> set[str]:
        sessions = self.ports.need("sessions")
        return {
            self.config.layout.broadcast_dir,
            *sessions.registered(),
            *(sessions.live() or ()),
        }

    def _aged_out(self, path: str) -> bool:
        """Past retention, compaction may have dropped every record of the file's id."""
        stamp = file_stamp(path)
        horizon = self.now() - dt.timedelta(days=self.config.retention_days)
        return stamp is not None and stamp < horizon

    def _record(self, file: InboxFile, message_id: str, outcome: str, **extra: Any) -> dict:
        return {
            "id": message_id,
            "outcome": outcome,
            "at": iso(self.now()),
            "source": self.store.source_of(file.machine),
            "path": file.path,
            "blob": file.blob,
            **extra,
        }

    def _parse(self, text: str, file: InboxFile, max_bytes: int | None) -> Envelope:
        return parse_envelope(
            text,
            path=file.path,
            source=self.store.source_of(file.machine),
            max_bytes=max_bytes,
            layout=self.config.layout,
        )

    def _one(self, file: InboxFile, layers: list[DeliveryLayer], report: PollReport) -> None:
        if self.config.ledger_compact_above and self._aged_out(file.path):
            return
        text = self.store.blob_text(file.blob)
        if text is None:
            return
        view = self.ledger.read()
        extra: dict[str, Any] = {}
        try:
            envelope = self._parse(text, file, self.config.max_bytes)
        except EnvelopeError as first:
            refusal: EnvelopeError | None = first
            if first.reason == "oversize" and self.config.oversize == OVERSIZE_DELIVER:
                try:
                    envelope = self._parse(text, file, None)
                    extra["oversize_body"] = True
                    refusal = None
                except EnvelopeError as again:
                    refusal = again
            if refusal is not None:
                self._refuse(file, refusal, view, report)
                return
        if envelope.id in view.done_ids:
            return
        if self._is_machine_command(envelope):
            report.outcomes[envelope.id] = self._machine_command(file, envelope, report, extra)
            return
        report.outcomes[envelope.id] = self._deliver(file, envelope, view, layers, report, extra)

    def _refuse(
        self, file: InboxFile, exc: EnvelopeError, view: LedgerView, report: PollReport
    ) -> None:
        message_id = f"{self.store.source_of(file.machine)}:{file.path}"
        if message_id not in view.done_ids:
            outcome = (
                OUTCOME_REFUSED_OVERSIZE if exc.reason == "oversize" else f"refused({exc.reason})"
            )
            self.ledger.append([self._record(file, message_id, outcome)])
            report.outcomes[message_id] = outcome

    def _is_machine_command(self, envelope: Envelope) -> bool:
        return envelope.re.startswith("session:") and any(
            address.slug == WILDCARD and address.machine == self.host for address in envelope.to
        )

    def _sender(self, envelope: Envelope) -> str:
        return str(envelope.from_) if envelope.from_ is not None else "unknown"

    def _hold(self, target: str, sender: str) -> bool:
        return self.ports.need("hold").held(target, sender)

    def _held(self, envelope: Envelope, target: str, file: InboxFile, report: PollReport) -> None:
        record = {
            "id": envelope.id,
            "target": target,
            "from": self._sender(envelope),
            "path": file.path,
            "source": self.store.source_of(file.machine),
        }
        report.held.append(
            {**record, "subject": envelope.re, "reason": REASON_HELD, "at": iso(self.now())}
        )
        if not self.config.write_held:
            return
        held = self.state_dir / "held"
        held.mkdir(parents=True, exist_ok=True)
        name = "".join(c if c.isalnum() or c in "._-" else "_" for c in f"{envelope.id}--{target}")
        (held / f"{name}.json").write_text(
            json.dumps(record, sort_keys=True) + "\n", encoding="utf-8"
        )

    def _machine_command(
        self, file: InboxFile, envelope: Envelope, report: PollReport, extra: dict[str, Any]
    ) -> str:
        sender = self._sender(envelope)
        if self._hold(MACHINE_TARGET, sender):
            self._held(envelope, MACHINE_TARGET, file, report)
            self.ledger.append(
                [self._record(file, envelope.id, OUTCOME_HELD, held=[MACHINE_TARGET], **extra)]
            )
            return OUTCOME_HELD
        handler = self.ports.commands
        with self.ledger.locked():
            if envelope.id in self.ledger.read().done_ids:
                return ""
            if envelope.from_ is None:
                self.ledger.append(
                    [self._record(file, envelope.id, OUTCOME_SESSION_REFUSED, **extra)]
                )
                return OUTCOME_SESSION_REFUSED
            if handler is None:
                self.ledger.append(
                    [self._record(file, envelope.id, OUTCOME_UNSUPPORTED_COMMAND, **extra)]
                )
                return OUTCOME_UNSUPPORTED_COMMAND
            self.ledger.append(
                [self._record(file, envelope.id, OUTCOME_SESSION_ATTEMPTED, **extra)]
            )
            result = handler.apply(envelope)
            outcome = f"session-{result.outcome}"
            self.ledger.append(
                [
                    self._record(
                        file,
                        envelope.id,
                        outcome,
                        exit_status=result.exit_status,
                        output=result.output,
                        **extra,
                    )
                ]
            )
            return outcome

    def _deliver(
        self,
        file: InboxFile,
        envelope: Envelope,
        view: LedgerView,
        layers: list[DeliveryLayer],
        report: PollReport,
        extra: dict[str, Any],
    ) -> str:
        sessions = self.ports.need("sessions")
        result = match_recipients(
            envelope.to,
            machine=self.host,
            live=sessions.live,
            registered=list(sessions.registered()),
        )
        if not result.for_this_machine:
            self.ledger.append([self._record(file, envelope.id, OUTCOME_NOT_FOR_MACHINE, **extra)])
            return OUTCOME_NOT_FOR_MACHINE
        sender = self._sender(envelope)
        already = view.reached.get(envelope.id, set())
        targets, held = {}, []
        for slug, message_class in result.classes().items():
            if slug in already:
                continue
            if self._hold(slug, sender):
                held.append(slug)
                self._held(envelope, slug, file, report)
            else:
                targets[slug] = message_class
        layer_outcomes: dict[str, dict[str, str]] = {}
        for slug, message_class in targets.items():
            notice = Notice(
                message_id=envelope.id,
                slug=slug,
                sender=sender,
                subject=envelope.re,
                message_class=message_class,
                location=f"{self.store.source_of(file.machine)}:{file.path}",
                at=iso(self.now()),
            )
            layer_outcomes[slug] = {layer.name: layer.deliver(notice) for layer in layers}
            report.delivered.append((envelope.id, slug))
        pending = [slug for slug in result.pending if slug not in already]
        if result.broadcast is None and MACHINE_TARGET not in already:
            pending.append(MACHINE_TARGET)
        expired: list[str] = []
        first = self._pending_since(envelope, view)
        if pending and (self.now() - first).total_seconds() > self.config.pending_ttl_s:
            expired, pending = pending, []
        if envelope.id in view.outcomes and not (targets or held or expired):
            return OUTCOME_PENDING
        if targets:
            outcome = OUTCOME_WRITTEN
        elif held:
            outcome = OUTCOME_HELD
        elif expired:
            outcome = OUTCOME_EXPIRED
        else:
            outcome = OUTCOME_PENDING if pending else OUTCOME_WRITTEN
        self.ledger.append(
            [
                self._record(
                    file,
                    envelope.id,
                    outcome,
                    targets=sorted(targets),
                    classes=targets,
                    held=held,
                    expired=expired,
                    pending=bool(pending),
                    pending_targets=pending,
                    layers=layer_outcomes,
                    reason=result.reason or report.delivery_reason,
                    **extra,
                )
            ]
        )
        return outcome

    def _pending_since(self, envelope: Envelope, view: LedgerView) -> dt.datetime:
        if self.config.pending_clock == PENDING_CLOCK_SENT:
            sent = _parse_sent(envelope.sent)
            if sent is not None:
                return sent
        return _parse_at(view.first_at.get(envelope.id)) or self.now()

    def status(self, report: PollReport) -> dict[str, Any]:
        """The `status.json` record of one poll."""
        at = iso(self.now())
        return {
            "remote": report.remote,
            "at": at,
            "last_fetch_at": at if report.remote == "ok" else last_fetch_at(self.state_dir),
            "host": self.host,
            "delivered": len(report.delivered),
            "resent": report.resent,
            "outcomes": report.outcomes,
            "delivery_reason": report.delivery_reason,
        }

    def _write_status(self, report: PollReport) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        path = self.state_dir / STATUS_NAME
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.status(report), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(tmp, path)


def last_fetch_at(state_dir: Path) -> str:
    """When this host's watcher last fetched the remote, from its status file; "" if unknown."""
    try:
        status = json.loads((state_dir / STATUS_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(status.get("last_fetch_at") or "") if isinstance(status, dict) else ""


def _parse_sent(value: str) -> dt.datetime | None:
    """A `SENT:` value as a UTC moment; trailing prose after the stamp is ignored."""
    token = value.split(maxsplit=1)[0] if value.strip() else ""
    for fmt in _SENT_FORMATS:
        try:
            return dt.datetime.strptime(token, fmt).replace(tzinfo=dt.UTC)
        except ValueError:
            continue
    return None


def _parse_at(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    except ValueError:
        return None
