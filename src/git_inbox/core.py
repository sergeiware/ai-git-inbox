"""One send path over any store.

    resolve(message) -> rung -> stores[rung]
    refuse a body the store cannot hold, naming both sizes and the store, before any write
    journal the message, then put it
    sent    only when the store confirmed it
    queued  the store did not confirm it, and the journal holds it for the drain to resend
    unsent  the store did not confirm it, and the journal could not hold it

Every refusal raises :class:`SendRefused` before the journal or the store is touched.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from git_inbox import journal
from git_inbox.envelope import EnvelopeError, Message, SendRefused, parse_envelope, utcnow
from git_inbox.ports import (
    STATE_QUEUED,
    STATE_SENT,
    STATE_UNSENT,
    MessageStore,
    PutOutcome,
)
from git_inbox.receipts import iso

DEFAULT_RUNG = "git"


@dataclass(frozen=True)
class SendResult:
    state: str
    rung: str
    outcome: PutOutcome | None
    reason: str = ""

    @property
    def message_id(self) -> str:
        return self.outcome.id if self.outcome else ""


class PutTimedOut(TimeoutError):
    pass


def _bounded_put(store: MessageStore, message: Message, timeout_s: float | None) -> PutOutcome:
    """`store.put(message)`, raising :class:`PutTimedOut` past `timeout_s`.

    A put still running at the deadline is left to finish on its daemon thread; the message is
    journaled first, so a put that lands late is found on the tip by the drain's resend.
    """
    if timeout_s is None:
        return store.put(message)
    box: dict[str, object] = {}

    def run() -> None:
        try:
            box["outcome"] = store.put(message)
        except BaseException as exc:  # noqa: BLE001 - carried to the caller below
            box["error"] = exc

    worker = threading.Thread(target=run, name="git-inbox-put", daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        raise PutTimedOut(f"put did not return within {timeout_s:g} s")
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    return box["outcome"]  # type: ignore[return-value]


@dataclass
class Core:
    stores: Mapping[str, MessageStore]
    state_dir: Path
    resolve: Callable[[Message], str] = field(default=lambda _message: DEFAULT_RUNG)
    put_timeout_s: float | None = None

    def store_for(self, message: Message) -> tuple[str, MessageStore]:
        rung = self.resolve(message)
        store = self.stores.get(rung)
        if store is None:
            raise SendRefused("no-store-for-rung", f"no store is registered for rung {rung!r}")
        return rung, store

    def check(self, message: Message) -> tuple[str, MessageStore]:
        """Every refusal a send can meet before it writes anything."""
        rung, store = self.store_for(message)
        limit = store.capabilities().max_body_bytes
        size = len(message.envelope.body.encode("utf-8"))
        if size > limit:
            raise SendRefused(
                "oversize-for-store",
                f"body is {size} bytes, store {store.name!r} holds at most {limit}",
            )
        return rung, store

    def send(self, message: Message) -> SendResult:
        rung, store = self.check(message)
        journaled = True
        try:
            journal.queue_send(
                self.state_dir,
                message_id=message.envelope.id,
                path=message.path,
                text=message.text,
                at=iso(utcnow()),
            )
        except OSError:
            journaled = False
        try:
            outcome = _bounded_put(store, message, self.put_timeout_s)
        except Exception as exc:  # noqa: BLE001 - any store failure is "not confirmed"
            outcome = None
            reason = f"{type(exc).__name__}: {exc}"
        else:
            reason = outcome.reason
        if outcome is not None and outcome.state == STATE_SENT:
            if journaled:
                try:
                    journal.unqueue_send(self.state_dir, {message.envelope.id})
                except OSError:
                    pass
            return SendResult(STATE_SENT, rung, outcome)
        state = STATE_QUEUED if journaled else STATE_UNSENT
        return SendResult(state, rung, outcome, reason=reason or "store did not confirm the put")

    def drain(self) -> list[SendResult]:
        """Resend every journaled message; a resend the store confirms leaves the journal."""
        results = []
        for record in journal.send_queue(self.state_dir).load():
            try:
                envelope = parse_envelope(
                    str(record["text"]), path=str(record["path"]), source="send", max_bytes=None
                )
            except (EnvelopeError, KeyError):
                continue
            message = Message(envelope=envelope, path=str(record["path"]), text=str(record["text"]))
            try:
                results.append(self.send(message))
            except SendRefused:
                continue
        return results
