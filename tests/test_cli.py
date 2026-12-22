"""The `ai-git-inbox` verbs through `main`, against clones of a local bare remote."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import example_adapters
import pytest
from conftest import git

from ai_git_inbox import cli

HOST_A, HOST_B = "example-host-a", "example-host-b"
BETA = f"example-beta@{HOST_B}"
ADAPTERS = (
    '[adapters]\nactions = "example_adapters:actions"\nevidence = "example_adapters:evidence"\n'
)


@pytest.fixture(autouse=True)
def _reset_adapters():
    example_adapters.BEHAVIOUR.clear()
    example_adapters.TAKEN.clear()
    example_adapters.CALLS.clear()


def _env(tmp_path: Path, host: str, session: str | None, **extra: str) -> dict[str, str]:
    env = {
        "AI_GIT_INBOX_HOST": host,
        "AI_GIT_INBOX_STATE_DIR": str(tmp_path / f"state-{host}"),
        "AI_GIT_INBOX_MACHINES": f"{HOST_A},{HOST_B}",
        **extra,
    }
    if session:
        env["AI_GIT_INBOX_SESSION"] = session
    return env


def run(capsys, repo: Path, env: dict[str, str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["--repo", str(repo), *argv], env=env)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _json(out: str) -> dict:
    return json.loads(out.strip().splitlines()[-1])


def _send(capsys, repo, env, *extra: str, to: str = BETA) -> tuple[int, dict]:
    code, out, err = run(
        capsys, repo, env, "send", "--to", to, "--re", "hi", "--body", "hello", "--json", *extra
    )
    return code, _json(out or err)


def _read_error(path: Path) -> str:
    """The text reading the absent `path` raises, as this OS words it."""
    try:
        path.read_text(encoding="utf-8")
    except OSError as exc:
        return str(exc)
    raise AssertionError(f"{path} exists")


def _refs(remote: Path) -> str:
    return git(remote, "for-each-ref", "refs/heads/ai-git-inbox/")


def test_given_no_session_name_when_sending_then_it_exits_5_and_writes_nothing(
    capsys, clone_a, remote, tmp_path
):
    code, record = _send(capsys, clone_a, _env(tmp_path, HOST_A, None))
    assert (code, record["reason"]) == (5, "sender-unresolved")
    assert _refs(remote) == ""


def test_given_an_unknown_machine_when_sending_then_it_exits_5_unless_allowed(
    capsys, clone_a, remote, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha")
    code, record = _send(capsys, clone_a, env, to="example-beta@example-host-z")
    assert (code, record["reason"]) == (5, "unknown-machine")
    assert _refs(remote) == ""
    code, record = _send(
        capsys, clone_a, env, "--allow-unknown-machine", to="example-beta@example-host-z"
    )
    assert (code, record["state"]) == (0, "sent")


def test_given_a_bad_address_when_sending_then_it_exits_5(capsys, clone_a, tmp_path):
    code, record = _send(
        capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"), to="Not An Address"
    )
    assert (code, record["reason"]) == (5, "bad-address")


def test_given_an_oversize_body_when_sending_then_it_exits_5_naming_both_sizes(
    capsys, clone_a, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha", AI_GIT_INBOX_MAX_BYTES="3")
    code, record = _send(capsys, clone_a, env)
    assert (code, record["reason"]) == (5, "oversize")
    assert "6 bytes" in record["detail"] and "max_bytes is 3" in record["detail"]


def test_given_a_secret_in_the_body_when_sending_then_it_exits_5_without_echoing_it(
    capsys, clone_a, tmp_path
):
    secret = "ghp_" + "z" * 30
    code, out, err = run(
        capsys,
        clone_a,
        _env(tmp_path, HOST_A, "example-alpha"),
        "send",
        "--to",
        BETA,
        "--re",
        "hi",
        "--body",
        secret,
    )
    assert code == 5 and "github-token" in err and secret not in out + err
    assert err.count("secret-shape") == 1


def test_given_dry_run_when_sending_then_no_ref_moves_and_the_file_prints(
    capsys, clone_a, remote, tmp_path
):
    code, out, _ = run(
        capsys,
        clone_a,
        _env(tmp_path, HOST_A, "example-alpha"),
        "send",
        "--to",
        BETA,
        "--re",
        "hi",
        "--body",
        "hello",
        "--dry-run",
    )
    assert code == 0 and "FROM: example-alpha@example-host-a" in out and "\nhello\n" in out
    assert _refs(remote) == ""


def test_given_an_action_and_no_action_provider_when_sending_then_it_exits_6_before_any_write(
    capsys, clone_a, remote, tmp_path
):
    code, record = _send(
        capsys,
        clone_a,
        _env(tmp_path, HOST_A, "example-alpha"),
        "--action",
        "example-task-1@example-repo",
    )
    assert (code, record["reason"]) == (6, "no-action-provider")
    assert _refs(remote) == ""


def test_given_an_assigned_action_when_sending_then_it_exits_6_unless_allowed(
    capsys, clone_a, remote, tmp_path
):
    (clone_a / "ai-git-inbox.toml").write_text(ADAPTERS)
    example_adapters.BEHAVIOUR["check"] = "assigned"
    env = _env(tmp_path, HOST_A, "example-alpha")
    code, record = _send(capsys, clone_a, env, "--action", "example-task-1@example-repo")
    assert (code, record["reason"]) == (6, "assigned")
    assert "example-task-1@example-repo" in record["detail"]
    code, record = _send(
        capsys, clone_a, env, "--action", "example-task-1@example-repo", "--allow-assigned"
    )
    assert code == 0
    shown = git(remote, "show", f"refs/heads/ai-git-inbox/{HOST_A}:{record['path']}")
    assert "ACTIONS-NOTE: assigned-allowed" in shown


def test_given_an_unreachable_remote_when_sending_then_it_is_queued_naming_the_ref(
    capsys, clone_a, tmp_path
):
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    code, record = _send(capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"))
    assert (code, record["state"], record["sent"]) == (0, "queued", False)
    assert record["ref"] == f"refs/heads/ai-git-inbox/{HOST_A}"


def test_given_no_journal_and_no_remote_when_sending_then_it_is_unsent_exit_1(
    capsys, clone_a, tmp_path
):
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory\n")
    env = _env(tmp_path, HOST_A, "example-alpha", AI_GIT_INBOX_STATE_DIR=str(blocked))
    code, record = _send(capsys, clone_a, env)
    assert (code, record["state"]) == (1, "unsent")


def test_given_unknown_usage_when_run_then_it_exits_2(capsys, clone_a, tmp_path):
    assert cli.main(["--repo", str(clone_a), "frobnicate"], env={}) == 2


def test_given_help_when_run_then_every_verb_is_listed(capsys):
    assert cli.main(["--help"], env={}) == 0
    out = capsys.readouterr().out
    assert all(verb in out for verb in cli.VERBS)


def _sent_message(capsys, clone_a, tmp_path, *extra: str) -> str:
    (clone_a / "ai-git-inbox.toml").write_text(ADAPTERS)
    code, record = _send(capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"), *extra)
    assert code == 0, record
    return record["id"]


def test_given_a_message_when_the_recipient_reads_it_then_a_read_receipt_lands_once(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id = _sent_message(capsys, clone_a, tmp_path)
    env_b = _env(tmp_path, HOST_B, "example-beta")
    code, out, _ = run(capsys, clone_b, env_b, "read", message_id)
    assert code == 0 and "hello" in out
    files = git(remote, "ls-tree", "-r", "--name-only", f"refs/heads/ai-git-inbox/{HOST_B}")
    assert files.endswith(f"{message_id}/example-beta@{HOST_B}.read.json")
    code, out, _ = run(capsys, clone_b, env_b, "read", message_id)
    assert code == 0 and "(already read)" in out


def test_given_a_message_for_someone_else_when_read_then_it_exits_7_naming_recipient(
    capsys, clone_a, clone_b, tmp_path
):
    message_id = _sent_message(capsys, clone_a, tmp_path)
    code, _, err = run(capsys, clone_b, _env(tmp_path, HOST_B, "example-gamma"), "read", message_id)
    assert code == 7 and "recipient" in err


def test_given_an_unread_message_when_taken_then_it_exits_7_naming_read(
    capsys, clone_a, clone_b, tmp_path
):
    message_id = _sent_message(capsys, clone_a, tmp_path, "--action", "example-task-1@example-repo")
    (clone_b / "ai-git-inbox.toml").write_text(ADAPTERS)
    code, _, err = run(capsys, clone_b, _env(tmp_path, HOST_B, "example-beta"), "take", message_id)
    assert code == 7 and "take refused at read" in err


def test_given_failing_take_evidence_when_taken_then_it_exits_7_naming_the_step_no_receipt(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id = _sent_message(capsys, clone_a, tmp_path, "--action", "example-task-1@example-repo")
    (clone_b / "ai-git-inbox.toml").write_text(ADAPTERS)
    env_b = _env(tmp_path, HOST_B, "example-beta")
    assert run(capsys, clone_b, env_b, "read", message_id)[0] == 0
    example_adapters.BEHAVIOUR["evidence"] = "cc-task"
    code, _, err = run(capsys, clone_b, env_b, "take", message_id)
    assert code == 7 and "take refused at cc-task" in err
    files = git(remote, "ls-tree", "-r", "--name-only", f"refs/heads/ai-git-inbox/{HOST_B}")
    assert ".taken.json" not in files


def test_given_a_take_when_the_sender_confirms_then_status_reads_confirmed(
    capsys, clone_a, clone_b, tmp_path
):
    message_id = _sent_message(capsys, clone_a, tmp_path, "--action", "example-task-1@example-repo")
    (clone_b / "ai-git-inbox.toml").write_text(ADAPTERS)
    env_a, env_b = _env(tmp_path, HOST_A, "example-alpha"), _env(tmp_path, HOST_B, "example-beta")
    assert run(capsys, clone_b, env_b, "read", message_id)[0] == 0
    code, out, _ = run(capsys, clone_b, env_b, "take", message_id)
    assert code == 0 and f"ai-git-inbox confirm {message_id}" in out
    assert run(capsys, clone_a, env_a, "confirm", message_id)[0] == 0
    code, out, _ = run(capsys, clone_a, env_a, "status", message_id, "--json")
    assert code == 0
    assert _json(out)["recipients"] == [
        {"recipient": BETA, "state": "confirmed", "events": _json(out)["recipients"][0]["events"]}
    ]


def test_given_the_store_disagrees_when_confirming_then_confirm_refused_is_written_exit_7(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id = _sent_message(capsys, clone_a, tmp_path, "--action", "example-task-1@example-repo")
    (clone_b / "ai-git-inbox.toml").write_text(ADAPTERS)
    env_a, env_b = _env(tmp_path, HOST_A, "example-alpha"), _env(tmp_path, HOST_B, "example-beta")
    run(capsys, clone_b, env_b, "read", message_id)
    run(capsys, clone_b, env_b, "take", message_id)
    example_adapters.BEHAVIOUR["verify"] = "assignee"
    code, out, _ = run(capsys, clone_a, env_a, "confirm", message_id)
    assert code == 7 and "confirm-refused" in out and "assignee" in out
    files = git(remote, "ls-tree", "-r", "--name-only", f"refs/heads/ai-git-inbox/{HOST_A}")
    assert f"example-beta@{HOST_B}.confirm-refused.json" in files


def test_given_messages_when_the_inbox_lists_them_then_each_row_carries_its_state(
    capsys, clone_a, clone_b, tmp_path
):
    message_id = _sent_message(capsys, clone_a, tmp_path)
    env_b = _env(tmp_path, HOST_B, "example-beta")
    code, out, _ = run(capsys, clone_b, env_b, "inbox", "--json")
    assert code == 0 and (_json(out)["id"], _json(out)["state"]) == (message_id, "no-receipt")
    run(capsys, clone_b, env_b, "read", message_id)
    code, out, _ = run(capsys, clone_b, env_b, "inbox", "--json")
    assert _json(out)["state"] == "read"


def test_given_an_unknown_id_when_status_runs_then_it_exits_7_naming_the_tip(
    capsys, clone_a, tmp_path
):
    code, _, err = run(
        capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"), "status", "no-such-id"
    )
    assert code == 7 and "status refused at tip" in err


def test_given_files_when_parsed_then_each_prints_and_a_bad_one_fails_exit_1(
    capsys, clone_a, tmp_path
):
    good = Path(__file__).resolve().parent / "fixtures" / "synthetic" / "current.md"
    bad = Path(__file__).resolve().parent / "fixtures" / "synthetic" / "unknown-key.md"
    code, out, _ = run(capsys, clone_a, {}, "parse", str(good), "--json")
    assert code == 0 and _json(out)["from"] == "example-alpha@example-host-a"
    code, _, err = run(capsys, clone_a, {}, "parse", str(bad))
    assert code == 1 and "malformed:header-line" in err


def test_given_an_address_list_when_matched_then_direct_beats_broadcast(capsys, clone_a):
    code, out, _ = run(
        capsys,
        clone_a,
        {},
        "match",
        "--to",
        "a@m, *@m",
        "--machine",
        "m",
        "--live",
        "a,b",
        "--json",
    )
    assert code == 0 and _json(out)["classes"] == {"a": "direct", "b": "broadcast"}


def test_given_a_queued_send_when_watch_runs_with_the_remote_back_then_it_reports_the_resend(
    capsys, clone_a, remote, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha")
    url = git(clone_a, "remote", "get-url", "origin")
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    code, record = _send(capsys, clone_a, env)
    assert (code, record["state"]) == (0, "queued")
    git(clone_a, "remote", "set-url", "origin", url)
    code, out, _ = run(capsys, clone_a, env, "watch", "--once")
    assert code == 0 and f"resent {record['id']}" in out
    files = git(remote, "ls-tree", "-r", "--name-only", f"refs/heads/ai-git-inbox/{HOST_A}")
    assert record["path"] in files


GIT_INBOX = {"AI_GIT_INBOX_CLI_DIALECT": "git-inbox"}
TASK_1, TASK_2 = "example-task-1@example-repo", "example-task-2@example-repo"


def _receipt(remote: Path, host: str, message_id: str, event: str) -> dict:
    files = git(remote, "ls-tree", "-r", "--name-only", f"refs/heads/ai-git-inbox/{host}")
    path = next(f for f in files.splitlines() if f.endswith(f"{message_id}/{BETA}.{event}.json"))
    return json.loads(git(remote, "show", f"refs/heads/ai-git-inbox/{host}:{path}"))


def _read_by_beta(capsys, clone_a, clone_b, tmp_path, *actions: str) -> tuple[str, dict]:
    extra = [arg for action in actions for arg in ("--action", action)]
    message_id = _sent_message(capsys, clone_a, tmp_path, *extra)
    (clone_b / "ai-git-inbox.toml").write_text(ADAPTERS)
    env_b = _env(tmp_path, HOST_B, "example-beta")
    assert run(capsys, clone_b, env_b, "read", message_id)[0] == 0
    return message_id, env_b


def test_given_the_git_inbox_dialect_when_a_send_is_refused_then_record_and_prefix_follow_it(
    capsys, clone_a, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    argv = ("send", "--to", "bad@@x", "--re", "s", "--body", "b")
    code, out, _ = run(capsys, clone_a, env, *argv, "--json")
    assert code == 5 and out.startswith("{\n  ")
    assert json.loads(out) == {
        "sent": False,
        "refused": "bad-address",
        "detail": "not a slug@machine address: 'bad@@x'",
    }
    code, _, err = run(capsys, clone_a, env, *argv)
    assert code == 5 and err.startswith("git-inbox: refused (bad-address): ")


@pytest.mark.parametrize("verb", ["take", "confirm"])
def test_given_the_git_inbox_dialect_when_a_verb_finds_no_message_then_it_exits_7_at_message(
    capsys, clone_a, tmp_path, verb
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    code, out, _ = run(capsys, clone_a, env, verb, "no-such-id", "--json")
    record = json.loads(out)
    assert code == 7 and (record["ok"], record["refused"]) == (False, "message")
    code, _, err = run(capsys, clone_a, env, verb, "no-such-id")
    assert code == 7 and err.startswith(f"git-inbox: {verb} refused at message: no-such-id ")


@pytest.mark.parametrize("content", [None, b"\xff\xfe not utf-8"])
def test_given_an_unreadable_body_file_when_sending_then_it_exits_5_before_any_write(
    capsys, clone_a, remote, tmp_path, content
):
    body = tmp_path / "body.md"
    if content is not None:
        body.write_bytes(content)
    code, out, _ = run(
        capsys,
        clone_a,
        _env(tmp_path, HOST_A, "example-alpha"),
        "send",
        "--to",
        BETA,
        "--re",
        "hi",
        "--body-file",
        str(body),
        "--json",
    )
    record = _json(out)
    assert (code, record["reason"]) == (5, "body-file-unreadable")
    assert record["detail"].startswith(f"{body}: ")
    assert _refs(remote) == ""


def _broadcast_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return _env(
        tmp_path,
        HOST_A,
        "example-alpha",
        AI_GIT_INBOX_BROADCAST_REASONS="gate,incident",
        AI_GIT_INBOX_BROADCAST_MAX_PER_WINDOW="1",
        **extra,
    )


@pytest.mark.parametrize(
    ("extra", "reason"),
    [((), "broadcast-needs-reason"), (("--broadcast-reason", "whim"), "broadcast-reason-unknown")],
)
def test_given_broadcast_reasons_when_a_wildcard_lacks_a_listed_reason_then_it_exits_5(
    capsys, clone_a, remote, tmp_path, extra, reason
):
    code, record = _send(capsys, clone_a, _broadcast_env(tmp_path), *extra, to=f"*@{HOST_B}")
    assert (code, record["reason"]) == (5, reason)
    assert _refs(remote) == ""


def test_given_retired_budget_config_when_sending_authorized_wildcards_then_each_delivers(
    capsys, clone_a, tmp_path
):
    cfg_file = tmp_path / "retired-budget.toml"
    cfg_file.write_text(
        'broadcast_reasons = ["gate", "incident"]\n'
        "broadcast_window_s = 86400\n"
        "broadcast_max_per_window = 1\n",
        encoding="utf-8",
    )
    env = _broadcast_env(tmp_path, AI_GIT_INBOX_CONFIG=str(cfg_file))
    first = _send(
        capsys,
        clone_a,
        env,
        "--broadcast-reason",
        "gate",
        "--re",
        "gate-1",
        "--body",
        "first",
        to=f"*@{HOST_B}",
    )
    second = _send(
        capsys,
        clone_a,
        env,
        "--broadcast-reason",
        "incident",
        "--re",
        "incident-2",
        "--body",
        "second",
        to=f"*@{HOST_B}",
    )
    assert (first[0], first[1]["state"]) == (0, "sent")
    assert (second[0], second[1]["state"]) == (0, "sent")
    assert first[1]["id"] != second[1]["id"]


@pytest.mark.parametrize(
    ("extra", "re_text"),
    [({"AI_GIT_INBOX_BROADCAST_EXEMPT_SENDERS": "example-alpha"}, "hi"), ({}, "session: x")],
)
def test_given_an_exempt_sender_or_subject_when_sending_a_wildcard_then_no_reason_is_asked(
    capsys, clone_a, tmp_path, extra, re_text
):
    env = _broadcast_env(tmp_path, AI_GIT_INBOX_BROADCAST_EXEMPT_RE_PREFIXES="session:", **extra)
    code, out, _ = run(
        capsys,
        clone_a,
        env,
        "send",
        "--to",
        f"*@{HOST_B}",
        "--re",
        re_text,
        "--body",
        "b",
        "--dry-run",
        "--json",
    )
    assert (code, _json(out)["state"]) == (0, "dry-run")


def test_given_no_broadcast_reasons_when_a_wildcard_send_has_no_reason_then_it_sends(
    capsys, clone_a, tmp_path
):
    code, record = _send(capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"), to=f"*@{HOST_B}")
    assert (code, record["state"]) == (0, "sent")


def test_given_the_git_inbox_dialect_when_parse_has_no_input_then_it_exits_2(
    capsys, clone_a, tmp_path
):
    code, _, err = run(capsys, clone_a, GIT_INBOX, "parse")
    assert (code, err) == (2, "git-inbox parse: name files or --source\n")
    assert run(capsys, clone_a, {}, "parse")[0] == 0


MESSAGE = (
    "FROM: a@example-host-a\nTO: b@example-host-b\nSENT: 2026-12-12T1600Z\nRE: hi\nID: x1\n\nbody\n"
)


def test_given_the_git_inbox_dialect_when_a_file_is_parsed_then_one_list_with_its_checkout_path(
    capsys, clone_a
):
    (clone_a / "sub").mkdir()
    file = clone_a / "sub" / "msg.md"
    file.write_text(MESSAGE)
    code, out, _ = run(capsys, clone_a, GIT_INBOX, "parse", str(file), "--json")
    assert code == 0 and out.startswith("[\n  {\n")
    assert json.loads(out) == [
        {
            "addressing": "header",
            "from": "a@example-host-a",
            "id": "x1",
            "path": "sub/msg.md",
            "re": "hi",
            "sent": "2026-12-12T1600Z",
            "source": "file",
            "to": ["b@example-host-b"],
        }
    ]
    code, out, _ = run(capsys, clone_a, GIT_INBOX, "parse", str(file))
    assert (code, out) == (0, "x1  a@example-host-a -> b@example-host-b  RE: hi\n")


def test_given_the_git_inbox_dialect_when_a_file_is_refused_then_its_record_names_the_reason_exit_1(
    capsys, clone_a
):
    file = clone_a / "bad.md"
    file.write_text("not a message\n")
    code, out, _ = run(capsys, clone_a, GIT_INBOX, "parse", str(file), "--json")
    [record] = json.loads(out)
    assert code == 1 and (record["source"], record["path"]) == ("file", "bad.md")
    assert record["refused"].startswith(("malformed", "unaddressed"))


def _commit_to_main(clone: Path, path: str, text: str) -> None:
    (clone / path).parent.mkdir(parents=True, exist_ok=True)
    (clone / path).write_text(text)
    git(clone, "add", path)
    git(clone, "commit", "-q", "-m", "message on main")
    git(clone, "push", "-q", "origin", "main")


def test_given_messages_on_main_when_parsed_from_main_then_to_slug_and_since_hours_filter(
    capsys, clone_a, clone_b
):
    _commit_to_main(clone_a, ".ai-git-inbox/b/2020-01-01T000000Z-from-a.md", MESSAGE)
    _commit_to_main(
        clone_a, ".ai-git-inbox/c/2099-01-01T000000Z-from-a.md", MESSAGE.replace("x1", "x2")
    )
    git(clone_b, "fetch", "-q", "origin")

    def ids(*extra: str) -> list[str]:
        code, out, _ = run(
            capsys, clone_b, GIT_INBOX, "parse", "--source", "main", *extra, "--json"
        )
        assert code == 0
        return sorted(record["id"] for record in json.loads(out))

    assert ids() == ["x1", "x2"]
    assert ids("--to-slug", "b") == ["x1"]
    assert ids("--since-hours", "1") == ["x2"]
    code, out, _ = run(capsys, clone_b, GIT_INBOX, "parse", "--source", "main", "--json")
    assert {r["source"] for r in json.loads(out)} == {"origin/main"}


def test_given_no_fetched_main_when_parsed_from_source_main_then_it_exits_1_naming_the_fetch(
    capsys, clone_a
):
    git(clone_a, "update-ref", "-d", "refs/remotes/origin/main")
    code, _, err = run(capsys, clone_a, {}, "parse", "--source", "main")
    assert code == 1 and "no fetched main ref" in err and "git fetch" in err


def test_given_sent_messages_when_parsed_from_the_inbox_source_then_to_slug_keeps_one_recipient(
    capsys, clone_a, clone_b, tmp_path
):
    env_a = _env(tmp_path, HOST_A, "example-alpha")
    _send(capsys, clone_a, env_a)
    _send(capsys, clone_a, env_a, to=f"example-gamma@{HOST_B}")
    code, out, _ = run(
        capsys,
        clone_b,
        {},
        "parse",
        "--source",
        "ai-git-inbox",
        "--to-slug",
        "example-gamma",
        "--json",
    )
    records = [json.loads(line) for line in out.splitlines()]
    assert code == 0 and [r["to"] for r in records] == [[f"example-gamma@{HOST_B}"]]


def test_given_an_address_list_when_matched_then_the_record_names_machine_to_and_classes(
    capsys, clone_a
):
    argv = ("match", "--to", "b@m,*@m", "--machine", "m", "--live", "b,c")
    code, out, _ = run(capsys, clone_a, {}, *argv, "--json")
    record = _json(out)
    assert code == 0
    assert (record["machine"], record["to"], record["direct"], record["broadcast"]) == (
        "m",
        ["b@m", "*@m"],
        ["b"],
        ["c"],
    )
    code, out, _ = run(capsys, clone_a, GIT_INBOX, *argv)
    assert out == "m: direct b; broadcast c; pending -\n"


def test_given_no_live_flag_when_matching_this_host_then_its_registered_sessions_are_probed(
    capsys, clone_a, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha")
    assert run(capsys, clone_a, env, "register", "--name", "example-gamma")[0] == 0
    code, out, _ = run(capsys, clone_a, env, "match", "--to", f"*@{HOST_A}", "--json")
    assert code == 0 and _json(out)["classes"] == {"example-gamma": "broadcast"}
    code, out, _ = run(
        capsys, clone_a, env, "match", "--to", f"*@{HOST_B}", "--machine", HOST_B, "--json"
    )
    record = _json(out)
    assert (record["broadcast"], record["reason"]) == (None, "live-sessions-unavailable")


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")
def test_given_tmux_prefixes_when_matching_this_host_then_prefixed_tmux_sessions_are_live(
    capsys, clone_a, tmp_path
):
    sockets = Path(tempfile.mkdtemp(prefix="agi-tmux-"))
    tmux_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    tmux_env["TMUX_TMPDIR"] = str(sockets)
    for name in ("c-example-delta", "cx-r-example-epsilon", "other-example-zeta"):
        subprocess.run(["tmux", "new-session", "-d", "-s", name], env=tmux_env, check=True)
    try:
        prefixed = _env(
            tmp_path,
            HOST_A,
            "example-alpha",
            TMUX_TMPDIR=str(sockets),
            AI_GIT_INBOX_TMUX_SESSION_PREFIXES="c-,cx-,cx-r-",
        )
        code, out, _ = run(capsys, clone_a, prefixed, "match", "--to", f"*@{HOST_A}", "--json")
        assert code == 0 and _json(out)["classes"] == {
            "example-delta": "broadcast",
            "example-epsilon": "broadcast",
        }
        unprefixed = _env(tmp_path, HOST_A, "example-alpha", TMUX_TMPDIR=str(sockets))
        code, out, _ = run(capsys, clone_a, unprefixed, "match", "--to", f"*@{HOST_A}", "--json")
        assert code == 0 and _json(out)["classes"] == {}
        subprocess.run(["tmux", "kill-server"], env=tmux_env, check=True)
        code, out, _ = run(capsys, clone_a, prefixed, "match", "--to", f"*@{HOST_A}", "--json")
        assert code == 0 and _json(out)["classes"] == {}
    finally:
        subprocess.run(["tmux", "kill-server"], env=tmux_env, check=False, capture_output=True)
        shutil.rmtree(sockets, ignore_errors=True)


def test_given_no_machine_when_matching_then_it_exits_5_machine_unresolved(capsys, clone_a):
    code, out, _ = run(capsys, clone_a, {}, "match", "--to", "a@m", "--json")
    assert (code, _json(out)["reason"]) == (5, "machine-unresolved")


def test_given_the_git_inbox_dialect_when_status_names_an_unknown_id_then_it_exits_0_unfound(
    capsys, clone_a, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    assert run(capsys, clone_a, env, "watch", "--once")[0] == 0
    fetched = json.loads((tmp_path / f"state-{HOST_A}" / "status.json").read_text())
    assert fetched["last_fetch_at"] == fetched["at"]
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert run(capsys, clone_a, env, "watch", "--once")[0] == 0
    code, out, _ = run(capsys, clone_a, env, "status", "no-such-id", "--json")
    record = json.loads(out)
    assert code == 0 and out.startswith("{\n  ")
    assert (record["message_id"], record["found"], record["from"], record["re"]) == (
        "no-such-id",
        False,
        None,
        None,
    )
    assert (record["recipients"], record["foreign"]) == ([], [])
    assert record["fetch"] != "ok" and record["last_watcher_fetch_at"] == fetched["at"]
    code, out, _ = run(capsys, clone_a, env, "status", "no-such-id")
    assert code == 0 and out.startswith("no-such-id: not on any fetched tip\n")


def test_given_the_git_inbox_dialect_when_status_names_a_message_then_rows_carry_locations(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, _env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path)
    env_a = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    code, out, _ = run(capsys, clone_a, env_a, "status", message_id, "--json")
    record = json.loads(out)
    assert code == 0 and (record["found"], record["re"], record["fetch"]) == (True, "hi", "ok")
    [row] = record["recipients"]
    assert (row["recipient"], row["state"]) == (BETA, "read")
    assert row["locations"]["read"].endswith(f"{message_id}/{BETA}.read.json")
    assert "last_watcher_fetch_at" not in record


def test_given_a_session_when_whoami_runs_then_it_prints_its_address_or_refuses_unresolved(
    capsys, clone_a, tmp_path
):
    code, out, _ = run(capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"), "whoami", "--json")
    assert (code, _json(out)) == (0, {"slug": "example-alpha", "machine": HOST_A})
    code, out, _ = run(capsys, clone_a, _env(tmp_path, HOST_A, None), "whoami", "--json")
    assert (code, _json(out)["reason"]) == (5, "sender-unresolved")


def test_given_a_message_when_mark_read_runs_then_it_reads_like_read(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id = _sent_message(capsys, clone_a, tmp_path)
    code, out, _ = run(
        capsys, clone_b, _env(tmp_path, HOST_B, "example-beta"), "mark-read", message_id
    )
    assert code == 0 and "hello" in out
    assert _receipt(remote, HOST_B, message_id, "read")["event"] == "read"


def test_given_two_actions_when_one_is_taken_with_keep_status_then_the_receipt_names_only_it(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1, TASK_2)
    example_adapters.CALLS.clear()
    code, _, _ = run(
        capsys, clone_b, env_b, "take", message_id, "--action", TASK_2, "--keep-status"
    )
    assert code == 0
    assert example_adapters.CALLS == [("take", TASK_2, True)]
    evidence = _receipt(remote, HOST_B, message_id, "taken")["evidence"]
    assert evidence == {"actions": [TASK_2], "keep_status": True}


def test_given_an_action_the_message_lacks_when_taken_then_it_exits_7_at_actions_with_no_receipt(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1)
    code, _, err = run(capsys, clone_b, env_b, "take", message_id, "--action", TASK_2)
    assert code == 7 and "take refused at actions" in err
    files = git(remote, "ls-tree", "-r", "--name-only", f"refs/heads/ai-git-inbox/{HOST_B}")
    assert ".taken.json" not in files


def test_given_a_published_head_when_sending_actions_then_the_provider_checks_with_it(
    capsys, clone_a, tmp_path
):
    head = "0123456789abcdefghijklmnopqrstuv"
    message_id = _sent_message(
        capsys, clone_a, tmp_path, "--action", TASK_1, "--published-head", head
    )
    assert message_id and example_adapters.CALLS == [("check", head)]


def test_given_an_addressee_check_when_sending_to_an_unknown_session_then_it_exits_5(
    capsys, clone_a, remote, tmp_path
):
    (clone_a / "ai-git-inbox.toml").write_text(
        ADAPTERS + 'addressees = "example_adapters:addressees"\n'
    )
    example_adapters.BEHAVIOUR["unknown"] = "example-beta"
    env = _env(tmp_path, HOST_A, "example-alpha")
    code, record = _send(capsys, clone_a, env)
    assert (code, record["reason"]) == (5, "unknown-session")
    assert BETA in record["detail"] and "--allow-unknown-session" in record["detail"]
    assert _refs(remote) == ""
    code, record = _send(capsys, clone_a, env, "--allow-unknown-session")
    assert (code, record["state"]) == (0, "sent")
    example_adapters.BEHAVIOUR["unknown"] = ""
    code, out, err = run(
        capsys, clone_a, env, "send", "--to", BETA, "--re", "hi", "--body", "b", "--json"
    )
    assert code == 0 and "warning (unverified-addressee): roster is a day old" in err


def test_given_a_read_message_when_settled_then_a_settled_receipt_names_each_action(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1, TASK_2)
    code, out, _ = run(capsys, clone_b, env_b, "settle", message_id, "--action", TASK_1, "--json")
    assert (code, _json(out)["state"]) == (0, "settled")
    evidence = _receipt(remote, HOST_B, message_id, "settled")["evidence"]
    assert evidence == {"actions": [{"action": TASK_1, "settled": "closed", "status": "closed"}]}
    code, out, _ = run(
        capsys, clone_a, _env(tmp_path, HOST_A, "example-alpha"), "status", message_id
    )
    assert f"{BETA:<40} settled" in out


def test_given_an_unsettleable_action_when_settled_then_it_exits_7_naming_it_and_writes_no_receipt(
    capsys, clone_a, clone_b, remote, tmp_path
):
    message_id, env_b = _read_by_beta(capsys, clone_a, clone_b, tmp_path, TASK_1)
    example_adapters.BEHAVIOUR["settle"] = "store"
    code, _, err = run(capsys, clone_b, env_b, "settle", message_id)
    assert code == 7 and f"settle refused at store: {TASK_1} open" in err
    files = git(remote, "ls-tree", "-r", "--name-only", f"refs/heads/ai-git-inbox/{HOST_B}")
    assert ".settled.json" not in files


@pytest.mark.parametrize(
    ("read_first", "extra", "step"),
    [(False, (), "read"), (True, ("--left-unassigned", " "), "args")],
)
def test_given_an_unread_message_or_a_blank_reason_when_settled_then_it_exits_7_at_that_step(
    capsys, clone_a, clone_b, tmp_path, read_first, extra, step
):
    message_id = _sent_message(capsys, clone_a, tmp_path, "--action", TASK_1)
    (clone_b / "ai-git-inbox.toml").write_text(ADAPTERS)
    env_b = _env(tmp_path, HOST_B, "example-beta")
    if read_first:
        run(capsys, clone_b, env_b, "read", message_id)
    code, _, err = run(capsys, clone_b, env_b, "settle", message_id, *extra)
    assert code == 7 and f"settle refused at {step}" in err


def test_given_the_git_inbox_dialect_when_help_runs_then_the_program_is_git_inbox(capsys, clone_a):
    assert cli.main(["--repo", str(clone_a), "--help"], env=GIT_INBOX) == 0
    assert capsys.readouterr().out.startswith("usage: git-inbox ")


def test_given_git_inbox_and_an_unreadable_body_file_when_sending_then_exit_5_in_its_words(
    capsys, clone_a, remote, tmp_path
):
    body = tmp_path / "absent.md"
    detail = f"{body}: {_read_error(body)}"
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    argv = ("send", "--to", BETA, "--re", "hi", "--body-file", str(body))
    code, out, err = run(capsys, clone_a, env, *argv, "--json")
    assert (code, err) == (5, "")
    assert json.loads(out) == {"sent": False, "refused": "body-file-unreadable", "detail": detail}
    code, out, err = run(capsys, clone_a, env, *argv)
    assert (code, out) == (5, "")
    assert err == f"git-inbox: refused (body-file-unreadable): {detail}\n"
    assert _refs(remote) == ""


def test_given_git_inbox_and_a_wildcard_with_no_reason_when_sending_then_exit_5_unwritten(
    capsys, clone_a, remote, tmp_path
):
    code, out, _ = run(
        capsys,
        clone_a,
        _broadcast_env(tmp_path, **GIT_INBOX),
        "send",
        "--to",
        f"*@{HOST_B}",
        "--re",
        "hi",
        "--body",
        "b",
        "--json",
    )
    record = json.loads(out)
    assert (code, record["sent"], record["refused"]) == (5, False, "broadcast-needs-reason")
    assert record["detail"].startswith("address the sessions")
    assert _refs(remote) == ""


def _without_warnings(err):
    return [line for line in err.splitlines() if not line.startswith("git-inbox: warning (")]


@pytest.mark.parametrize(
    ("reason", "extra_env", "to", "body", "detail"),
    [
        (
            "oversize",
            {"AI_GIT_INBOX_MAX_BYTES": "3"},
            BETA,
            "hello",
            "body is 6 bytes, max_bytes is 3",
        ),
        (
            "secret-shape",
            {},
            BETA,
            "ghp_" + "z" * 30,
            "the message matches the github-token pattern class",
        ),
        (
            "unknown-machine",
            {},
            "example-beta@example-host-z",
            "hello",
            "example-host-z (pass --allow-unknown-machine)",
        ),
        ("unknown-session", {}, BETA, "hello", f"{BETA} (pass --allow-unknown-session)"),
        (
            "broadcast-needs-reason",
            {
                "AI_GIT_INBOX_BROADCAST_REASONS": "gate,incident",
                "AI_GIT_INBOX_BROADCAST_MAX_PER_WINDOW": "1",
            },
            f"*@{HOST_B}",
            "hello",
            "address the sessions that must act (slug@machine); a wildcard send needs "
            "--broadcast-reason gate|incident",
        ),
    ],
)
def test_given_git_inbox_and_a_package_refusal_when_sending_then_the_reason_prints_once(
    capsys, clone_a, remote, tmp_path, reason, extra_env, to, body, detail
):
    (clone_a / "ai-git-inbox.toml").write_text(
        ADAPTERS + 'addressees = "example_adapters:addressees"\n'
    )
    example_adapters.BEHAVIOUR["unknown"] = "example-beta" if reason == "unknown-session" else ""
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX, **extra_env)
    argv = ("send", "--to", to, "--re", "hi", "--body", body)
    code, out, err = run(capsys, clone_a, env, *argv, "--json")
    assert (code, _without_warnings(err)) == (5, [])
    assert json.loads(out) == {"sent": False, "refused": reason, "detail": detail}
    code, out, err = run(capsys, clone_a, env, *argv)
    assert (code, out) == (5, "")
    assert _without_warnings(err) == [f"git-inbox: refused ({reason}): {detail}"]
    assert _refs(remote) == ""


def test_given_the_git_inbox_dialect_when_an_action_does_not_parse_then_it_refuses_5_as_bad_action(
    capsys, clone_a, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    code, out, _ = run(
        capsys, clone_a, env, "send", "--to", BETA, "--re", "hi", "--body", "b",
        "--action", "no-repo", "--json",
    )  # fmt: skip
    assert (code, json.loads(out)) == (
        5,
        {
            "sent": False,
            "refused": "bad-action",
            "detail": "malformed:actions: 'no-repo' is not <task-id>@<repo>",
        },
    )


@pytest.mark.parametrize("verb", ["take", "settle", "confirm"])
def test_given_git_inbox_and_no_message_when_a_verb_runs_then_it_names_the_refs_and_fetch(
    capsys, clone_a, tmp_path, verb
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    code, out, _ = run(capsys, clone_a, env, verb, "no-such-id", "--json")
    assert (code, json.loads(out)["detail"]) == (
        7,
        "no-such-id is on no fetched refs/ai-git-inbox/* tip",
    )
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    code, _, err = run(capsys, clone_a, env, verb, "no-such-id")
    assert code == 7
    assert err.startswith(
        f"git-inbox: {verb} refused at message: no-such-id is on no fetched "
        "refs/ai-git-inbox/* tip; fetch failed (fatal: '"
    )
    assert " ... fatal: Could not read from remote repository. ... " in err


def test_given_git_inbox_and_a_failed_fetch_when_status_runs_then_it_names_the_notifier(
    capsys, clone_a, tmp_path
):
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    code, out, _ = run(capsys, clone_a, env, "status", "no-such-id", "--json")
    assert code == 0 and json.loads(out)["fetch"].startswith("fetch failed (fatal: '")
    code, out, _ = run(capsys, clone_a, env, "status", "no-such-id")
    assert code == 0
    assert out.splitlines()[1].startswith("  (fetch failed (fatal: '")
    assert out.splitlines()[1].endswith("; the notifier last fetched at unknown)")


def test_given_git_inbox_and_an_unreadable_file_when_parsed_then_one_error_exit_1(
    capsys, clone_a, tmp_path
):
    good = clone_a / "msg.md"
    good.write_text(MESSAGE)
    absent = tmp_path / "absent.md"
    code, out, _ = run(capsys, clone_a, GIT_INBOX, "parse", str(good), str(absent), "--json")
    assert (code, json.loads(out)) == (1, {"error": _read_error(absent)})


def test_given_git_inbox_and_a_file_over_max_bytes_when_parsed_then_it_is_refused(capsys, clone_a):
    file = clone_a / "msg.md"
    file.write_text(MESSAGE)
    env = {**GIT_INBOX, "AI_GIT_INBOX_MAX_BYTES": "3"}
    code, out, _ = run(capsys, clone_a, env, "parse", str(file), "--json")
    [record] = json.loads(out)
    assert code == 1 and record["refused"] == "oversize"


def test_given_git_inbox_when_parsing_the_inbox_source_then_tracking_refs_are_read_unfetched(
    capsys, clone_a, clone_b, tmp_path
):
    env_a = _env(tmp_path, HOST_A, "example-alpha")
    _send(capsys, clone_a, env_a)
    _send(capsys, clone_a, env_a, to=f"example-gamma@{HOST_B}")
    argv = ("parse", "--source", "ai-git-inbox", "--json")
    code, out, err = run(capsys, clone_b, GIT_INBOX, *argv)
    assert (code, json.loads(out)) == (
        1,
        {"error": "no fetched ai-git-inbox ref under refs/remotes/; run git fetch first"},
    )
    git(clone_b, "fetch", "-q", "origin")
    code, out, _ = run(capsys, clone_b, GIT_INBOX, *argv, "--to-slug", "example-gamma")
    [record] = json.loads(out)
    assert code == 0 and record["to"] == [f"example-gamma@{HOST_B}"]
    assert record["source"] == f"origin/ai-git-inbox/{HOST_A}"
    assert git(clone_b, "for-each-ref", "refs/ai-git-inbox/") == ""


def test_given_git_inbox_and_no_tracking_main_when_parsing_main_then_it_names_the_listing(
    capsys, clone_a
):
    git(clone_a, "update-ref", "-d", "refs/remotes/origin/main")
    code, out, _ = run(capsys, clone_a, GIT_INBOX, "parse", "--source", "main", "--json")
    assert code == 1
    assert json.loads(out)["error"].startswith("cannot list refs/remotes/origin/main: fatal: ")
