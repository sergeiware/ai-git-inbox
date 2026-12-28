"""Receipts on the acting machine's ref, the pending set, and the recipient-state fold."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import git

from git_inbox import receipts
from git_inbox import state as rs
from git_inbox.gitrun import GitResult, run_git
from git_inbox.sender import InboxSender

MESSAGE_ID = "2026-01-02T0304Z-example-alpha-example-host-a-0a1b"
REF = "refs/heads/git-inbox/example-host-b"


def _record(event: str = rs.EVENT_READ, at: str = "2026-01-02T03:05:00Z") -> rs.RecipientRecord:
    return receipts.build(
        message_id=MESSAGE_ID, recipient="example-beta@example-host-b", event=event, at=at
    )


def _writer(repo: Path, state: Path, runner=run_git) -> receipts.ReceiptWriter:
    sender = InboxSender(
        repo=repo,
        machine="example-host-b",
        runner=runner,
        retention_days=None,
        sleep=lambda _s: None,
    )
    return receipts.ReceiptWriter(sender=sender, state_dir=state)


def test_given_a_receipt_when_committed_then_it_lands_at_the_day_bucket_path(
    clone_b, remote, tmp_path
):
    outcome = _writer(clone_b, tmp_path / "state").commit([_record()])
    path = f".git-inbox/_receipts/2026-01-02/{MESSAGE_ID}/example-beta@example-host-b.read.json"
    assert outcome.ok and outcome.committed == (path,)
    stored = json.loads(git(remote, "show", f"{REF}:{path}"))
    assert stored["schema"] == rs.SCHEMA and stored["event"] == "read"


def test_given_the_same_receipt_twice_when_committed_then_the_second_pushes_nothing(
    clone_b, remote, tmp_path
):
    writer = _writer(clone_b, tmp_path / "state")
    first = writer.commit([_record()])
    second = writer.commit([_record()])
    assert second.ok and second.committed == ()
    assert git(remote, "rev-parse", REF) == first.commit


def test_given_a_failed_push_when_the_next_write_runs_then_the_pending_receipt_lands(
    clone_b, remote, tmp_path
):
    def failing(args, repo, stdin=None, *, timeout_s=None):
        if args[0] == "ls-remote":
            return GitResult(rc=128, err="fatal: unable to access remote\n")
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    state = tmp_path / "state"
    failed = _writer(clone_b, state, failing).commit([_record()])
    assert not failed.ok and failed.pending == 1
    landed = _writer(clone_b, state).commit([_record(rs.EVENT_TAKEN)])
    assert landed.ok and len(landed.committed) == 2
    assert (state / "receipts-pending.jsonl").read_text() == ""


def _found(event: str, at: str, writer: str = "example-host-b") -> rs.Found:
    return rs.Found(writer_machine=writer, record=_record(event, at))


def test_given_receipts_out_of_clock_order_when_folded_then_table_order_wins():
    folded = rs.fold(
        [
            _found(rs.EVENT_TAKEN, "2026-01-02T03:00:00Z"),
            _found(rs.EVENT_READ, "2026-01-02T04:00:00Z"),
        ]
    )
    assert folded.rung(rs.RUNG_GIT_INBOX)["example-beta@example-host-b"].state == rs.TAKEN


def test_given_a_receipt_on_another_machines_ref_when_folded_then_it_is_foreign():
    folded = rs.fold([_found(rs.EVENT_READ, "2026-01-02T03:00:00Z", writer="example-host-z")])
    assert folded.views == {} and len(folded.foreign) == 1


@pytest.mark.parametrize(
    ("state", "event", "refused"),
    [
        (rs.NONE, rs.TAKE, rs.REFUSED_NOT_READ),
        (rs.READ, rs.CONFIRM_OK, rs.REFUSED_NOT_TAKEN),
        (rs.CONFIRMED, rs.TAKE, "terminal:confirmed"),
        (rs.READ, rs.TAKE, rs.REFUSED_NO_ACTIONS),
    ],
)
def test_given_an_invalid_move_when_stepped_then_it_is_refused_and_stays_put(state, event, refused):
    step = rs.step(state, event)
    assert (step.refused, step.target) == (refused, state)


def test_given_a_read_message_with_passing_checks_when_taken_then_it_moves_to_taken():
    step = rs.step(rs.READ, rs.TAKE, has_actions=True, checks_pass=True)
    assert (step.target, step.receipt) == (rs.TAKEN, rs.EVENT_TAKEN)
