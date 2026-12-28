"""The sender may settle its own message once the subject it concerns is retired."""

from __future__ import annotations

import pytest

from git_inbox import receipts
from git_inbox import state as rs

MESSAGE_ID = "2026-01-02T0304Z-example-alpha-example-host-a-0a1b"
RECIPIENT = "example-beta@example-host-b"
SENDER_MACHINE = "example-host-a"
EVIDENCE = {
    "sender": "example-alpha@example-host-a",
    "subject": "example-subject-1",
    "subject_retired_at": "2026-01-02T03:00:00Z",
}


def _found(evidence, writer: str = SENDER_MACHINE) -> rs.Found:
    record = receipts.build(
        message_id=MESSAGE_ID,
        recipient=RECIPIENT,
        event=rs.EVENT_SENDER_SETTLED,
        at="2026-01-02T03:05:00Z",
        evidence=evidence,
    )
    return rs.Found(writer_machine=writer, record=record)


def _view(folded: rs.Folded) -> rs.RecipientView:
    return folded.views[(rs.RUNG_GIT_INBOX, RECIPIENT)]


def test_given_a_sender_receipt_naming_a_retired_subject_when_folded_then_the_message_is_settled():
    folded = rs.fold([_found(EVIDENCE)], sender_machine=SENDER_MACHINE)
    assert _view(folded).state == rs.SETTLED
    assert not folded.foreign


def test_given_a_receipt_from_another_machine_when_folded_then_it_is_foreign_and_changes_nothing():
    folded = rs.fold([_found(EVIDENCE, writer="example-host-c")], sender_machine=SENDER_MACHINE)
    assert len(folded.foreign) == 1
    assert not folded.views


@pytest.mark.parametrize("missing", ["sender", "subject", "subject_retired_at"])
def test_given_a_receipt_missing_a_named_fact_when_folded_then_it_is_foreign(missing):
    evidence = {k: v for k, v in EVIDENCE.items() if k != missing}
    folded = rs.fold([_found(evidence)], sender_machine=SENDER_MACHINE)
    assert len(folded.foreign) == 1


def test_given_a_receipt_with_a_malformed_retired_time_when_folded_then_it_is_foreign():
    evidence = {**EVIDENCE, "subject_retired_at": "yesterday"}
    folded = rs.fold([_found(evidence)], sender_machine=SENDER_MACHINE)
    assert len(folded.foreign) == 1


def test_given_a_receipt_with_no_evidence_when_folded_then_it_is_foreign():
    folded = rs.fold([_found(None)], sender_machine=SENDER_MACHINE)
    assert len(folded.foreign) == 1
