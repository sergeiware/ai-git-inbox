"""Two clones, one bare remote, the real console entry point: send, watch, read, status."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from conftest import git

HOST_A, HOST_B = "example-host-a", "example-host-b"
INTERVAL_S = 0.5


def _cli(repo: Path, env: dict[str, str], *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "git_inbox", "--repo", str(repo), *argv],
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        check=False,
    )


def _env(tmp_path: Path, host: str, session: str) -> dict[str, str]:
    return {
        "GIT_INBOX_HOST": host,
        "GIT_INBOX_SESSION": session,
        "GIT_INBOX_STATE_DIR": str(tmp_path / f"state-{host}"),
        "GIT_INBOX_MACHINES": f"{HOST_A},{HOST_B}",
    }


def test_given_two_clones_when_a_sends_to_a_session_in_b_then_bs_watch_notifies_it_in_two_polls(
    clone_a, clone_b, tmp_path
):
    env_a, env_b = _env(tmp_path, HOST_A, "example-alpha"), _env(tmp_path, HOST_B, "example-beta")
    assert _cli(clone_b, env_b, "register").returncode == 0
    sent = _cli(
        clone_a,
        env_a,
        "send",
        "--to",
        f"example-beta@{HOST_B}",
        "--re",
        "e2e",
        "--body",
        "ping",
        "--json",
    )
    assert sent.returncode == 0, sent.stderr
    message_id = json.loads(sent.stdout)["id"]

    started = time.monotonic()
    watched = _cli(clone_b, env_b, "watch", "--polls", "2", "--interval", str(INTERVAL_S))
    assert watched.returncode == 0, watched.stderr
    notices = _cli(clone_b, env_b, "notices", "--json")
    assert [n["id"] for n in json.loads(notices.stdout)] == [message_id]
    assert "remote: ok; delivered 1" in watched.stdout
    assert time.monotonic() - started < 2 * INTERVAL_S + 10

    read = _cli(clone_b, env_b, "read", message_id)
    assert read.returncode == 0 and "ping" in read.stdout
    assert json.loads(_cli(clone_b, env_b, "notices", "--json").stdout) == []
    status = _cli(clone_a, env_a, "status", message_id, "--json")
    assert [r["state"] for r in json.loads(status.stdout)["recipients"]] == ["read"]


def test_given_an_unreachable_remote_when_watch_runs_then_it_reports_the_reason_not_no_messages(
    clone_b, tmp_path
):
    git(clone_b, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    watched = _cli(clone_b, _env(tmp_path, HOST_B, "example-beta"), "watch", "--once")
    assert watched.returncode == 0
    assert watched.stdout.startswith("remote: unreachable (")
    assert "no messages" not in watched.stdout
    status = json.loads((tmp_path / f"state-{HOST_B}" / "status.json").read_text())
    assert status["remote"].startswith("unreachable (")
