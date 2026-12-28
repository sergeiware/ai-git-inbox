"""The `hosted` dialect's read and inbox through a host's `Reads` and `InboxListing` ports,
driven as a host embeds them."""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass

import pytest
from test_cli import HOST_A, _env
from test_hosted_lifecycle import _app, _run

from ai_git_inbox.envelope import SendRefused
from ai_git_inbox.lifecycle import StepRefused
from ai_git_inbox.ports import ListingUnreadable


@dataclass(frozen=True)
class Outcome:
    requested: str
    message_id: str = ""
    text: str = ""
    refused: str = ""
    detail: str = ""
    already_marked: bool = False
    has_actions: bool = False

    @property
    def ok(self) -> bool:
        return not self.refused


class HostReads:
    """`x1` reads, any other id is on no tip; each step is logged in the order it ran."""

    def __init__(self, *, me_refused=False, restricted=None, printing_refused=False) -> None:
        self.me_refused, self.restrict, self.printing_refused = (
            me_refused,
            restricted,
            printing_refused,
        )
        self.steps: list[str] = []

    def me(self):
        self.steps.append("me")
        if self.me_refused:
            raise StepRefused("recipient", "session slug unresolved (None)")
        return "example-alpha"

    def read(self, ids):
        self.steps.append("read")
        return [
            Outcome(i, message_id=i, text="hello")
            if i == "x1"
            else Outcome(i, refused="message", detail=f"{i} was never delivered")
            for i in ids
        ]

    def restricted(self, outcomes):
        self.steps.append("restricted")
        return self.restrict

    @contextlib.contextmanager
    def printing(self, outcomes):
        self.steps.append("journal")
        if self.printing_refused:
            raise StepRefused("state-dir", "state dir is read-only")
        yield
        self.steps.append("printed")

    def render(self, outcome):
        return f"=== {outcome.message_id}\n{outcome.text}"

    def after(self, outcomes):
        self.steps.append("after")
        return 0 if all(o.ok for o in outcomes) else 7


def test_given_reads_when_one_id_reads_and_one_is_missing_then_both_print_and_after_decides(
    capsys, clone_a, tmp_path
):
    reads = HostReads()
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), reads=reads)

    code, out, err = _run(capsys, app, "read", "x1", "nope")

    assert code == 7
    assert reads.steps == ["me", "read", "restricted", "journal", "printed", "after"]
    assert out == "=== x1\nhello\n"
    assert err == "git-inbox: read refused at message: nope was never delivered\n"


def test_given_reads_when_read_as_json_then_one_indented_list_of_todays_records(
    capsys, clone_a, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), reads=HostReads())

    code, out, _ = _run(capsys, app, "mark-read", "x1", "nope", "--json")

    assert code == 7 and out.startswith("[\n  {")
    assert json.loads(out) == [
        {
            "id": "x1",
            "ok": True,
            "refused": None,
            "detail": None,
            "already_marked": False,
            "has_actions": False,
            "text": "hello",
        },
        {
            "id": "nope",
            "ok": False,
            "refused": "message",
            "detail": "nope was never delivered",
            "already_marked": False,
            "has_actions": False,
            "text": None,
        },
    ]


@pytest.mark.parametrize(("restricted", "code"), [(True, 0), (False, 7)])
def test_given_a_restricted_read_when_read_then_nothing_prints_and_its_verdict_is_the_exit(
    capsys, clone_a, tmp_path, restricted, code
):
    reads = HostReads(restricted=restricted)
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), reads=reads)

    ran, out, err = _run(capsys, app, "read", "x1")

    assert (ran, out, err) == (code, "", "")
    assert "after" not in reads.steps


def test_given_an_unknown_reader_when_read_then_exit_7_at_recipient_before_any_read(
    capsys, clone_a, tmp_path
):
    reads = HostReads(me_refused=True)
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), reads=reads)

    code, out, _ = _run(capsys, app, "read", "x1", "--json")

    assert code == 7
    assert json.loads(out) == {
        "ok": False,
        "refused": "recipient",
        "detail": "session slug unresolved (None)",
    }
    assert reads.steps == ["me"]


def test_given_reads_that_cannot_be_recorded_when_read_then_no_text_prints_and_exit_7(
    capsys, clone_a, tmp_path
):
    reads = HostReads(printing_refused=True)
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), reads=reads)

    code, out, err = _run(capsys, app, "read", "x1", "--json")

    assert (code, out) == (7, "")
    assert err == "git-inbox: read refused at state-dir: state dir is read-only\n"
    assert "after" not in reads.steps


class Listing:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure

    def rows(self):
        if self.failure is not None:
            raise self.failure
        return [
            {"id": "x1", "state": "unread", "location": "refs/ai-git-inbox/h:a.md"},
            {"id": "x2", "state": "taken", "location": "refs/ai-git-inbox/h:b.md"},
        ]


def test_given_an_inbox_listing_when_inbox_runs_then_its_rows_print_as_a_list_or_one_line_each(
    capsys, clone_a, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), listing=Listing())

    code, out, _ = _run(capsys, app, "inbox", "--json")
    text = _run(capsys, app, "inbox")

    assert code == 0 and out.startswith("[\n  {")
    assert [row["id"] for row in json.loads(out)] == ["x1", "x2"]
    assert text[1] == (
        "unread     x1  refs/ai-git-inbox/h:a.md\ntaken      x2  refs/ai-git-inbox/h:b.md\n"
    )


@pytest.mark.parametrize(
    ("failure", "code", "record"),
    [
        (
            ListingUnreadable("ledger-unreadable (line 3)"),
            1,
            {"ok": False, "error": "ledger-unreadable (line 3)"},
        ),
        (
            SendRefused("sender-unresolved", "session slug unresolved (None)"),
            5,
            {
                "sent": False,
                "refused": "sender-unresolved",
                "detail": "session slug unresolved (None)",
            },
        ),
    ],
)
def test_given_a_listing_that_cannot_list_when_inbox_runs_then_it_lists_nothing_and_says_why(
    capsys, clone_a, tmp_path, failure, code, record
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), listing=Listing(failure))

    ran, out, _ = _run(capsys, app, "inbox", "--json")

    assert (ran, json.loads(out)) == (code, record)
