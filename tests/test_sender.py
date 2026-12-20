"""The plumbing sender against a local bare remote."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import threading
from pathlib import Path

import pytest
from conftest import git

from ai_git_inbox import envelope as env
from ai_git_inbox.address import Address
from ai_git_inbox.gitrun import REFUSAL_REASON_MAX, GitResult, refusal_reason, run_git
from ai_git_inbox.sender import InboxSender

ALPHA = Address("example-alpha", "example-host-a")
BETA = Address("example-beta", "example-host-b")
NOW = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)
REF = "refs/heads/ai-git-inbox/example-host-a"


def _message(body: str = "hello", now: dt.datetime = NOW, **kwargs) -> env.Message:
    return env.build_message(sender=ALPHA, to=(BETA,), re="hi", body=body, now=now, **kwargs)


def _sender(repo: Path, **kwargs) -> InboxSender:
    kwargs.setdefault("retention_days", None)
    return InboxSender(repo=repo, machine=ALPHA.machine, sleep=lambda _s: None, **kwargs)


def _snapshot(repo: Path) -> tuple[str, bytes, str]:
    index = (repo / ".git" / "index").read_bytes()
    return (
        git(repo, "rev-parse", "HEAD"),
        hashlib.sha256(index).digest(),
        git(repo, "status", "--porcelain"),
    )


def test_given_a_stalled_fetch_when_another_sender_sends_then_both_messages_land(
    clone_a, clone_b, remote
):
    assert _sender(clone_b).send(_message(message_id="seed")).sent
    entered, release = threading.Event(), threading.Event()
    results = []

    def slow_fetch(args, repo, stdin=None, *, timeout_s=None):
        if args[0] == "fetch" and not entered.is_set():
            entered.set()
            if not release.wait(10):
                raise RuntimeError("test fetch was not released")
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    first = _message(body="first", message_id="first", now=NOW + dt.timedelta(minutes=1))
    second = _message(body="second", message_id="second", now=NOW + dt.timedelta(minutes=2))
    worker = threading.Thread(
        target=lambda: results.append(_sender(clone_a, runner=slow_fetch).send(first))
    )
    worker.start()
    try:
        assert entered.wait(5)
        outcome = _sender(clone_a, lock_timeout_s=0.3).send(second)
        assert outcome.sent, outcome.reason
        advanced = git(clone_a, "rev-parse", _sender(clone_a).read_ref)
    finally:
        release.set()
        worker.join(15)
    assert not worker.is_alive()
    assert len(results) == 1 and results[0].sent
    current = git(clone_a, "rev-parse", _sender(clone_a).read_ref)
    git(clone_a, "merge-base", "--is-ancestor", advanced, current)
    paths = git(remote, "ls-tree", "-r", "--name-only", REF).splitlines()
    assert first.path in paths and second.path in paths


def test_given_an_existing_fetch_head_when_a_message_is_sent_then_it_is_unchanged(clone_a):
    assert _sender(clone_a).send(_message(message_id="seed")).sent
    fetch_head = clone_a / ".git" / "FETCH_HEAD"
    fetch_head.write_text("another fetch owns this file\n", encoding="utf-8")
    assert _sender(clone_a).send(_message(message_id="second")).sent
    assert fetch_head.read_text(encoding="utf-8") == "another fetch owns this file\n"


def test_given_a_message_when_sent_then_it_lands_on_the_host_ref_and_the_checkout_is_untouched(
    clone_a, remote
):
    before = _snapshot(clone_a)
    outcome = _sender(clone_a, trailers=("Reviewed-by: nobody",)).send(_message())
    assert outcome.sent and outcome.ref == REF
    assert _snapshot(clone_a) == before
    assert git(remote, "rev-parse", REF) == outcome.commit
    assert git(remote, "log", "-1", "--format=%B", REF).splitlines() == [
        f"ai-git-inbox: {outcome.id}",
        "",
        "Reviewed-by: nobody",
    ]
    assert git(remote, "show", f"{REF}:{outcome.path}") == _message().text.rstrip("\n")
    assert outcome.verify == f"git show origin/ai-git-inbox/example-host-a:{outcome.path}"


def test_given_a_file_past_retention_when_a_send_runs_then_the_tip_drops_it_and_the_parent_keeps_it(
    clone_a, remote
):
    old = _message(body="old", now=NOW - dt.timedelta(days=40))
    _sender(clone_a).send(old, now=NOW - dt.timedelta(days=40))
    outcome = _sender(clone_a, retention_days=30).send(_message(), now=NOW)
    assert outcome.dropped == (old.path,)
    tip_files = git(remote, "ls-tree", "-r", "--name-only", REF).splitlines()
    parent_files = git(remote, "ls-tree", "-r", "--name-only", f"{REF}~1").splitlines()
    assert old.path not in tip_files and old.path in parent_files


def test_given_the_same_id_sent_twice_when_the_second_lands_then_no_second_copy_is_written(
    clone_a, remote
):
    first = _sender(clone_a).send(_message(message_id="fixed-1"))
    second = _sender(clone_a).send(
        _message(message_id="fixed-1", now=NOW + dt.timedelta(minutes=5))
    )
    assert second.sent and second.path == first.path
    assert len(git(remote, "ls-tree", "-r", "--name-only", REF).splitlines()) == 1


def test_given_the_remote_moves_during_a_noop_when_sent_then_it_refetches(clone_a, clone_b, remote):
    message = _message(message_id="fixed-1")
    assert _sender(clone_a).send(message).sent
    calls = 0
    rival = _message(body="rival", now=NOW + dt.timedelta(minutes=1))

    def racing(args, repo, stdin=None, *, timeout_s=None):
        nonlocal calls
        if args[0] == "ls-remote":
            calls += 1
            if calls == 2:
                assert _sender(clone_b).send(rival).sent
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    result = _sender(clone_a, runner=racing).send(message)
    assert result.sent and calls >= 3
    files = git(remote, "ls-tree", "-r", "--name-only", REF).splitlines()
    assert {message.path, rival.path} <= set(files)


@pytest.mark.skipif(os.name == "nt", reason="the send lock is a POSIX flock")
def test_given_a_slow_push_when_another_sender_runs_then_both_messages_land(clone_a, remote):
    """A slow push must not lock out a second writer using the same checkout."""
    entered, release = threading.Event(), threading.Event()
    first = _message(body="first", now=NOW)
    second = _message(body="second", now=NOW + dt.timedelta(minutes=1))
    results = []

    def slow(args, repo, stdin=None, *, timeout_s=None):
        if args[0] == "push" and not entered.is_set():
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test did not release the first push")
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    thread = threading.Thread(
        target=lambda: results.append(_sender(clone_a, runner=slow).send(first))
    )
    thread.start()
    try:
        assert entered.wait(10)
        other = _sender(clone_a, lock_timeout_s=0.1).send(second)
        assert other.sent
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert results and results[0].sent
    files = git(remote, "ls-tree", "-r", "--name-only", REF).splitlines()
    assert {first.path, second.path} <= set(files)


@pytest.mark.skipif(os.name == "nt", reason="the fixture uses a POSIX Git hook")
def test_given_a_refusing_git_pre_push_hook_when_sent_then_the_remote_is_unchanged(clone_a, remote):
    hook = clone_a / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nprintf 'policy refusal\\n' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    outcome = _sender(clone_a).send(_message())

    assert not outcome.sent
    assert "policy refusal" in outcome.reason
    assert not git(remote, "for-each-ref", "--format=%(refname)", REF)


def test_given_a_rival_push_races_the_first_attempt_when_sent_then_it_refetches_and_lands_both(
    clone_a, clone_b, remote
):
    rival = _message(body="rival", now=NOW - dt.timedelta(minutes=1))
    raced = {"done": False}

    def racing(args, repo, stdin=None, *, timeout_s=None):
        if args[0] == "push" and not raced["done"]:
            raced["done"] = True
            assert _sender(clone_b).send(rival).sent
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    outcome = _sender(clone_a, runner=racing).send(_message())
    assert outcome.sent
    files = git(remote, "ls-tree", "-r", "--name-only", REF).splitlines()
    assert {rival.path, outcome.path} <= set(files)


def test_given_the_read_ref_moves_during_push_when_sent_then_it_is_not_overwritten(clone_a):
    assert _sender(clone_a).send(_message()).sent
    other = git(clone_a, "rev-parse", "HEAD")
    read_ref = "refs/ai-git-inbox/example-host-a"

    def racing(args, repo, stdin=None, *, timeout_s=None):
        result = run_git(args, repo, stdin, timeout_s=timeout_s)
        if args[0] == "push" and result.rc == 0:
            git(clone_a, "update-ref", read_ref, other)
        return result

    result = _sender(clone_a, runner=racing).send(
        _message(body="next", now=NOW + dt.timedelta(minutes=1))
    )
    assert result.sent
    assert git(clone_a, "rev-parse", read_ref) == other


def test_given_a_contended_read_ref_update_when_sent_then_the_ref_catches_up(clone_a, remote):
    sender = _sender(clone_a)
    assert sender.send(_message(message_id="seed")).sent
    git(clone_a, "update-ref", "-d", sender.read_ref)
    lock = clone_a / ".git" / f"{sender.read_ref}.lock"
    raced = False

    def racing(args, repo, stdin=None, *, timeout_s=None):
        nonlocal raced
        if args[0] == "update-ref" and args[1] == sender.read_ref and not raced:
            raced = True
            lock.write_text("")
            try:
                result = run_git(args, repo, stdin, timeout_s=timeout_s)
            finally:
                lock.unlink()
            assert result.rc != 0
            return result
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    message = _message(message_id="contended")
    outcome = _sender(clone_a, runner=racing).send(message)
    assert raced and outcome.sent
    assert git(remote, "show", f"{REF}:{outcome.path}") == message.text.rstrip("\n")
    assert git(clone_a, "rev-parse", sender.read_ref) == git(remote, "rev-parse", REF)


def test_given_a_contended_post_push_update_when_sent_then_the_ref_catches_up(clone_a, remote):
    sender = _sender(clone_a)
    assert sender.send(_message(message_id="seed")).sent
    lock = clone_a / ".git" / f"{sender.read_ref}.lock"
    raced = False

    def racing(args, repo, stdin=None, *, timeout_s=None):
        nonlocal raced
        if args[0] == "update-ref" and args[1] == sender.read_ref and not raced:
            raced = True
            lock.write_text("")
            try:
                result = run_git(args, repo, stdin, timeout_s=timeout_s)
            finally:
                lock.unlink()
            assert result.rc != 0
            return result
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    message = _message(message_id="post-push")
    outcome = _sender(clone_a, runner=racing).send(message)
    assert raced and outcome.sent
    assert git(remote, "show", f"{REF}:{outcome.path}") == message.text.rstrip("\n")
    assert git(clone_a, "rev-parse", sender.read_ref) == git(remote, "rev-parse", REF)


def test_read_ref_contention_does_not_spend_single_push_attempt(clone_a, remote):
    sender = _sender(clone_a)
    assert sender.send(_message(message_id="seed")).sent
    git(clone_a, "update-ref", "-d", sender.read_ref)
    lock = clone_a / ".git" / f"{sender.read_ref}.lock"
    updates = pushes = fetches = 0

    def racing(args, repo, stdin=None, *, timeout_s=None):
        nonlocal updates, pushes, fetches
        if args[0] == "push":
            pushes += 1
        if args[0] == "fetch":
            fetches += 1
        if args[0] == "update-ref" and args[1] == sender.read_ref:
            updates += 1
            if updates == 1:
                lock.write_text("")
                try:
                    return run_git(args, repo, stdin, timeout_s=timeout_s)
                finally:
                    lock.unlink()
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    outcome = _sender(clone_a, runner=racing, push_attempts=1).send(
        _message(message_id="single-attempt")
    )
    assert outcome.sent
    assert pushes == 1
    assert fetches == 1
    assert git(remote, "show", f"{REF}:{outcome.path}")


def test_cat_file_timeout_is_not_misclassified_as_remote_tip_race(clone_a, clone_b):
    assert _sender(clone_b).send(_message(message_id="seed")).sent
    fetches = pushes = 0

    def timing_out(args, repo, stdin=None, *, timeout_s=None):
        nonlocal fetches, pushes
        if args[0] == "fetch":
            fetches += 1
        if args[0] == "push":
            pushes += 1
        if args[0] == "cat-file" and args[1] == "-e":
            return GitResult(rc=124, err="git cat-file timed out")
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    outcome = _sender(clone_a, runner=timing_out).send(_message(message_id="timeout"))
    assert not outcome.sent
    assert "timed out" in outcome.reason
    assert pushes == 0
    assert fetches == 2  # Initial attempt and final already-landed check.


def test_missing_fetched_tip_retries_remote_fetch(clone_a, clone_b):
    assert _sender(clone_b).send(_message(message_id="seed")).sent
    fetches = pushes = checks = 0

    def moving(args, repo, stdin=None, *, timeout_s=None):
        nonlocal fetches, pushes, checks
        if args[0] == "fetch":
            fetches += 1
        if args[0] == "push":
            pushes += 1
        if args[0] == "cat-file" and args[1] == "-e":
            checks += 1
            if checks == 1:
                return GitResult(rc=128, err="fatal: Not a valid object name")
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    outcome = _sender(clone_a, runner=moving, push_attempts=1).send(
        _message(message_id="tip-moved")
    )
    assert outcome.sent
    assert fetches == 2
    assert pushes == 1


@pytest.mark.parametrize("failure", ["permission denied", "is at deadbeef but expected cafe"])
def test_post_push_permanent_or_compare_failure_is_not_retried(clone_a, failure):
    sender = _sender(clone_a)
    assert sender.send(_message(message_id="seed")).sent
    calls = 0

    def racing(args, repo, stdin=None, *, timeout_s=None):
        nonlocal calls
        if args[0] == "update-ref" and args[1] == sender.read_ref:
            calls += 1
            return GitResult(rc=1, err=f"fatal: cannot lock ref '{sender.read_ref}': {failure}")
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    outcome = _sender(clone_a, runner=racing).send(_message(message_id="no-point-retrying"))
    assert outcome.sent
    assert calls == 1


REJECTED = GitResult(
    rc=1,
    err=f" ! [rejected]        abc -> {REF} (non-fast-forward)\nerror: failed to push some refs\n",
)


def test_given_every_push_is_rejected_when_the_budget_is_spent_then_it_is_unsent_and_absent(
    clone_a, remote
):
    def rejecting(args, repo, stdin=None, *, timeout_s=None):
        return REJECTED if args[0] == "push" else run_git(args, repo, stdin, timeout_s=timeout_s)

    outcome = _sender(clone_a, runner=rejecting, push_attempts=3).send(_message())
    assert not outcome.sent
    assert outcome.reason.startswith("push-rejected-non-fast-forward after 3 attempts on " + REF)
    assert git(remote, "for-each-ref", REF) == ""


def test_given_a_push_that_landed_but_reported_failure_when_sent_then_it_is_sent_with_that_commit(
    clone_a, remote
):
    def lying(args, repo, stdin=None, *, timeout_s=None):
        result = run_git(args, repo, stdin, timeout_s=timeout_s)
        if args[0] == "push":
            return GitResult(rc=128, err="fatal: the remote end hung up unexpectedly\n")
        return result

    outcome = _sender(clone_a, runner=lying).send(_message())
    assert outcome.sent
    assert outcome.commit == git(remote, "rev-parse", REF)


def test_given_an_unreachable_remote_when_sent_then_it_is_unsent_naming_the_reason(
    tmp_path, clone_a
):
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    outcome = _sender(clone_a).send(_message())
    assert not outcome.sent and outcome.reason.startswith("remote-unreachable")


def _recording(calls: list, inner=run_git):
    def runner(args, repo, stdin=None, **kwargs):
        calls.append((args[0], kwargs))
        return inner(args, repo, stdin, **kwargs)

    return runner


def test_given_a_refusing_hook_when_sent_then_it_is_unsent_with_its_reason_before_any_git_call(
    clone_a, remote
):
    calls, logged, seen = [], [], []

    def refuse(text):
        seen.append(text)
        return "private-record"

    outcome = _sender(clone_a, runner=_recording(calls), refuse=refuse, log=logged.append).send(
        _message(body="secret plan")
    )
    assert not outcome.sent and outcome.reason == "private-record"
    assert calls == [] and "secret plan" in seen[0]
    assert logged == ["send unsent: private-record"]
    assert git(remote, "for-each-ref", REF) == ""


def test_given_a_hook_that_passes_when_sent_then_the_message_lands(clone_a, remote):
    outcome = _sender(clone_a, refuse=lambda _text: None).send(_message())
    assert outcome.sent and git(remote, "rev-parse", REF) == outcome.commit


_POSIX_LOCK = pytest.mark.skipif(
    os.name == "nt", reason="the send lock is a POSIX flock; Windows sends run unlocked"
)


def _hold_lock(repo: Path, name: str):
    import fcntl

    key = hashlib.sha256(f"origin\0{REF}".encode()).hexdigest()
    fd = os.open(repo / ".git" / f"{name}-{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


@_POSIX_LOCK
def test_given_a_populated_inbox_when_sent_then_tree_scan_does_not_hold_the_send_lock(
    clone_a, remote
):
    assert _sender(clone_a).send(_message()).sent
    scanned = []

    def checking(args, repo, stdin=None, *, timeout_s=None):
        if args[0] == "ls-tree" and "-r" in args:
            fd = _hold_lock(clone_a, "example-send")
            os.close(fd)
            scanned.append(True)
        if args[0] == "push":
            fd = _hold_lock(clone_a, "example-send")
            os.close(fd)
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    result = _sender(clone_a, runner=checking, lock_name="example-send").send(
        _message(body="new", now=NOW + dt.timedelta(minutes=1))
    )
    assert scanned and result.sent
    assert git(remote, "show", f"{REF}:{result.path}") == _message(
        body="new", now=NOW + dt.timedelta(minutes=1)
    ).text.rstrip("\n")


@_POSIX_LOCK
def test_given_the_named_lock_held_past_the_wait_bound_when_sent_then_it_is_refused_unsent(
    clone_a, remote
):
    fd = _hold_lock(clone_a, "example-send")
    try:
        held = _sender(clone_a, lock_name="example-send", lock_timeout_s=0.1).send(_message())
        other = _sender(clone_a).send(_message(body="other"))
    finally:
        os.close(fd)
    assert not held.sent and held.reason == f"send-lock-timeout on {REF}"
    assert other.sent


def test_given_a_config_lock_name_when_the_store_builds_its_sender_then_it_locks_that_name(
    tmp_path, clone_a
):
    from ai_git_inbox.config import Config
    from ai_git_inbox.store import GitStore

    assert GitStore(repo=clone_a, config=Config(host="h")).sender.lock_name == "ai-git-inbox-send"
    store = GitStore(repo=clone_a, config=Config(host="h", send_lock_name="example-send"))
    assert store.sender.lock_name == "example-send"


@_POSIX_LOCK
def test_given_a_budget_reader_when_two_sends_run_then_each_reads_its_own_bounds(clone_a, remote):
    from ai_git_inbox.sender import SendBudget

    def rejecting(args, repo, stdin=None, **kwargs):
        return REJECTED if args[0] == "push" else run_git(args, repo, stdin, **kwargs)

    budgets = iter([SendBudget(push_attempts=1), SendBudget(push_attempts=2, lock_timeout_s=0.1)])
    sender = _sender(clone_a, runner=rejecting, push_attempts=6, budget=lambda: next(budgets))
    first = sender.send(_message())
    fd = _hold_lock(clone_a, "ai-git-inbox-send")
    try:
        second = sender.send(_message(body="second"))
    finally:
        os.close(fd)
    assert first.reason.startswith(f"push-rejected-non-fast-forward after 1 attempts on {REF}")
    assert second.reason == f"send-lock-timeout on {REF}"


def test_given_a_push_observer_when_sent_then_the_push_runs_inside_it(clone_a, remote):
    from contextlib import contextmanager

    events = []

    @contextmanager
    def observer(sender, files, commit, parent):
        events.append(("enter", tuple(files), commit, parent))
        yield
        events.append(("exit",))

    def runner(args, repo, stdin=None, **kwargs):
        if args[0] == "push":
            events.append(("push",))
        return run_git(args, repo, stdin, **kwargs)

    message = _message()
    outcome = _sender(clone_a, runner=runner, push_observer=observer).send(message)
    assert outcome.sent
    assert events == [("enter", (message.path,), outcome.commit, ""), ("push",), ("exit",)]


def test_given_a_rival_lands_the_files_during_a_rejection_when_retried_then_it_names_its_commit(
    clone_a, clone_b, remote
):
    path = ".ai-git-inbox/_receipts/2026-01-02/m/example-alpha@example-host-a.read.json"
    raced, logged = {"done": False}, []

    def racing(args, repo, stdin=None, **kwargs):
        if args[0] == "push" and not raced["done"]:
            raced["done"] = True
            assert _sender(clone_b).commit_files({path: "{}\n"}, subject="rival").sent
            assert _sender(clone_b).send(_message(body="after")).sent
        return run_git(args, repo, stdin, **kwargs)

    outcome = _sender(clone_a, runner=racing, log=logged.append).commit_files(
        {path: "{}\n"}, subject="mine"
    )
    landed = git(remote, "log", "-1", "--format=%H", REF, "--", path)
    assert outcome.sent and outcome.path == path
    assert outcome.commit == landed != git(remote, "rev-parse", REF)
    assert any(line.startswith("send: ") and "but already on" in line for line in logged)


def test_given_no_git_timeout_when_sent_then_an_injected_runner_gets_no_timeout_keyword(clone_a):
    def plain(args, repo, stdin=None):
        return run_git(args, repo, stdin)

    assert _sender(clone_a, runner=plain).send(_message()).sent


def test_given_a_git_timeout_when_sent_then_every_call_carries_it(clone_a):
    calls = []
    assert _sender(clone_a, runner=_recording(calls), git_timeout_s=7.0).send(_message()).sent
    assert calls and all(kwargs == {"timeout_s": 7.0} for _verb, kwargs in calls)


def test_given_zero_retention_days_when_a_send_runs_then_every_dated_file_before_now_is_dropped(
    clone_a, remote
):
    old = _message(body="old", now=NOW - dt.timedelta(days=1))
    _sender(clone_a).send(old, now=NOW - dt.timedelta(days=1))
    outcome = _sender(clone_a, retention_days=0).send(_message(), now=NOW)
    assert outcome.dropped == (old.path,)


def test_given_an_oversize_copy_with_the_id_when_a_capped_sender_resends_then_it_is_not_held(
    clone_a, remote
):
    big = _message(body="x" * 50, message_id="fixed-1", max_bytes=100)
    assert _sender(clone_a).send(big).sent
    again = _message(message_id="fixed-1", now=NOW + dt.timedelta(minutes=5))
    uncapped = _sender(clone_a).send(again)
    capped = _sender(clone_a, max_bytes=10).send(again)
    assert uncapped.path == big.path
    assert capped.sent and capped.path == again.path != big.path
    assert len(git(remote, "ls-tree", "-r", "--name-only", REF).splitlines()) == 2


def test_given_a_landed_message_when_its_envelope_is_read_then_it_carries_the_landed_headers(
    tmp_path, clone_a
):
    message = _message(firstmate_lease="epoch-7")
    sender = _sender(clone_a)
    assert sender.landed_envelope(message.path) is None
    assert sender.send(message).sent
    landed = sender.landed_envelope(message.path)
    assert landed is not None and landed.id == message.envelope.id
    assert landed.firstmate_lease == "epoch-7"
    assert sender.landed_envelope(".ai-git-inbox/example-beta/missing.md") is None
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    assert sender.landed_envelope(message.path) is None


def test_given_a_log_prefix_when_a_send_fails_then_every_line_starts_with_it(tmp_path, clone_a):
    git(clone_a, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    logged = []
    _sender(clone_a, log=logged.append, log_prefix="example-inbox send").send(_message())
    assert logged and logged[0].startswith("example-inbox send unsent: remote-unreachable")


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        ("fatal: one\n", "fatal: one"),
        (
            "fatal: 'origin' does not appear to be a git repository\n"
            "fatal: Could not read from remote repository.\n\n"
            "Please make sure you have the correct access rights\n"
            "and the repository exists.\n",
            "fatal: 'origin' does not appear to be a git repository ... "
            "fatal: Could not read from remote repository. ... and the repository exists.",
        ),
        (
            "remote: no gate runs here\nremote: error: cannot lock ref 'refs/heads/x': busy\n"
            "error: failed to push some refs\n",
            "remote: no gate runs here ... remote: error: cannot lock ref 'refs/heads/x': busy"
            " ... error: failed to push some refs",
        ),
        ("notice\nfiller\nlast\n", "notice ... last"),
    ],
)
def test_given_git_stderr_when_its_refusal_reason_is_built_then_a_middle_cause_line_is_kept(
    stderr, reason
):
    assert refusal_reason(GitResult(rc=1, err=stderr)) == reason


def test_given_a_long_cause_when_its_refusal_reason_is_built_then_it_stays_within_the_bound():
    stderr = f"head\nerror: {'x' * 400}\ntail\n"
    reason = refusal_reason(GitResult(rc=1, err=stderr))
    assert len(reason) <= REFUSAL_REASON_MAX and reason.startswith("error: x")
