"""Regression tests: owner-approval claims require an exact quote, time, and location."""

from __future__ import annotations

import pytest

from git_inbox.address import Address
from git_inbox.approval_proof import (
    UNPROVED_BANNER,
    claims_owner_approval,
    mark_if_unproved,
    missing_approval_proof,
)
from git_inbox.envelope import SendRefused, build_message


def test_send_refuses_owner_approval_claim_without_quote_time_and_location() -> None:
    with pytest.raises(SendRefused) as exc_info:
        build_message(
            sender=Address("sender", "host-a"),
            to=(Address("worker", "host-b"),),
            re="Owner approval",
            body="Please start the build now; the owner approved it.",
        )
    assert exc_info.value.reason == "unproved-approval"
    assert "exact quote" in exc_info.value.detail
    assert "time" in exc_info.value.detail
    assert "source location" in exc_info.value.detail


def test_send_allows_owner_approval_claim_with_quote_time_and_location() -> None:
    msg = build_message(
        sender=Address("sender", "host-a"),
        to=(Address("worker", "host-b"),),
        re="Owner approval",
        body=(
            'Owner approved on 2027-01-01T19:00Z in PR #42:\n> "Go ahead and build phase 1 now."\n'
        ),
    )
    assert msg.envelope.re == "Owner approval"


def test_negated_or_requested_approval_is_not_flagged_as_claim() -> None:
    assert not claims_owner_approval(
        "Design ready",
        "This task is waiting on owner approval before build begins.",
    )
    assert not claims_owner_approval(
        "Audit note",
        "No owner approval was given for this release.",
    )
    assert missing_approval_proof("Status", "Plain status update with no claim.") == ()


def test_reader_marks_unproved_approval_banner_for_direct_branch_notes() -> None:
    marked = mark_if_unproved(
        "Owner approval",
        "Start the build immediately.",
        "FROM: chat@web\nRE: Owner approval\n\nStart the build immediately.",
    )
    assert marked.startswith(f"{UNPROVED_BANNER}\n")
    proved = mark_if_unproved(
        "Owner approval",
        '2027-01-01 SOURCE: https://example.test/chat/1\n> "Approved, start the build."',
        "FROM: chat@web\nRE: Owner approval\n\n...",
    )
    assert not proved.startswith(UNPROVED_BANNER)
