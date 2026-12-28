"""`status` reads: one deadline over the read, ids found on extra refs, and many ids in one
pass, through `main` and `git_inbox_status_records` against clones of a local bare remote."""

from __future__ import annotations

import dataclasses
import json
import time

import example_adapters
from conftest import git
from test_cli import ADAPTERS, GIT_INBOX, HOST_A, MESSAGE, _env, _read_by_beta, run

from git_inbox import cli


def _slow_fetch(clone, seconds: int) -> None:
    git(clone, "config", "remote.origin.uploadpack", f"sleep {seconds}; git-upload-pack")


def test_given_a_status_deadline_and_a_fetch_that_hangs_when_status_runs_then_it_exits_1_within_it(
    capsys, clone_a, tmp_path
):
    _slow_fetch(clone_a, 3)
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX, GIT_INBOX_STATUS_DEADLINE_S="1")

    started = time.monotonic()
    code, out, _ = run(capsys, clone_a, env, "status", "no-such-id", "--json")
    elapsed = time.monotonic() - started
    text_code, text_out, text_err = run(capsys, clone_a, env, "status", "no-such-id")

    assert (code, json.loads(out)) == (1, {"ok": False, "error": "status deadline exceeded (1s)"})
    assert elapsed < 3
    assert (text_code, text_out) == (1, "")
    assert text_err == "git-inbox: status deadline exceeded (1s)\n"


def test_given_no_status_deadline_and_a_slow_fetch_when_status_runs_then_it_waits_for_the_fetch(
    capsys, clone_a, tmp_path
):
    _slow_fetch(clone_a, 2)
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)

    code, out, _ = run(capsys, clone_a, env, "status", "no-such-id", "--json")

    assert code == 0
    assert (json.loads(out)["found"], json.loads(out)["fetch"]) == (False, "ok")


def test_given_a_message_only_on_a_find_also_ref_when_status_runs_then_it_is_found_there(
    capsys, clone_a, tmp_path
):
    git(clone_a, "checkout", "-q", "main")
    (clone_a / ".git-inbox" / "b").mkdir(parents=True)
    (clone_a / ".git-inbox" / "b" / "2026-12-12T160000Z-from-a.md").write_text(MESSAGE)
    git(clone_a, "add", ".git-inbox")
    git(clone_a, "commit", "-q", "-m", "message on main")
    git(clone_a, "push", "-q", "origin", "main")
    git(clone_a, "fetch", "-q", "origin")
    plain = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)
    found = {**plain, "GIT_INBOX_FIND_ALSO": "refs/remotes/origin/main"}

    without = json.loads(run(capsys, clone_a, plain, "status", "x1", "--json")[1])
    code, out, _ = run(capsys, clone_a, found, "status", "x1", "--json")

    assert without["found"] is False
    assert code == 0
    assert (json.loads(out)["found"], json.loads(out)["from"]) == (True, "a@example-host-a")


def test_given_three_read_messages_when_their_records_are_read_together_then_one_pass_serves_all(
    capsys, clone_a, clone_b, tmp_path
):
    """Three ids cost the git calls one id does, every receipt is read in batches, and every
    store read is bounded by `read_git_timeout_s`."""
    first, _ = _read_by_beta(capsys, clone_a, clone_b, tmp_path)
    second, _ = _read_by_beta(capsys, clone_a, clone_b, tmp_path)
    third, _ = _read_by_beta(capsys, clone_a, clone_b, tmp_path)
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX, GIT_INBOX_READ_GIT_TIMEOUT_S="7")

    def records(ids: list[str]) -> tuple[dict, list[tuple[str, float | None]]]:
        app = cli.build_app(clone_a, env)
        calls = []
        runner = app.store.runner

        def counted(args, repo, stdin=None, *, timeout_s=None):
            calls.append((" ".join(args[:2]), timeout_s))
            return runner(args, repo, stdin, timeout_s=timeout_s)

        app = dataclasses.replace(app, store=dataclasses.replace(app.store, runner=counted))
        return cli.git_inbox_status_records(app, ids), calls

    one, one_calls = records([first])
    every, every_calls = records([first, second, third])

    assert [every[m]["recipients"][0]["state"] for m in (first, second, third)] == ["read"] * 3
    assert every[first] == one[first]
    assert len(every_calls) == len(one_calls)
    assert not [name for name, _ in every_calls if name == "cat-file blob"]
    assert {timeout for _, timeout in every_calls} == {7.0}


def test_given_a_fetch_record_adapter_and_a_failed_fetch_when_status_runs_then_it_names_its_time(
    capsys, clone_a, tmp_path
):
    (clone_a / "git-inbox.toml").write_text(ADAPTERS + 'fetches = "example_adapters:fetches"\n')
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    env = _env(tmp_path, HOST_A, "example-alpha", **GIT_INBOX)

    code, out, _ = run(capsys, clone_a, env, "status", "no-such-id", "--json")
    text = run(capsys, clone_a, env, "status", "no-such-id")[1]

    assert code == 0
    assert json.loads(out)["last_watcher_fetch_at"] == example_adapters.LAST_FETCH_AT
    assert text.splitlines()[1].endswith(
        f"; the notifier last fetched at {example_adapters.LAST_FETCH_AT})"
    )
