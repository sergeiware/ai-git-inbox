"""The git store passes the store conformance suite, writes what the sender writes, and the core
send path refuses, queues and confirms through whatever store the rung resolves to."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest
from conftest import git, make_clone

from git_inbox import receipts as rc
from git_inbox.address import Address
from git_inbox.config import Config
from git_inbox.core import Core
from git_inbox.envelope import SendRefused, build_message
from git_inbox.gitrun import GitResult, run_git
from git_inbox.ports import (
    STATE_QUEUED,
    STATE_SENT,
    STATE_UNSENT,
    Capabilities,
    PutOutcome,
    StoreReadError,
)
from git_inbox.sender import InboxSender
from git_inbox.store import GitStore
from git_inbox.testing.conformance import StoreConformance, StorePair

ALPHA = Address("example-alpha", "example-host-a")
BETA = Address("example-beta", "example-host-b")


def _store(repo: Path, host: str, state: Path) -> GitStore:
    return GitStore(repo=repo, config=Config(host=host, state_dir=str(state)))


class TestGitStoreConformance(StoreConformance):
    def make_pair(self, tmp_path: Path) -> StorePair:
        remote = tmp_path / "remote.git"
        git(tmp_path, "init", "-q", "--bare", str(remote))
        a = make_clone(remote, tmp_path / "a")
        b = make_clone(remote, tmp_path / "b")
        return StorePair(
            sender_store=_store(a, ALPHA.machine, tmp_path / "state-a"),
            recipient_store=_store(b, BETA.machine, tmp_path / "state-b"),
            sender=ALPHA,
            recipient=BETA,
        )


NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)


def test_given_the_same_input_when_put_through_the_store_then_the_ref_holds_the_senders_bytes(
    remote, clone_a, clone_b, tmp_path
):
    message = build_message(sender=ALPHA, to=(BETA,), re="same", body="same bytes\n", now=NOW)
    direct = InboxSender(repo=clone_b, machine="example-host-z", ref_prefix="refs/heads/direct/")
    direct_outcome = direct.send(message, now=NOW)
    stored = _store(clone_a, ALPHA.machine, tmp_path / "s").put(message)
    via_store = git(remote, "show", f"refs/heads/git-inbox/{ALPHA.machine}:{stored.location}")
    via_sender = git(remote, "show", f"refs/heads/direct/example-host-z:{direct_outcome.path}")
    assert (stored.location, via_store) == (direct_outcome.path, via_sender)


def test_given_a_receipt_when_put_through_the_store_then_it_is_the_receipt_writers_bytes(
    remote, clone_b, tmp_path
):
    store = _store(clone_b, BETA.machine, tmp_path / "s")
    message_id = f"{NOW.strftime('%Y-%m-%dT%H%MZ')}-example-alpha-example-host-a-abcd"
    outcome = store.put_receipt(message_id, str(BETA), "read", {"evidence": {"via": "read"}})
    stored = git(remote, "show", f"refs/heads/git-inbox/{BETA.machine}:{outcome.location}")
    record = rc.parse(stored + "\n")
    assert outcome.location == rc.receipt_path(message_id, str(BETA), "read")
    assert stored + "\n" == rc.render(
        rc.build(
            message_id=message_id,
            recipient=str(BETA),
            event="read",
            at=record.at,
            evidence={"via": "read"},
        )
    )


@dataclasses.dataclass
class FakeStore:
    name: str = "fake"
    limit: int = 4096
    behaviour: str = "sent"
    puts: int = 0

    def put(self, message):
        self.puts += 1
        if self.behaviour == "raise":
            raise ConnectionError("store went away")
        if self.behaviour == "hang":
            import time

            time.sleep(5)
        state = STATE_SENT if self.behaviour == "sent" else STATE_UNSENT
        return PutOutcome(state=state, id=message.envelope.id, confirmation="c1", reason="no")

    def capabilities(self):
        return Capabilities(max_body_bytes=self.limit)


def _message(body: str = "hello\n"):
    return build_message(sender=ALPHA, to=(BETA,), re="hi", body=body, now=NOW)


def _queued_ids(state: Path) -> list[str]:
    path = state / "send-pending.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["id"] for line in path.read_text().splitlines() if line]


def test_given_a_body_over_the_stores_limit_when_sent_then_it_is_refused_naming_sizes_and_store(
    tmp_path,
):
    store = FakeStore(limit=4)
    core = Core(stores={"git": store}, state_dir=tmp_path)
    with pytest.raises(SendRefused) as raised:
        core.send(_message("hello\n"))
    assert raised.value.reason == "oversize-for-store"
    assert "6 bytes" in str(raised.value) and "at most 4" in str(raised.value)
    assert "'fake'" in str(raised.value)
    assert store.puts == 0 and _queued_ids(tmp_path) == []


def test_given_a_rung_with_no_store_when_sent_then_it_is_refused_naming_the_rung_before_any_write(
    tmp_path,
):
    store = FakeStore()
    core = Core(stores={"git": store}, state_dir=tmp_path, resolve=lambda _m: "relay")
    with pytest.raises(SendRefused) as raised:
        core.send(_message())
    assert raised.value.reason == "no-store-for-rung" and "'relay'" in str(raised.value)
    assert store.puts == 0 and _queued_ids(tmp_path) == []


@pytest.mark.parametrize("behaviour", ["raise", "unconfirmed", "hang"])
def test_given_a_put_that_fails_when_the_journal_holds_it_then_it_is_queued_never_sent(
    tmp_path, behaviour
):
    core = Core(
        stores={"git": FakeStore(behaviour=behaviour)}, state_dir=tmp_path, put_timeout_s=0.2
    )
    result = core.send(_message())
    assert result.state == STATE_QUEUED
    assert _queued_ids(tmp_path) == [result.message_id or _message().envelope.id]


def test_given_a_put_that_raises_when_the_journal_cannot_hold_it_then_it_is_unsent(tmp_path):
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("a file where the state dir should be\n")
    core = Core(stores={"git": FakeStore(behaviour="raise")}, state_dir=blocked)
    result = core.send(_message())
    assert result.state == STATE_UNSENT and "ConnectionError" in result.reason


def test_given_a_confirmed_put_when_sent_then_it_is_sent_and_leaves_the_journal(tmp_path):
    result = Core(stores={"git": FakeStore()}, state_dir=tmp_path).send(_message())
    assert result.state == STATE_SENT and _queued_ids(tmp_path) == []


def test_given_a_queued_send_when_the_drain_runs_against_a_working_store_then_it_lands(
    tmp_path, clone_a, remote
):
    broken = Core(stores={"git": FakeStore(behaviour="raise")}, state_dir=tmp_path / "s")
    message = _message()
    assert broken.send(message).state == STATE_QUEUED
    working = Core(
        stores={"git": _store(clone_a, ALPHA.machine, tmp_path / "s")}, state_dir=tmp_path / "s"
    )
    assert [r.state for r in working.drain()] == [STATE_SENT]
    assert _queued_ids(tmp_path / "s") == []
    assert message.path in git(
        remote, "ls-tree", "-r", "--name-only", "refs/heads/git-inbox/example-host-a"
    )


def _receipt_store(clone_b, tmp_path, runner):
    store = GitStore(
        repo=clone_b, config=Config(host=BETA.machine, state_dir=str(tmp_path / "s")), runner=runner
    )
    message_id = f"{NOW.strftime('%Y-%m-%dT%H%MZ')}-example-alpha-example-host-a-abcd"
    assert store.put_receipt(message_id, str(BETA), "read", {}).written
    return store, message_id


def test_given_receipts_with_at_signs_in_their_names_when_read_then_no_rev_path_names_one(
    clone_b, tmp_path
):
    calls = []

    def recording(args, repo, stdin=None, *, timeout_s=None):
        calls.append(args)
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    store, message_id = _receipt_store(clone_b, tmp_path, recording)
    calls.clear()
    assert [f.record.event for f in store.receipts(message_id)] == ["read"]
    assert not [a for args in calls for a in args if ":" in a and "@" in a.partition(":")[2]]


def test_given_a_failing_listing_when_receipts_are_read_then_it_raises_not_returns_none(
    clone_b, tmp_path
):
    def failing_ls_tree(args, repo, stdin=None, *, timeout_s=None):
        if args[0] == "ls-tree":
            return GitResult(rc=128, err="fatal: bad object\n")
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    store, message_id = _receipt_store(clone_b, tmp_path, failing_ls_tree)
    with pytest.raises(StoreReadError, match="ls-tree"):
        store.receipts(message_id)


def test_given_many_blobs_when_read_in_batches_then_one_git_call_reads_each_batch(clone_a):
    blobs = [
        git(clone_a, "hash-object", "-w", str(path))
        for path in _files(clone_a, {"one.md": "one\n", "two.md": "two\r\n", "three.md": "three"})
    ]
    calls = []

    def counting(args, repo, stdin=None, *, timeout_s=None):
        calls.append(args)
        return run_git(args, repo, stdin, timeout_s=timeout_s)

    store = GitStore(repo=clone_a, config=Config(), runner=counting)
    texts = store.blob_texts([*blobs, "0" * 40, blobs[0]], per_call=2)
    assert texts == {blobs[0]: "one\n", blobs[1]: "two\n", blobs[2]: "three\n"}
    assert calls == [["cat-file", "--batch"]] * 2


def _files(where: Path, contents: dict[str, str]) -> list[Path]:
    paths = []
    for name, text in contents.items():
        (where / name).write_bytes(text.encode("utf-8"))
        paths.append(where / name)
    return paths
