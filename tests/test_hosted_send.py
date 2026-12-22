"""The `git-inbox` dialect's send, driven as a host embeds it: build the `App`, set the ports it
supplies, and run `send`, against clones of a local bare remote."""

from __future__ import annotations

import dataclasses
import json

import pytest
from conftest import git
from test_cli import BETA, GIT_INBOX, HOST_A, HOST_B, _env, run
from test_hosted_lifecycle import _app, _run

from ai_git_inbox import hosted, journal
from ai_git_inbox.address import parse_address
from ai_git_inbox.envelope import build_message, parse_action
from ai_git_inbox.ports import ActionRefused, AddresseeVerdict, Resolved
from ai_git_inbox.sender import SendOutcome

SEND = ("send", "--to", BETA, "--re", "hi", "--body", "hello")
OUTCOME_KEYS = {
    "sent",
    "id",
    "path",
    "ref",
    "commit",
    "parent",
    "recipients",
    "reason",
    "dropped",
    "verify",
}


def _tip_files(remote, host: str = HOST_A) -> list[str]:
    ref = f"refs/heads/ai-git-inbox/{host}"
    if not git(remote, "for-each-ref", ref):
        return []
    return git(remote, "ls-tree", "-r", "--name-only", ref).splitlines()


def test_given_the_git_inbox_dialect_when_sent_then_the_send_outcome_prints_and_the_journal_empties(
    capsys, clone_a, remote, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)

    code, out, _ = run(capsys, clone_a, env, *SEND, "--json")
    record = json.loads(out)
    text_code, text_out, _ = run(capsys, clone_a, env, *SEND)

    assert code == text_code == 0
    assert set(record) == OUTCOME_KEYS
    assert record["sent"] is True and record["recipients"] == BETA
    assert record["path"] in _tip_files(remote)
    assert record["verify"] == f"git show origin/ai-git-inbox/{HOST_A}:{record['path']}"
    assert text_out.startswith("sent ") and f" -> {BETA}; verify: git show " in text_out
    assert journal.send_queue(tmp_path / f"state-{HOST_A}").load() == []


BROADCAST = {
    "AI_GIT_INBOX_BROADCAST_REASONS": "gate,incident",
    "AI_GIT_INBOX_BROADCAST_MAX_PER_WINDOW": "1",
    "AI_GIT_INBOX_BROADCAST_RULE_DOC": "messaging.md § Wildcards",
    "AI_GIT_INBOX_CONFIG_KEY_PREFIX": "[inbox].",
}


@pytest.mark.parametrize(
    ("extra", "reason", "detail"),
    [
        (
            (),
            "broadcast-needs-reason",
            "address the sessions that must act (slug@machine); a "
            "wildcard send is for a fleet-wide gate or incident only: pass --broadcast-reason "
            "gate|incident (messaging.md § Wildcards)",
        ),
        (
            ("--broadcast-reason", "whim"),
            "broadcast-reason-unknown",
            "'whim' is not one of gate, incident ([inbox].broadcast_reasons)",
        ),
    ],
)
def test_given_a_rule_doc_and_key_prefix_when_a_wildcard_lacks_a_reason_then_the_refusal_names_them(
    capsys, clone_a, remote, tmp_path, extra, reason, detail
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX, **BROADCAST)
    argv = ("send", "--to", f"*@{HOST_B}", "--re", "hi", "--body", "b", "--json", *extra)

    code, out, _ = run(capsys, clone_a, env, *argv)

    assert code == 5
    assert json.loads(out) == {"sent": False, "refused": reason, "detail": detail}
    assert _tip_files(remote) == []


def test_given_retired_budget_env_when_multiple_authorized_wildcards_are_sent_then_each_delivers(
    capsys, clone_a, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX, **BROADCAST)
    argv = ("send", "--to", f"*@{HOST_B}", "--re", "hi", "--body", "b", "--json")
    argv += ("--broadcast-reason", "gate")

    first = run(capsys, clone_a, env, *argv)
    code, out, _ = run(capsys, clone_a, env, *argv)

    assert first[0] == 0
    assert code == 0
    assert json.loads(out)["sent"] is True


HOSTED = "example-hosted"


class Forwarding:
    """`Recipients` that knows one hosted machine and owes a copy to `example-gamma`, and
    `SendMessages` that builds that copy."""

    def __init__(self, app) -> None:
        self.app = app

    def resolve(self, to: str) -> Resolved:
        return Resolved(
            to=(parse_address(to),),
            known_machines=frozenset({HOSTED}),
            forwards=(f"example-gamma@{HOST_B}",),
            warnings=("the registry is a day old",),
        )

    def build(self, **fields):
        return build_message(layout=self.app.config.layout, **fields)

    def copies(self, message, forwards, landed):
        envelope = message.envelope
        return [
            build_message(
                sender=envelope.from_,
                to=(parse_address(forward),),
                re=envelope.re,
                body=envelope.body,
                forwarded_for=str(envelope.to[0]),
                layout=self.app.config.layout,
            )
            for forward in forwards
        ]


def test_given_recipients_and_messages_ports_when_sent_to_a_hosted_machine_then_its_copy_lands(
    capsys, clone_a, remote, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"))
    hooks = Forwarding(app)
    app = dataclasses.replace(
        app, ports=dataclasses.replace(app.ports, recipients=hooks, send_messages=hooks)
    )
    argv = ("send", "--to", f"example-delta@{HOSTED}", "--re", "hi", "--body", "b", "--json")

    code, out, err = _run(capsys, app, *argv)
    record = json.loads(out)
    [copy] = record["forwarded"]

    assert code == 0 and record["sent"] is True
    assert err == "git-inbox: warning (unverified-addressee): the registry is a day old\n"
    assert (copy["sent"], copy["queued"], copy["forwarded_for"]) == (
        True,
        False,
        f"example-delta@{HOSTED}",
    )
    assert {record["path"], copy["path"]} <= set(_tip_files(remote))


def test_given_no_recipients_port_when_sent_to_an_unlisted_machine_then_it_refuses_naming_the_rule(
    capsys, clone_a, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"))
    argv = ("send", "--to", f"example-delta@{HOSTED}", "--re", "hi", "--body", "b", "--json")

    code, out, _ = _run(capsys, app, *argv)

    assert code == 5
    assert json.loads(out)["detail"] == f"{HOSTED} (pass --allow-unknown-machine)"


class Roster:
    def __init__(self, refused: tuple[str, ...] = ()) -> None:
        self.refused = refused

    def check(self, to):
        return AddresseeVerdict(
            refused=self.refused, warnings=("not checked",), noted=("roster stale",)
        )


def test_given_noted_addressee_warnings_when_dry_run_then_they_print_first_and_ride_the_record(
    capsys, clone_a, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), addressees=Roster())

    code, out, err = _run(capsys, app, *SEND, "--dry-run", "--json")
    record = json.loads(out)

    assert code == 0
    assert (record["sent"], record["dry_run"], record["warnings"]) == (
        False,
        True,
        ["roster stale"],
    )
    assert set(record) == {"sent", "dry_run", "id", "path", "text", "warnings"}
    assert err.splitlines() == [
        "git-inbox: warning (unverified-addressee): roster stale",
        "git-inbox: warning (unverified-addressee): not checked",
    ]


def test_given_an_addressee_check_that_refuses_when_sent_then_exit_5_names_unknown_session(
    capsys, clone_a, remote, tmp_path
):
    app = _app(
        clone_a,
        _env(tmp_path, HOST_A, "example-alpha"),
        addressees=Roster(refused=(f"{BETA}: no such session",)),
    )

    code, out, _ = _run(capsys, app, *SEND, "--json")

    assert code == 5
    assert json.loads(out)["detail"] == f"{BETA}: no such session (pass --allow-unknown-session)"
    assert _tip_files(remote) == []


class Section:
    def __init__(self, refuse: str = "") -> None:
        self.refuse = refuse

    def render(self, entries, body, *, allow_assigned, published_head):
        actions = tuple(parse_action(entry) for entry in entries)
        if self.refuse:
            raise ActionRefused(actions[0], self.refuse, "assigned to someone")
        return f"{body}\n\nACTIONS for {actions[0].id}\n", actions, ""


def test_given_an_actions_body_that_refuses_when_sent_then_exit_6_names_the_action(
    capsys, clone_a, remote, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), actions_body=Section("assigned"))
    argv = (*SEND, "--action", "example-task-1@example-repo", "--json")

    code, out, _ = _run(capsys, app, *argv)

    assert code == 6
    assert json.loads(out) == {
        "sent": False,
        "refused": "assigned",
        "action": "example-task-1@example-repo",
        "detail": "assigned to someone",
    }
    assert _tip_files(remote) == []


def test_given_an_actions_body_when_dry_run_then_the_rendered_section_is_in_the_message(
    capsys, clone_a, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), actions_body=Section())
    argv = (*SEND, "--action", "example-task-1@example-repo", "--dry-run", "--json")

    code, out, _ = _run(capsys, app, *argv)

    assert code == 0
    assert "ACTIONS for example-task-1" in json.loads(out)["text"]


class Guard:
    def refusal(self, message):
        return ("grant-spent", "this grant does not authorize a reply")


def test_given_a_send_guard_that_refuses_when_sent_then_exit_5_with_its_detail_and_nothing_lands(
    capsys, clone_a, remote, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), send_guard=Guard())

    code, out, _ = _run(capsys, app, *SEND, "--json")
    dry = _run(capsys, app, *SEND, "--dry-run", "--json")

    assert code == 5
    assert json.loads(out) == {
        "sent": False,
        "refused": "grant-spent",
        "detail": "this grant does not authorize a reply",
    }
    assert dry[0] == 0
    assert _tip_files(remote) == []


class FakeOutbox:
    """The store's outbox, with a journal that can fail, a push that can fail, and a refusal."""

    def __init__(self, app, *, queue_fails=False, push_fails=False, withheld=None) -> None:
        self.real = hosted.StoreOutbox(app)
        self.queue_fails, self.push_fails, self.held = queue_fails, push_fails, withheld

    def withheld(self, message):
        return self.held

    def queue(self, message):
        if self.queue_fails:
            raise PermissionError("journal is read-only")
        self.real.queue(message)

    def remove(self, ids):
        self.real.remove(ids)

    def send(self, message):
        if self.push_fails:
            return SendOutcome(
                sent=False, id=message.envelope.id, path=message.path, ref="r", reason="offline"
            )
        return self.real.send(message)

    def verify_command(self, path):
        return self.real.verify_command(path)


@pytest.mark.parametrize(
    ("queue_fails", "push_fails", "code", "state", "line"),
    [
        (False, True, 0, "queued", "the notifier delivers it, do not re-send; verify: git show"),
        (True, False, 0, "delivered", "the outbox journal is unavailable (PermissionError)"),
        (True, True, 1, "failed", "NOT queued (journal is read-only), so nothing will resend it"),
    ],
)
def test_given_an_outbox_whose_journal_or_push_fails_when_sent_then_the_record_says_which(
    capsys, clone_a, tmp_path, queue_fails, push_fails, code, state, line
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"))
    outbox = FakeOutbox(app, queue_fails=queue_fails, push_fails=push_fails)
    app = dataclasses.replace(app, ports=dataclasses.replace(app.ports, outbox=outbox))

    ran, out, _ = _run(capsys, app, *SEND, "--json")
    text = _run(capsys, app, *SEND)
    record = json.loads(out)

    assert (ran, record["state"]) == (code, state)
    assert line in text[1] + text[2]
    queued = journal.send_queue(tmp_path / f"state-{HOST_A}").load()
    assert {row["id"] for row in queued} == ({record["id"]} if state == "queued" else set())


def test_given_an_outbox_that_withholds_the_text_when_sent_then_exit_5_before_the_journal(
    capsys, clone_a, tmp_path
):
    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"))
    outbox = FakeOutbox(app, withheld="carries a private record")
    app = dataclasses.replace(app, ports=dataclasses.replace(app.ports, outbox=outbox))

    code, out, _ = _run(capsys, app, *SEND, "--json")
    record = json.loads(out)

    assert code == 5
    assert (record["state"], record["reason"]) == ("refused", "carries a private record")
    assert set(record) == {"id", "state", "reason"}
    assert journal.send_queue(tmp_path / f"state-{HOST_A}").load() == []
