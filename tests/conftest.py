"""Real git against a local bare remote under `tmp_path`; nothing reaches a network."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Example Tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "Example Tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


#: Variables that point git at a repository, set for a command run by a hook or `rebase --exec`;
#: inherited, they turn every fixture clone into the enclosing checkout and its real remote.
GIT_LOCAL_ENV = subprocess.run(
    ["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True
).stdout.split()


BLOCKED_REMOTE = "/nonexistent/git-inbox-tests-reach-no-real-remote"


def _checkout_origin() -> str:
    """The URL of this checkout's own `origin`, or "" outside a checkout."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV}
    found = subprocess.run(
        ["git", "-C", str(Path(__file__).resolve().parent), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        env=env,
    )
    return found.stdout.strip() if found.returncode == 0 else ""


CHECKOUT_ORIGIN = _checkout_origin()
#: Rewritten to BLOCKED_REMOTE for fetch and push, so a test git call that resolves one fails.
REAL_REMOTES = tuple(url for url in (CHECKOUT_ORIGIN, "https://github.com/") if url)


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch):
    for key in GIT_LOCAL_ENV:
        monkeypatch.delenv(key, raising=False)
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    pairs = [
        (f"url.{BLOCKED_REMOTE}.{kind}", url)
        for url in REAL_REMOTES
        for kind in ("insteadOf", "pushInsteadOf")
    ]
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(pairs)))
    for index, (key, value) in enumerate(pairs):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "README.md").write_text("seed\n")
    git(seed, "add", "README.md")
    git(seed, "commit", "-q", "-m", "seed")
    git(seed, "push", "-q", str(bare), "main")
    return bare


def make_clone(remote: Path, where: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(remote), str(where)], check=True)
    return where


@pytest.fixture
def clone_a(remote: Path, tmp_path: Path) -> Path:
    return make_clone(remote, tmp_path / "a")


@pytest.fixture
def clone_b(remote: Path, tmp_path: Path) -> Path:
    return make_clone(remote, tmp_path / "b")
