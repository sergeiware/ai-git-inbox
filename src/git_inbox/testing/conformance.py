"""The `MessageStore` conformance suite. Any store adapter runs it by subclassing.

    from git_inbox.testing.conformance import StoreConformance, StorePair

    class TestMyStore(StoreConformance):
        def make_pair(self, tmp_path):
            return StorePair(sender_store=..., recipient_store=..., sender=..., recipient=...)

`make_pair` returns two handles on one backend: the store the sender writes through and the
store the recipient reads and writes receipts through. Each test is a plain method that takes
pytest's `tmp_path`, so the suite needs nothing beyond pytest to run.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path

from git_inbox import state as rs
from git_inbox.address import Address
from git_inbox.envelope import Action, Message, build_message
from git_inbox.ports import MessageStore, NotFound

LIFECYCLE_EVENTS = (rs.EVENT_READ, rs.EVENT_TAKEN, rs.EVENT_CONFIRMED, rs.EVENT_EXPIRED)


@dataclass
class StorePair:
    sender_store: MessageStore
    recipient_store: MessageStore
    sender: Address
    recipient: Address


def conformance_message(pair: StorePair, *, body: str = "conformance body\n") -> Message:
    return build_message(
        sender=pair.sender,
        to=(pair.recipient,),
        re="conformance",
        body=body,
        now=dt.datetime.now(dt.UTC).replace(microsecond=0),
        actions=(Action("example-task-1", "example-repo"),),
    )


def _fields(envelope) -> tuple:
    return (
        envelope.from_,
        envelope.to,
        envelope.sent,
        envelope.re,
        envelope.id,
        envelope.body,
        envelope.actions,
        envelope.actions_note,
    )


class StoreConformance:
    def make_pair(self, tmp_path: Path) -> StorePair:
        raise NotImplementedError

    def test_given_a_put_message_when_got_by_the_recipient_then_every_field_round_trips(
        self, tmp_path
    ):
        pair = self.make_pair(tmp_path)
        message = conformance_message(pair)
        outcome = pair.sender_store.put(message)
        assert outcome.sent and outcome.id == message.envelope.id
        got = pair.recipient_store.get(message.envelope.id)
        assert _fields(got.envelope) == _fields(message.envelope)

    def test_given_a_put_message_when_listed_then_it_appears_once_and_the_cursor_advances(
        self, tmp_path
    ):
        pair = self.make_pair(tmp_path)
        message = conformance_message(pair)
        assert pair.sender_store.put(message).sent
        listed, cursor = pair.recipient_store.list(pair.recipient)
        assert [m.envelope.id for m in listed] == [message.envelope.id]
        again, _ = pair.recipient_store.list(pair.recipient, cursor)
        assert again == []

    def test_given_another_recipient_when_listed_then_the_message_is_not_theirs(self, tmp_path):
        pair = self.make_pair(tmp_path)
        assert pair.sender_store.put(conformance_message(pair)).sent
        stranger = Address("example-stranger", pair.recipient.machine)
        assert pair.recipient_store.list(stranger)[0] == []

    def test_given_an_unknown_id_when_got_then_it_raises_not_found(self, tmp_path):
        pair = self.make_pair(tmp_path)
        try:
            pair.recipient_store.get("2026-01-01T0000Z-nobody-nowhere-0000")
        except NotFound:
            return
        raise AssertionError("get of an unknown id did not raise NotFound")

    def test_given_each_lifecycle_receipt_when_put_then_receipts_returns_it_unchanged(
        self, tmp_path
    ):
        pair = self.make_pair(tmp_path)
        message = conformance_message(pair)
        assert pair.sender_store.put(message).sent
        message_id, recipient = message.envelope.id, str(pair.recipient)
        writers = {
            rs.EVENT_READ: pair.recipient_store,
            rs.EVENT_TAKEN: pair.recipient_store,
            rs.EVENT_EXPIRED: pair.recipient_store,
            rs.EVENT_CONFIRMED: pair.sender_store,
        }
        for event in LIFECYCLE_EVENTS:
            outcome = writers[event].put_receipt(
                message_id, recipient, event, {"evidence": {"event": event}}
            )
            assert outcome.written, (event, outcome.reason)
        for reader in (pair.sender_store, pair.recipient_store):
            records = {f.record.event: f.record for f in reader.receipts(message_id)}
            assert set(records) == set(LIFECYCLE_EVENTS), (reader.name, sorted(records))
            for event, record in records.items():
                assert (record.message_id, record.recipient, record.event) == (
                    message_id,
                    recipient,
                    event,
                )
                assert record.extra["evidence"] == {"event": event}

    def test_given_read_taken_confirmed_receipts_when_folded_then_the_recipient_is_confirmed(
        self, tmp_path
    ):
        pair = self.make_pair(tmp_path)
        message = conformance_message(pair)
        assert pair.sender_store.put(message).sent
        message_id, recipient = message.envelope.id, str(pair.recipient)
        for store, event in (
            (pair.recipient_store, rs.EVENT_READ),
            (pair.recipient_store, rs.EVENT_TAKEN),
            (pair.sender_store, rs.EVENT_CONFIRMED),
        ):
            assert store.put_receipt(message_id, recipient, event, {}).written
        folded = rs.fold(pair.sender_store.receipts(message_id), sender_machine=pair.sender.machine)
        views = folded.rung(rs.RUNG_GIT_INBOX)
        assert views.get(recipient) is not None, (sorted(views), len(folded.foreign))
        assert views[recipient].state == rs.CONFIRMED

    def test_given_a_store_when_described_then_it_names_a_domain_and_a_body_limit(self, tmp_path):
        pair = self.make_pair(tmp_path)
        capabilities = pair.sender_store.capabilities()
        assert isinstance(capabilities.max_body_bytes, int) and capabilities.max_body_bytes > 0
        assert isinstance(pair.sender_store.domain(), str) and pair.sender_store.domain()
