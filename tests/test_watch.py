"""The watcher: dedupe, hold, delivery layers, oversize refusal, an unreachable remote, pending
expiry, and the machine-command reservation."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from conftest import git

from git_inbox import defaults
from git_inbox.address import Address
from git_inbox.config import Config
from git_inbox.envelope import build_message
from git_inbox.ports import CommandResult, PortMissing, Ports
from git_inbox.store import GitStore
from git_inbox.watch import Ledger, Watcher

ALPHA = Address("example-alpha", "example-host-a")
HOST_B = "example-host-b"
NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)


def _send(repo: Path, tmp_path: Path, to: str, *, re: str = "hi", body: str = "hello\n", **cfg):
    store = GitStore(
        repo=repo, config=Config(host=ALPHA.machine, state_dir=str(tmp_path / "sa"), **cfg)
    )
    to_addresses = tuple(Address(*part.strip().split("@")) for part in to.split(","))
    message = build_message(sender=ALPHA, to=to_addresses, re=re, body=body, now=NOW)
    assert store.put(message).sent
    return message


def _watcher(
    repo: Path, tmp_path: Path, *, commands=None, sessions=("example-beta",), **cfg
) -> Watcher:
    config = Config(host=HOST_B, state_dir=str(tmp_path / "sb"), **cfg)
    directory = defaults.FileSessionDirectory(config.state_path, {})
    for slug in sessions:
        directory.register(slug)
    ports = Ports(
        sessions=directory,
        layers=(defaults.FileMarkerLayer(config.state_path),),
        hold=defaults.AllowListHold(config.allow_senders),
        commands=commands,
    )
    return Watcher(store=GitStore(repo=repo, config=config), config=config, ports=ports)


def _ledger(watcher: Watcher) -> list[dict]:
    return watcher.ledger.spool.load()


def _notices(watcher: Watcher, slug: str = "example-beta") -> list[dict]:
    return defaults.pending_notices(watcher.state_dir, slug)


def test_given_a_message_for_a_registered_session_when_polled_then_one_notice_is_written(
    clone_a, clone_b, tmp_path
):
    message = _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path)
    report = watcher.poll()
    assert report.delivered == [(message.envelope.id, "example-beta")]
    assert [n["id"] for n in _notices(watcher)] == [message.envelope.id]


def test_given_a_delivered_id_when_the_watcher_restarts_then_it_is_not_notified_again(
    clone_a, clone_b, tmp_path
):
    message = _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    first = _watcher(clone_b, tmp_path)
    first.poll()
    defaults.clear_notice(first.state_dir, "example-beta", message.envelope.id)
    restarted = _watcher(clone_b, tmp_path)
    assert restarted.poll().delivered == []
    assert _notices(restarted) == []


def test_given_a_direct_and_a_broadcast_entry_when_polled_then_each_session_gets_its_class(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}, *@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path, sessions=("example-beta", "example-gamma"))
    watcher.poll()
    assert _notices(watcher)[0]["class"] == "direct"
    assert _notices(watcher, "example-gamma")[0]["class"] == "broadcast"


def test_given_a_received_body_over_the_cap_when_polled_then_it_is_refused_with_no_marker(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}", body="x" * 300)
    watcher = _watcher(clone_b, tmp_path, max_bytes=100)
    watcher.poll()
    assert [r["outcome"] for r in _ledger(watcher)] == ["refused(oversize)"]
    assert _notices(watcher) == []


def test_given_an_unreachable_remote_when_polled_then_status_says_so_and_last_tips_are_read(
    clone_a, clone_b, tmp_path
):
    message = _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    git(clone_b, "fetch", "-q", "origin", "+refs/heads/git-inbox/*:refs/git-inbox/*")
    git(clone_b, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    watcher = _watcher(clone_b, tmp_path)
    report = watcher.poll()
    status = json.loads((watcher.state_dir / "status.json").read_text())
    assert status["remote"].startswith("unreachable (") and report.remote == status["remote"]
    assert [n["id"] for n in _notices(watcher)] == [message.envelope.id]


def test_given_a_delivery_list_without_the_hook_when_polled_then_the_default_list_is_used(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path, delivery=("prompt",))
    report = watcher.poll()
    assert report.delivery_reason == "delivery omits the hook floor"
    assert len(_notices(watcher)) == 1
    assert _ledger(watcher)[-1]["reason"] == "delivery omits the hook floor"


def test_given_a_sender_outside_the_allow_list_when_polled_then_it_is_held_and_not_delivered(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path, allow_senders=("example-trusted@*",))
    watcher.poll()
    assert _notices(watcher) == []
    assert _ledger(watcher)[-1]["outcome"] == "held"
    assert len(list((watcher.state_dir / "held").glob("*.json"))) == 1


def test_given_a_target_with_no_session_when_its_ttl_passes_then_it_goes_pending_then_expired(
    clone_a, clone_b, tmp_path
):
    message = _send(clone_a, tmp_path, f"example-absent@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path, pending_ttl_s=60)
    assert watcher.poll().outcomes == {message.envelope.id: "pending"}
    watcher.now = lambda: dt.datetime.now(dt.UTC) + dt.timedelta(seconds=120)
    assert watcher.poll().outcomes == {message.envelope.id: "expired"}
    assert watcher.poll().outcomes == {}


def test_given_a_watcher_with_no_hold_policy_when_polled_then_it_names_the_missing_port(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path)
    watcher.ports.hold = None
    with pytest.raises(PortMissing, match="HoldPolicy"):
        watcher.poll()
    assert _notices(watcher) == []


def _command(clone_a, tmp_path):
    return _send(
        clone_a, tmp_path, f"*@{HOST_B}", re="session: relaunch", body="relaunch example-beta\n"
    )


class RecordingHandler:
    def __init__(self, watcher_box):
        self.calls = []
        self.watcher_box = watcher_box

    def apply(self, envelope):
        ledger = self.watcher_box["w"].ledger.read()
        self.calls.append(
            (envelope.id, envelope.id in ledger.done_ids, ledger.outcomes.get(envelope.id))
        )
        return CommandResult(outcome="applied", exit_status=0)


def test_given_an_allowed_machine_command_when_polled_then_it_is_reserved_before_the_handler_runs(
    clone_a, clone_b, tmp_path
):
    message = _command(clone_a, tmp_path)
    box = {}
    handler = RecordingHandler(box)
    box["w"] = watcher = _watcher(clone_b, tmp_path, commands=handler)
    watcher.poll()
    watcher.poll()
    assert handler.calls == [(message.envelope.id, True, "session-attempted")]
    assert [r["outcome"] for r in _ledger(watcher)] == ["session-attempted", "session-applied"]
    assert _notices(watcher) == []


def test_given_a_fault_right_after_the_reservation_when_restarted_then_the_handler_never_runs(
    clone_a, clone_b, tmp_path, monkeypatch
):
    message = _command(clone_a, tmp_path)
    box = {}
    handler = RecordingHandler(box)
    real_append = Ledger.append

    def crash_after_reservation(self, records):
        real_append(self, records)
        if records[0]["outcome"] == "session-attempted":
            raise KeyboardInterrupt("injected fault")

    monkeypatch.setattr(Ledger, "append", crash_after_reservation)
    box["w"] = crashed = _watcher(clone_b, tmp_path, commands=handler)
    with pytest.raises(KeyboardInterrupt):
        crashed.poll()
    monkeypatch.setattr(Ledger, "append", real_append)
    box["w"] = restarted = _watcher(clone_b, tmp_path, commands=handler)
    restarted.poll()
    assert message.envelope.id in restarted.ledger.read().done_ids
    assert handler.calls == []


def test_given_only_the_refusing_default_when_polled_and_restarted_then_one_outcome_no_effect(
    clone_a, clone_b, remote, tmp_path
):
    message = _command(clone_a, tmp_path)
    refs_before = git(remote, "for-each-ref")
    first = _watcher(clone_b, tmp_path)
    first.poll()
    first.poll()
    _watcher(clone_b, tmp_path).poll()
    outcomes = [r["outcome"] for r in _ledger(first) if r["id"] == message.envelope.id]
    assert outcomes == ["session-unsupported-machine-command"]
    assert _notices(first) == [] and not (first.state_dir / "held").exists()
    assert git(remote, "for-each-ref") == refs_before


def test_given_a_machine_command_from_a_held_sender_when_polled_then_no_handler_runs(
    clone_a, clone_b, tmp_path
):
    _command(clone_a, tmp_path)
    box = {}
    handler = RecordingHandler(box)
    box["w"] = watcher = _watcher(
        clone_b, tmp_path, commands=handler, allow_senders=("example-trusted@*",)
    )
    watcher.poll()
    assert handler.calls == [] and _ledger(watcher)[-1]["outcome"] == "held"
