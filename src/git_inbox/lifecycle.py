"""The read, take, settle and confirm flow, and the status and inbox views, over any
`MessageStore`.

Each verb checks every step before it writes: a refusal raises :class:`StepRefused` naming the
step, and no receipt is written for it, except `confirm`, which records `confirm-refused` when
the task store disagrees with the taker.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from git_inbox import state as rs
from git_inbox.address import WILDCARD, Address
from git_inbox.envelope import Action, Envelope, EnvelopeError, parse_action
from git_inbox.ports import MessageStore, NotFound, PortMissing, Ports, StoredMessage
from git_inbox.store import addressed_to

STEP_TIP = "tip"
STEP_RECIPIENT = "recipient"
STEP_READ = "read"
STEP_SENDER = "sender"
STEP_RECEIPT = "receipt"
STEP_ACTION_PROVIDER = "action-provider"
STEP_ACTIONS = "actions"
STEP_ARGS = "args"


class StepRefused(Exception):
    def __init__(self, step: str, detail: str = "") -> None:
        self.step = step
        self.detail = detail
        super().__init__(f"{step}: {detail}" if detail else step)


@dataclass(frozen=True)
class Row:
    recipient: str
    state: str
    events: dict[str, str] = field(default_factory=dict)
    locations: dict[str, str] = field(default_factory=dict)

    def as_record(self) -> dict[str, Any]:
        return {"recipient": self.recipient, "state": self.state, "events": self.events}


@dataclass(frozen=True)
class StatusView:
    """One message's recipients, folded from its receipts; `stored` is None when no fetched
    ref carries the message, and its receipts are still folded."""

    message_id: str
    stored: StoredMessage | None
    rows: list[Row]
    foreign: list[rs.Found]


def _locate(store: MessageStore, message_id: str) -> StoredMessage:
    try:
        return store.get(message_id)
    except NotFound as exc:
        raise StepRefused(STEP_TIP, f"{message_id} is on no fetched inbox ref") from exc


def _sender_machine(stored: StoredMessage) -> str | None:
    sender = stored.envelope.from_
    return sender.machine if sender is not None else None


def folded_view(store: MessageStore, stored: StoredMessage, recipient: str) -> rs.RecipientView:
    folded = rs.fold(
        store.receipts(stored.envelope.id),
        addressed=[recipient],
        sender_machine=_sender_machine(stored),
    )
    return folded.views[(rs.RUNG_GIT_INBOX, recipient)]


def _write(store: MessageStore, message_id: str, recipient: str, event: str, evidence: dict) -> str:
    if not store.capabilities().receipts:
        raise StepRefused(STEP_RECEIPT, f"store {store.name!r} keeps no receipts")
    outcome = store.put_receipt(message_id, recipient, event, {"evidence": evidence})
    if not outcome.written:
        raise StepRefused(STEP_RECEIPT, outcome.reason or "the store did not confirm the receipt")
    return outcome.location


def mark_read(store: MessageStore, message_id: str, me: Address) -> tuple[StoredMessage, str]:
    """The message, and the receipt it wrote ("" when it was already read or later)."""
    stored = _locate(store, message_id)
    if not addressed_to(stored.envelope.to, me):
        raise StepRefused(STEP_RECIPIENT, f"{message_id} is not addressed to {me}")
    view = folded_view(store, stored, str(me))
    if view.state not in (rs.NONE, rs.DELIVERED_PENDING):
        return stored, ""
    return stored, _write(store, message_id, str(me), rs.EVENT_READ, {"via": "read"})


def select_actions(envelope: Envelope, requested: tuple[str, ...]) -> tuple[Action, ...]:
    """The message's actions named by `requested` (`ID@REPO` each), or all of them."""
    if not requested:
        return envelope.actions
    chosen = []
    for entry in requested:
        try:
            action = parse_action(entry)
        except EnvelopeError as exc:
            raise StepRefused(STEP_ACTIONS, str(exc)) from exc
        if action not in envelope.actions:
            raise StepRefused(STEP_ACTIONS, f"{action} is not one of this message's actions")
        chosen.append(action)
    return tuple(chosen)


def _read_target(
    store: MessageStore, message_id: str, me: Address, event: str
) -> tuple[StoredMessage, rs.RecipientView]:
    """The message and `me`'s view of it, once `me` may `event` (take or settle) it."""
    stored = _locate(store, message_id)
    envelope = stored.envelope
    if not addressed_to(envelope.to, me):
        raise StepRefused(STEP_RECIPIENT, f"{message_id} is not addressed to {me}")
    view = folded_view(store, stored, str(me))
    if view.state in (rs.NONE, rs.DELIVERED_PENDING):
        raise StepRefused(STEP_READ, f"{me} has no read receipt for {message_id}")
    if not envelope.actions:
        raise StepRefused(rs.REFUSED_NO_ACTIONS, f"{message_id} carries no ACTIONS")
    step = rs.step(view.state, event, has_actions=True, checks_pass=True)
    if not step.ok:
        raise StepRefused(step.refused)
    return stored, view


def _provider(ports: Ports) -> Any:
    try:
        return ports.need("actions")
    except PortMissing as exc:
        raise StepRefused(STEP_ACTION_PROVIDER, str(exc)) from exc


def take(
    store: MessageStore,
    message_id: str,
    me: Address,
    ports: Ports,
    *,
    only: tuple[str, ...] = (),
    keep_status: bool = False,
) -> str:
    """Take the message's actions (or the ones `only` names); the taken receipt's location."""
    stored, _view = _read_target(store, message_id, me, rs.TAKE)
    envelope = stored.envelope
    actions = select_actions(envelope, only)
    provider = _provider(ports)
    for action in actions:
        failed = provider.take(action, str(me), keep_status=keep_status)
        if failed:
            raise StepRefused(failed, str(action))
    evidence = ports.evidence
    if evidence is not None and (failed := evidence.prove(envelope, str(me))):
        raise StepRefused(failed)
    record: dict[str, Any] = {"actions": [str(action) for action in actions]}
    if keep_status:
        record["keep_status"] = True
    return _write(store, message_id, str(me), rs.EVENT_TAKEN, record)


def settle(
    store: MessageStore,
    message_id: str,
    me: Address,
    ports: Ports,
    *,
    only: tuple[str, ...] = (),
    left_unassigned: str | None = None,
) -> str:
    """Return a read message whose actions need nothing from `me`; the settled receipt's location.

    The provider reads each action and writes nothing; one it cannot settle refuses the whole
    settle, so no receipt is written.
    """
    reason = left_unassigned.strip() if left_unassigned is not None else None
    if left_unassigned is not None and not reason:
        raise StepRefused(STEP_ARGS, "--left-unassigned requires a non-empty reason")
    stored, _view = _read_target(store, message_id, me, rs.SETTLE)
    actions = select_actions(stored.envelope, only)
    provider = _provider(ports)
    entries = []
    for action in actions:
        found = provider.settle(action, str(me), left_unassigned=reason)
        if found.failure:
            raise StepRefused(found.failure, found.detail or str(action))
        entries.append({**found.facts, "action": str(action), "settled": found.settled})
    return _write(store, message_id, str(me), rs.EVENT_SETTLED, {"actions": entries})


@dataclass(frozen=True)
class ConfirmOutcome:
    recipient: str
    event: str
    field: str = ""
    location: str = ""


def confirm(
    store: MessageStore, message_id: str, me: Address, ports: Ports
) -> list[ConfirmOutcome]:
    stored = _locate(store, message_id)
    envelope = stored.envelope
    if envelope.from_ != me:
        raise StepRefused(STEP_SENDER, f"{message_id} was sent by {envelope.from_}, not {me}")
    folded = rs.fold(store.receipts(message_id), sender_machine=_sender_machine(stored))
    takers = [v.recipient for v in folded.rung(rs.RUNG_GIT_INBOX).values() if v.state == rs.TAKEN]
    if not takers:
        raise StepRefused(rs.REFUSED_NOT_TAKEN, f"no recipient has taken {message_id}")
    provider = _provider(ports)
    outcomes = []
    for taker in takers:
        disagreement = ""
        for action in envelope.actions:
            if disagreed := provider.verify(action, taker):
                disagreement = f"{action}:{disagreed}"
                break
        event = rs.EVENT_CONFIRM_REFUSED if disagreement else rs.EVENT_CONFIRMED
        evidence = {"field": disagreement} if disagreement else {}
        location = _write(store, message_id, taker, event, evidence)
        outcomes.append(ConfirmOutcome(taker, event, disagreement, location))
    return outcomes


def status_view(store: MessageStore, message_id: str) -> StatusView:
    """Every recipient's row: the named addressees in `TO:` order, then the others by name."""
    return status_views(store, [message_id])[message_id]


def status_views(store: MessageStore, message_ids: Iterable[str]) -> dict[str, StatusView]:
    """:func:`status_view` for each of `message_ids`. A store with `messages` and
    `receipts_of` (the git store) reads every id in one pass over its refs."""
    ids = list(dict.fromkeys(message_ids))
    batched = hasattr(store, "messages") and hasattr(store, "receipts_of")
    if batched:
        messages = store.messages(ids)
        receipts = store.receipts_of(ids)
    else:
        messages = {}
        for message_id in ids:
            try:
                messages[message_id] = store.get(message_id)
            except NotFound:
                continue
        receipts = {message_id: store.receipts(message_id) for message_id in ids}
    return {
        message_id: _status_view(message_id, messages.get(message_id), receipts[message_id])
        for message_id in ids
    }


def _status_view(
    message_id: str, stored: StoredMessage | None, found: list[rs.Found]
) -> StatusView:
    to = stored.envelope.to if stored is not None else ()
    named = [str(a) for a in to if WILDCARD not in (a.slug, a.machine)]
    folded = rs.fold(
        found,
        addressed=named,
        sender_machine=_sender_machine(stored) if stored is not None else None,
    )
    views = folded.rung(rs.RUNG_GIT_INBOX)
    rows = [
        Row(
            recipient=recipient,
            state=views[recipient].label,
            events=dict(views[recipient].events),
            locations=dict(views[recipient].locations),
        )
        for recipient in named + sorted(set(views) - set(named))
    ]
    return StatusView(message_id=message_id, stored=stored, rows=rows, foreign=folded.foreign)


def status(store: MessageStore, message_id: str) -> tuple[StoredMessage, list[Row]]:
    view = status_view(store, message_id)
    if view.stored is None:
        raise StepRefused(STEP_TIP, f"{message_id} is on no fetched inbox ref")
    return view.stored, sorted(view.rows, key=lambda r: r.recipient)


def inbox(store: MessageStore, me: Address) -> list[tuple[StoredMessage, str]]:
    messages, _cursor = store.list(me)
    rows = []
    for stored in messages:
        rows.append((stored, folded_view(store, stored, str(me)).label))
    return rows
