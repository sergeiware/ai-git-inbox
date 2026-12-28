"""The watcher loop's ledger rules and the choices a consumer can pin in config.

The ledger: a corrupt middle line stops the poll, a torn last line is skipped and cut before
the next append, compaction keeps the fold, and the fold keeps each per-target pair. The
choices: extra fetched refs, local-first reading, the pending clock, a strict delivery list,
held and status records left to the caller, delivering an over-cap body, and the sender a
machine command needs.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from conftest import git

from git_inbox import cli, defaults
from git_inbox.address import Address
from git_inbox.config import Config
from git_inbox.envelope import build_message, is_message_path
from git_inbox.journal import DELIVERED
from git_inbox.ports import CommandResult, Ports
from git_inbox.store import GitStore
from git_inbox.watch import Ledger, LedgerUnreadable, Watcher, delivery_layers

ALPHA = Address("example-alpha", "example-host-a")
HOST_B = "example-host-b"
NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)
MAIN_READ = "refs/git-inbox-read/main"


def _send(repo, tmp_path, to, *, re="hi", body="hello\n", now=NOW, **cfg):
    store = GitStore(
        repo=repo, config=Config(host=ALPHA.machine, state_dir=str(tmp_path / "sa"), **cfg)
    )
    to_addresses = tuple(Address(*part.strip().split("@")) for part in to.split(","))
    message = build_message(sender=ALPHA, to=to_addresses, re=re, body=body, now=now)
    assert store.put(message).sent
    return message


def _on_main(repo: Path, path: str, text: str) -> None:
    """A message file committed to `main`, the way a legacy sender left it in the tree."""
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")
    git(repo, "add", path)
    git(repo, "commit", "-q", "-m", "legacy message")
    git(repo, "push", "-q", "origin", "main")


class _Layer:
    def __init__(self, name: str) -> None:
        self.name, self.notices = name, []

    def deliver(self, notice) -> str:
        self.notices.append(notice)
        return "written"


class _Handler:
    def __init__(self) -> None:
        self.calls = []

    def apply(self, envelope):
        self.calls.append(envelope.id)
        return CommandResult(outcome="applied", exit_status=0)


def _watcher(repo, tmp_path, *, sessions=("example-beta",), layers=None, commands=None, **cfg):
    config = Config(host=HOST_B, state_dir=str(tmp_path / "sb"), **cfg)
    directory = defaults.FileSessionDirectory(config.state_path, {})
    for slug in sessions:
        directory.register(slug)
    ports = Ports(
        sessions=directory,
        layers=layers or (defaults.FileMarkerLayer(config.state_path),),
        hold=defaults.AllowListHold(config.allow_senders),
        commands=commands,
    )
    return Watcher(store=GitStore(repo=repo, config=config), config=config, ports=ports)


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _notices(watcher, slug="example-beta"):
    return defaults.pending_notices(watcher.state_dir, slug)


# The ledger


def test_given_a_corrupt_middle_ledger_line_when_polled_then_the_poll_refuses_and_delivers_nothing(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path)
    watcher.ledger.path.parent.mkdir(parents=True, exist_ok=True)
    watcher.ledger.path.write_text(
        '{"id": "m-1", "outcome": "written"}\nnot json\n{"id": "m-2", "outcome": "written"}\n'
    )
    with pytest.raises(LedgerUnreadable, match="line 2 is not JSON"):
        watcher.poll()
    assert _notices(watcher) == []


def test_given_a_ledger_line_with_no_id_when_read_then_it_refuses_naming_the_line(tmp_path):
    path = tmp_path / DELIVERED
    path.write_text('{"outcome": "written"}\n{"id": "m-2", "outcome": "written"}\n')
    with pytest.raises(LedgerUnreadable, match="line 1 has no id"):
        Ledger(path).read()


def test_given_a_corrupt_ledger_when_the_watch_command_runs_then_it_exits_1_naming_the_line(
    clone_a, clone_b, tmp_path, capsys
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    state = tmp_path / "sb"
    state.mkdir()
    (state / DELIVERED).write_text('{"id": "m-1"}\n{oops\n{"id": "m-2"}\n')
    env = {"GIT_INBOX_HOST": HOST_B, "GIT_INBOX_STATE_DIR": str(state)}
    code = cli.main(["--repo", str(clone_b), "watch", "--once"], env=env)
    assert code == 1
    assert "unreadable (line 2 is not JSON); the watcher stopped" in capsys.readouterr().err


def test_given_a_torn_last_line_when_read_and_appended_then_it_is_skipped_then_cut(tmp_path):
    path = tmp_path / DELIVERED
    path.write_text('{"id": "m-1", "outcome": "written"}\n{"id": "m-2", "outc')
    ledger = Ledger(path)
    assert ledger.read().done_ids == {"m-1"}
    ledger.append([{"id": "m-3", "outcome": "written"}])
    assert [r["id"] for r in _lines(path)] == ["m-1", "m-3"]
    assert ledger.read().done_ids == {"m-1", "m-3"}


def _record(message_id: str, at: dt.datetime, **extra) -> dict:
    return {
        "id": message_id,
        "outcome": "written",
        "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        **extra,
    }


def test_given_a_ledger_past_the_threshold_when_compacted_then_newest_recent_and_unstamped_survive(
    tmp_path,
):
    old = NOW - dt.timedelta(days=60)
    stamped = [_record(f"2026-01-01T0000Z-a-h-{i:04x}", old) for i in range(30)]
    unstamped = [_record("legacy-unstamped", old)]
    recent = [_record("2026-02-01T0000Z-a-h-recent", NOW)]
    repeats = [_record("2026-02-01T0000Z-a-h-rep", NOW + dt.timedelta(seconds=s)) for s in range(4)]
    newest = [_record(f"2026-03-01T0000Z-a-h-{i:04x}", old) for i in range(5)]
    path = tmp_path / DELIVERED
    ledger = Ledger(path)
    ledger.append([*stamped, *unstamped, *recent, *repeats, *newest])
    before = ledger.read()

    assert ledger.compact(above=20, keep=5, retention_days=30, now=NOW)

    kept = [r["id"] for r in _lines(path)]
    assert kept == [
        "legacy-unstamped",
        "2026-02-01T0000Z-a-h-recent",
        "2026-02-01T0000Z-a-h-rep",
        "2026-02-01T0000Z-a-h-rep",
        *(r["id"] for r in newest),
    ]
    after = ledger.read()
    assert (after.done_ids, after.first_at) == (
        before.done_ids - {r["id"] for r in stamped},
        {k: v for k, v in before.first_at.items() if k not in {r["id"] for r in stamped}},
    )
    assert not ledger.compact(above=20, keep=5, retention_days=30, now=NOW)


def test_given_compaction_configured_when_polled_then_the_ledger_is_compacted(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path, ledger_compact_above=3, ledger_compact_keep=1)
    old = (NOW - dt.timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    watcher.ledger.append(
        [{"id": f"2026-01-01T0000Z-a-h-{i}", "outcome": "written", "at": old} for i in range(5)]
    )
    watcher.poll()
    assert [r["outcome"] for r in _lines(watcher.ledger.path)] == ["written"]
    assert len(_notices(watcher)) == 1


def test_given_per_target_records_when_folded_then_each_pair_is_kept_apart(tmp_path):
    ledger = Ledger(tmp_path / DELIVERED, read_via="read")
    ledger.append(
        [
            {
                "id": "m",
                "outcome": "written",
                "targets": ["a"],
                "held": ["b"],
                "blob": "b1",
                "source": "s",
                "path": "p",
                "pending": ["c"],
            },
            {
                "id": "m",
                "outcome": "written",
                "targets": ["a", "b"],
                "expired": ["c"],
                "blob": "b1",
            },
            {"id": "m", "slug": "a", "outcome": "delivered", "via": "read"},
            {"id": "m", "slug": "b", "outcome": "expired-unclaimed"},
            {"id": "n", "outcome": "launch-attempted"},
            {"id": "p", "outcome": "written", "targets": ["a"], "partial": True},
        ]
    )
    view = ledger.read()
    assert view.written_pairs == {("m", "a"), ("m", "b"), ("p", "a")}
    assert view.rewritten == {("m", "a")}
    assert view.held == set()
    assert view.claimed == view.read_claims == {("m", "a")}
    assert view.expired_unclaimed == {("m", "b")}
    assert view.expired_targets == {("m", "c")}
    assert view.launch_attempted == {"n"}
    assert view.done_ids == {"m"} and view.done_blobs == {"b1"}
    assert view.files == {"m": ("s", "p", "b1")}
    assert view.written_ids == {"m", "p"} and view.lines == 6
    assert view.outcomes["m"] == "written"


# The choices


def test_given_fetch_also_main_when_polled_then_a_message_in_mains_tree_is_delivered(
    clone_a, clone_b, tmp_path
):
    path = ".git-inbox/example-beta/2026-12-12T083005Z-from-example-alpha.md"
    text = f"FROM: {ALPHA}\nTO: example-beta@{HOST_B}\nRE: legacy\nID: legacy-1\n\nhello\n"
    _on_main(clone_a, path, text)

    assert _watcher(clone_b, tmp_path / "plain").poll().delivered == []
    watcher = _watcher(clone_b, tmp_path, fetch_also=(f"refs/heads/main:{MAIN_READ}",))
    assert watcher.poll().delivered == [("legacy-1", "example-beta")]
    assert _notices(watcher)[0]["location"] == f"main:{path}"


def test_given_read_local_first_when_polled_then_this_machines_mail_is_read_before_older_mail(
    clone_a, clone_b, tmp_path
):
    older = _send(clone_a, tmp_path, f"example-absent@{HOST_B}", now=NOW - dt.timedelta(hours=1))
    newer = _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    ids = (older.envelope.id, newer.envelope.id)

    assert tuple(_watcher(clone_b, tmp_path / "plain").poll().outcomes) == ids
    watcher = _watcher(clone_b, tmp_path, read_local_first=True)
    assert tuple(watcher.poll().outcomes) == ids[::-1]


def test_given_pending_clock_sent_when_a_target_is_absent_past_the_ttl_then_it_expires_at_once(
    clone_a, clone_b, tmp_path
):
    message = _send(clone_a, tmp_path, f"example-absent@{HOST_B}", now=NOW - dt.timedelta(days=8))
    plain = _watcher(clone_b, tmp_path / "plain")
    assert plain.poll().outcomes == {message.envelope.id: "pending"}
    watcher = _watcher(clone_b, tmp_path, pending_clock="sent")
    assert watcher.poll().outcomes == {message.envelope.id: "expired"}


@pytest.mark.parametrize(
    ("configured", "reason"),
    [
        (("hook", "pigeon"), "delivery names unknown layer(s) ['pigeon']"),
        (("hook", "prompt", "hook"), "delivery lists a layer twice"),
        (("prompt",), "delivery omits the hook floor"),
    ],
)
def test_given_a_strict_delivery_list_when_it_is_refused_then_the_default_list_runs_with_a_reason(
    configured, reason
):
    available = {"hook": _Layer("hook"), "prompt": _Layer("prompt")}
    layers, got = delivery_layers(configured, available, default=("hook", "prompt"), strict=True)
    assert ([layer.name for layer in layers], got) == (["hook", "prompt"], reason)


def test_given_an_unknown_layer_when_not_strict_then_it_is_skipped_with_no_reason():
    layers, reason = delivery_layers(("hook", "pigeon"), {"hook": _Layer("hook")})
    assert ([layer.name for layer in layers], reason) == (["hook"], "")


def test_given_a_strict_config_when_polled_then_the_poll_uses_the_configured_default(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    hook, prompt = _Layer("hook"), _Layer("prompt")
    watcher = _watcher(
        clone_b,
        tmp_path,
        layers=(hook, prompt),
        delivery=("hook", "pigeon"),
        delivery_default=("hook", "prompt"),
        delivery_strict=True,
    )
    report = watcher.poll()
    assert report.delivery_reason == "delivery names unknown layer(s) ['pigeon']"
    assert (len(hook.notices), len(prompt.notices)) == (1, 1)


def test_given_write_held_off_when_a_sender_is_held_then_only_the_report_carries_the_record(
    clone_a, clone_b, tmp_path
):
    message = _send(clone_a, tmp_path, f"example-beta@{HOST_B}", re="note")
    watcher = _watcher(clone_b, tmp_path, allow_senders=("example-trusted@*",), write_held=False)
    report = watcher.poll()
    assert not (watcher.state_dir / "held").exists()
    (held,) = report.held
    assert {k: held[k] for k in ("id", "target", "from", "subject", "reason")} == {
        "id": message.envelope.id,
        "target": "example-beta",
        "from": str(ALPHA),
        "subject": "note",
        "reason": "sender not admitted by the hold policy",
    }
    assert _lines(watcher.ledger.path)[-1]["outcome"] == "held"


def test_given_write_status_off_when_polled_then_no_status_file_and_the_record_is_returned(
    clone_a, clone_b, tmp_path
):
    _send(clone_a, tmp_path, f"example-beta@{HOST_B}")
    watcher = _watcher(clone_b, tmp_path, write_status=False)
    report = watcher.poll()
    assert not (watcher.state_dir / "status.json").exists()
    status = watcher.status(report)
    assert (status["remote"], status["delivered"], status["host"]) == ("ok", 1, HOST_B)


def test_given_oversize_deliver_when_a_body_is_over_the_cap_then_it_is_delivered_and_marked(
    clone_a, clone_b, tmp_path
):
    message = _send(clone_a, tmp_path, f"example-beta@{HOST_B}", body="x" * 300)
    watcher = _watcher(clone_b, tmp_path, max_bytes=100, oversize="deliver")
    watcher.poll()
    assert [n["id"] for n in _notices(watcher)] == [message.envelope.id]
    (record,) = _lines(watcher.ledger.path)
    assert (record["outcome"], record["oversize_body"]) == ("written", True)


def test_given_a_machine_command_with_no_sender_when_every_sender_is_admitted_then_it_is_refused(
    clone_a, clone_b, tmp_path
):
    path = ".git-inbox/_broadcast/2026-12-12T083005Z-from-unknown.md"
    _on_main(clone_a, path, f"TO: *@{HOST_B}\nRE: session: relaunch\nID: cmd-1\n\nrelaunch x\n")
    handler = _Handler()
    watcher = _watcher(
        clone_b, tmp_path, commands=handler, fetch_also=(f"refs/heads/main:{MAIN_READ}",)
    )
    assert watcher.poll().outcomes == {"cmd-1": "session-refused"}
    watcher.poll()
    assert handler.calls == []
    assert [r["outcome"] for r in _lines(watcher.ledger.path)] == ["session-refused"]


@pytest.mark.parametrize(
    ("path", "message"),
    [
        (".git-inbox/a/2026-12-12T083005Z-from-w.md", True),
        (".git-inbox/_broadcast/2026-12-12T083005Z-from-w.md", True),
        (".git-inbox/2026-12-12T0830Z-legacy.md", True),
        (".git-inbox/README.md", False),
        (".git-inbox/a/README.md", False),
        (".git-inbox/_heartbeat/h.md", False),
        (".git-inbox/_receipts/2026-12-12/m/example-beta@example-host-b.read.md", False),
        (".git-inbox/a/notes.txt", False),
        (".git-inbox", False),
        ("other/.git-inbox/a/x.md", False),
        ("x.md", False),
    ],
)
def test_given_a_tree_path_when_classified_then_only_inbox_message_files_are_messages(
    path, message
):
    assert is_message_path(path) is message


def test_given_another_holder_of_the_ledger_lock_when_appending_then_it_waits_for_the_release(
    tmp_path,
):
    import threading
    import time

    from git_inbox.journal import Spool

    path = tmp_path / DELIVERED
    held, released = threading.Event(), []

    def hold():
        with Spool(path).locked():
            held.set()
            time.sleep(0.3)
            released.append(time.monotonic())

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait()
    Ledger(path).append([{"id": "m-1", "outcome": "written"}])
    holder.join()
    assert released and time.monotonic() >= released[0]
    assert Ledger(path).read().done_ids == {"m-1"}


def test_given_the_ledger_lock_held_past_the_wait_when_locking_then_it_refuses(tmp_path):
    from git_inbox.journal import LockBusy, Spool

    path = tmp_path / DELIVERED
    with (
        Spool(path).locked(holder="other-watcher"),
        pytest.raises(LockBusy, match="held by pid=.* caller=other-watcher after 0.1s"),
        Ledger(path).locked(wait_s=0.1),
    ):
        pass
