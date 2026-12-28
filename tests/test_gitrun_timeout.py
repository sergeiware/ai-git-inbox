"""The default runner's timeout stops git and every process it started, on every OS."""

from __future__ import annotations

import time
from pathlib import Path

from git_inbox.gitrun import TIMEOUT_RC, run_git


def test_given_a_git_child_outliving_the_timeout_when_the_call_times_out_then_it_is_stopped_too(
    tmp_path: Path,
):
    """A child holding git's output pipes once kept a timed-out call waiting for it to finish
    on Windows, and on every OS it went on running after the call returned."""
    marker = tmp_path / "child-finished"
    alias = f"alias.slow=!sleep 2; touch '{marker.as_posix()}'"

    started = time.monotonic()
    result = run_git(["-c", alias, "slow"], tmp_path, timeout_s=0.5)
    elapsed = time.monotonic() - started
    time.sleep(3)

    assert result.rc == TIMEOUT_RC
    assert elapsed < 2
    assert not marker.exists()
