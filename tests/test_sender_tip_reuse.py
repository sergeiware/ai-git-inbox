"""The sender reuses only the exact remote tip already retained by its read ref."""

import datetime as dt

from conftest import git

from ai_git_inbox import envelope
from ai_git_inbox.address import Address
from ai_git_inbox.gitrun import run_git
from ai_git_inbox.sender import InboxSender


def test_reuses_current_read_ref_and_fetches_when_remote_advances(clone_a, clone_b, remote):
    sender = Address("example-alpha", "example-host-a")
    receiver = Address("example-beta", "example-host-b")
    now = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)

    def message(identity):
        return envelope.build_message(
            sender=sender, to=(receiver,), re="hi", body=identity, now=now, message_id=identity
        )

    first = InboxSender(repo=clone_a, machine=sender.machine, retention_days=None)
    initial = first.send(message("first"))
    assert initial.sent
    calls = []

    def record(args, repo, stdin=None, **kwargs):
        calls.append(args[0])
        return run_git(args, repo, stdin, **kwargs)

    observer = InboxSender(repo=clone_a, machine=sender.machine, runner=record, retention_days=None)
    cached_message = message("cached")
    cached = observer.send(cached_message)
    assert cached.sent
    assert "fetch" not in calls

    other = InboxSender(repo=clone_b, machine=sender.machine, retention_days=None)
    rival_message = message("rival")
    advanced = other.send(rival_message)
    assert advanced.sent
    calls.clear()
    final_message = message("final")
    final = observer.send(final_message)
    assert final.sent
    assert "fetch" in calls
    paths = set(git(remote, "ls-tree", "-r", "--name-only", observer.ref).splitlines())
    assert {cached_message.path, rival_message.path, final_message.path} <= paths


def test_fetches_when_read_ref_is_a_tag_pointing_at_the_advertised_commit(clone_a):
    sender = Address("example-alpha", "example-host-a")
    receiver = Address("example-beta", "example-host-b")
    now = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)
    first = envelope.build_message(
        sender=sender, to=(receiver,), re="hi", body="first", now=now, message_id="first"
    )
    writer = InboxSender(repo=clone_a, machine=sender.machine, retention_days=None)
    initial = writer.send(first)
    assert initial.sent
    git(clone_a, "tag", "-a", "retained-tag", initial.commit, "-m", "tag")
    git(clone_a, "update-ref", writer.read_ref, git(clone_a, "rev-parse", "retained-tag"))
    calls = []

    def record(args, repo, stdin=None, **kwargs):
        calls.append(args[0])
        return run_git(args, repo, stdin, **kwargs)

    observer = InboxSender(repo=clone_a, machine=sender.machine, runner=record, retention_days=None)
    second = envelope.build_message(
        sender=sender, to=(receiver,), re="hi", body="second", now=now, message_id="second"
    )
    result = observer.send(second)
    assert result.sent
    assert "fetch" in calls


def test_fetches_when_read_ref_changes_before_the_sender_lock(clone_a):
    sender = Address("example-alpha", "example-host-a")
    receiver = Address("example-beta", "example-host-b")
    now = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)

    def message(identity):
        return envelope.build_message(
            sender=sender, to=(receiver,), re="hi", body=identity, now=now, message_id=identity
        )

    writer = InboxSender(repo=clone_a, machine=sender.machine, retention_days=None)
    first = writer.send(message("first"))
    assert first.sent
    second = writer.send(message("second"))
    assert second.sent
    calls = []
    moved = False

    def record(args, repo, stdin=None, **kwargs):
        nonlocal moved
        result = run_git(args, repo, stdin, **kwargs)
        calls.append(args[0])
        if args[0] == "cat-file" and not moved:
            moved = True
            git(repo, "update-ref", writer.read_ref, first.commit)
        return result

    observer = InboxSender(repo=clone_a, machine=sender.machine, runner=record, retention_days=None)
    result = observer.send(message("third"))
    assert moved and result.sent
    assert "fetch" in calls
    assert result.parent == second.commit
