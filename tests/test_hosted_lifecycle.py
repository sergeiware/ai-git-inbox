"""The `hosted` dialect's take, settle and confirm, driven as a host embeds them: build the
`App`, set the ports it supplies, and run the verb's handler, against clones of a local bare
remote."""

from __future__ import annotations

import dataclasses
import json

import example_adapters
from conftest import git
from test_cli import ADAPTERS, BETA, GIT_INBOX, HOST_A, HOST_B, TASK_1, _env, _read_by_beta, _send

from ai_git_inbox import cli
from ai_git_inbox import state as rs
from ai_git_inbox.envelope import SendRefused
from ai_git_inbox.lifecycle import StepRefused
from ai_git_inbox.receipts import WriteOutcome


def _run(capsys, app, *argv: str) -> tuple[int, str, str]:
    args = cli.build_parser(app.config).parse_args(list(argv))
    args.dialect = cli.dialect(app.config)
    code = cli.HANDLERS[args.verb](app, args)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _app(clone, env, **ports):
    app = cli.build_app(clone, {**env, **GIT_INBOX})
    return dataclasses.replace(app, ports=dataclasses.replace(app.ports, **ports))


def _receipts(remote, host: str) -> list[str]:
    files = git(remote, "ls-tree", "-r", "--name-only", f"refs/heads/ai-git-inbox/{host}")
    return [f for f in files.splitlines() if f.endswith(".json")]


class Steps:
    """A `TaskSteps` whose take refuses at `refuse` and whose confirm disagrees when asked."""

    def __init__(self, refuse: str = "", disagree: bool = False) -> None:
        self.refuse, self.disagree, self.calls = refuse, disagree, []

    def take(self, envelope, actions, recipient, me, *, keep_status):
        self.calls.append(("take", str(recipient), str(me)))
        if self.refuse:
            raise StepRefused(self.refuse, "no goal is armed")
        return {"actions": [{"id": a.id, "repo": a.repo} for a in actions], "goal_id": "g-1"}

    def settle(self, envelope, actions, recipient, me, *, left_unassigned):
        return {"actions": [{"id": a.id, "settled": "closed"} for a in actions]}

    def confirm(self, envelope, takers):
        if not self.disagree:
            return [({"actions": ["held"]}, None) for _ in takers]
        found = {"action": TASK_1, "field": "status", "expected": "in_progress", "found": "open"}
        return [({**found, "store_heads": {}}, found) for _ in takers]


def test_given_task_steps_when_a_read_message_is_taken_then_its_receipt_carries_their_evidence(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1)
    steps = Steps()
    app = _app(clone_b, env_b, task_steps=steps)

    code, out, _ = _run(capsys, app, "take", message_id, "--json")
    [path] = [f for f in _receipts(remote, HOST_B) if f.endswith(".taken.json")]
    record = json.loads(git(remote, "show", f"refs/heads/ai-git-inbox/{HOST_B}:{path}"))
    shown = json.loads(out)

    assert code == 0
    assert steps.calls == [("take", BETA, BETA)]
    assert record["evidence"] == {
        "actions": [{"id": "example-task-1", "repo": "example-repo"}],
        "goal_id": "g-1",
    }
    assert record["message_ref"].startswith(f"refs/ai-git-inbox/{HOST_A}:.ai-git-inbox/")
    assert (shown["ok"], shown["pending"], shown["reason"]) == (True, 0, "")
    assert shown["receipts"][0]["verify"] == f"git show origin/ai-git-inbox/{HOST_B}:{path}"


def test_given_task_steps_that_refuse_when_taken_then_it_exits_7_naming_the_step_unwritten(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1)
    app = _app(clone_b, env_b, task_steps=Steps(refuse="goal"))

    code, out, _ = _run(capsys, app, "take", message_id, "--json")
    text_code, _, err = _run(capsys, app, "take", message_id)

    assert (code, json.loads(out)) == (
        7,
        {"ok": False, "refused": "goal", "detail": "no goal is armed"},
    )
    assert (text_code, err) == (7, "git-inbox: take refused at goal: no goal is armed\n")
    assert not [f for f in _receipts(remote, HOST_B) if f.endswith(".taken.json")]


def test_given_an_unread_message_when_taken_then_it_refuses_at_state_naming_the_label(
    capsys, clone_a, tmp_path
):
    (clone_a / "ai-git-inbox.toml").write_text(ADAPTERS)
    code, sent = _send(capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"), "--action", TASK_1)
    assert code == 0
    env_beta = _env(tmp_path, HOST_B, "example-beta")
    clone = tmp_path / "a"
    app = _app(clone, env_beta, task_steps=Steps())

    code, out, _ = _run(capsys, app, "take", sent["id"], "--json")

    assert (code, json.loads(out)["refused"]) == (7, "state")
    assert json.loads(out)["detail"] == "not-read (state no-receipt)"


class Formerly:
    """`Identities` for a session that was `example-old` when the message was sent to it."""

    def me(self):
        from ai_git_inbox.address import Address

        return Address("example-new", HOST_B)

    def addressed_as(self, envelope, me):
        return "example-beta"

    def sent_by(self, envelope, me):
        return False


class ReadByLedger:
    def __init__(self) -> None:
        self.asked = []

    def state(self, envelope, recipient, folded):
        self.asked.append((recipient, folded))
        return rs.READ if recipient.startswith("example-new@") else folded


def test_given_a_former_name_read_by_the_host_when_taken_then_the_receipt_names_that_name(
    capsys, clone_a, tmp_path, remote
):
    (clone_a / "ai-git-inbox.toml").write_text(ADAPTERS)
    code, sent = _send(capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"), "--action", TASK_1)
    assert code == 0
    states, steps = ReadByLedger(), Steps()
    app = _app(
        clone_a,
        _env(tmp_path, HOST_B, "example-new"),
        identities=Formerly(),
        read_states=states,
        task_steps=steps,
    )

    code, out, _ = _run(capsys, app, "take", sent["id"])

    assert code == 0, out
    assert states.asked == [(BETA, "none"), (f"example-new@{HOST_B}", "none")]
    assert steps.calls == [("take", BETA, f"example-new@{HOST_B}")]
    assert out.startswith(f"taken {sent['id']} for {BETA}; verify: git show origin/")


def test_given_an_unresolved_identity_when_a_lifecycle_verb_runs_then_it_exits_5(
    capsys, clone_a, tmp_path
):
    class Unresolved:
        def me(self):
            raise SendRefused("sender-unresolved", "machine unresolved (None)")

    app = _app(clone_a, _env(tmp_path, HOST_A, "example-alpha"), identities=Unresolved())

    code, out, _ = _run(capsys, app, "confirm", "any-id", "--json")

    assert (code, json.loads(out)) == (
        5,
        {
            "sent": False,
            "refused": "sender-unresolved",
            "detail": "machine unresolved (None)",
        },
    )


def test_given_a_disagreeing_task_store_when_confirmed_then_confirm_refused_lands_exit_7(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1)
    assert _run(capsys, _app(clone_b, env_b, task_steps=Steps()), "take", message_id)[0] == 0
    ran = []

    class Recorded:
        def after(self, verb, records):
            ran.append((verb, [r.event for r in records]))
            return 0

    env_a = _env(tmp_path, HOST_A, "example-alpha")
    app = _app(clone_a, env_a, task_steps=Steps(disagree=True), after_receipts=Recorded())

    code, out, err = _run(capsys, app, "confirm", message_id)

    assert code == 7
    assert out.startswith(f"confirm-refused {message_id} for {BETA}; verify: ")
    assert err == (
        f"git-inbox: confirm refused at store: {TASK_1} taken by {BETA}: "
        "status is open, not in_progress\n"
    )
    assert ran == [("confirm", ["confirm-refused"])]
    assert [f for f in _receipts(remote, HOST_A) if f.endswith(".confirm-refused.json")]


def test_given_a_sink_leaving_receipts_pending_when_settled_then_it_exits_1_running_nothing(
    capsys, clone_a, clone_b, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1)
    ran = []

    class Pending:
        ref = f"refs/heads/ai-git-inbox/{HOST_B}"

        def commit(self, records):
            return WriteOutcome(pending=len(records), reason="push rejected")

    class Recorded:
        def after(self, verb, records):
            ran.append(verb)
            return 0

    app = _app(
        clone_b, env_b, task_steps=Steps(), receipt_sink=Pending(), after_receipts=Recorded()
    )

    code, out, err = _run(capsys, app, "settle", message_id)

    assert (code, out, ran) == (1, "", [])
    assert err == "git-inbox: receipt pending (push rejected); the notifier retries it\n"


def test_given_a_failed_fetch_and_tracking_fallback_when_taken_then_the_tracking_copy_is_found(
    capsys, clone_a, clone_b, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1)
    git(clone_b, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    git(clone_b, "update-ref", "-d", f"refs/ai-git-inbox/{HOST_A}")
    git(clone_b, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    steps = Steps(refuse="stop-before-write")
    plain = _app(clone_b, env_b, task_steps=steps)
    fallback = _app(clone_b, {**env_b, "AI_GIT_INBOX_TRACKING_FALLBACK": "true"}, task_steps=steps)

    refused = json.loads(_run(capsys, plain, "take", message_id, "--json")[1])
    code, out, _ = _run(capsys, fallback, "take", message_id, "--json")

    assert refused["refused"] == "message"
    assert (code, json.loads(out)["refused"]) == (7, "stop-before-write")
    assert steps.calls == [("take", BETA, BETA)]


def test_given_no_task_steps_when_taken_then_the_action_provider_takes_each_action(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1)
    app = _app(clone_b, env_b)

    code, out, _ = _run(capsys, app, "take", message_id)

    assert code == 0
    assert out.startswith(f"taken {message_id} for {BETA}; verify: ")
    assert example_adapters.TAKEN == {TASK_1: BETA}
    assert [f for f in _receipts(remote, HOST_B) if f.endswith(".taken.json")]
