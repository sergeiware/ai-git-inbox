"""The Claude Code plugin and its one-plugin marketplace."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from git_inbox import cli

ROOT = Path(__file__).resolve().parents[1]


def _json(path: str) -> dict:
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def test_given_the_marketplace_when_read_then_it_lists_the_plugin_at_its_path_and_version():
    marketplace = _json(".claude-plugin/marketplace.json")
    plugin = _json("plugin/.claude-plugin/plugin.json")
    (entry,) = marketplace["plugins"]
    assert (entry["name"], entry["source"]) == (plugin["name"], "./plugin")
    assert entry["version"] == plugin["version"] == __import__("git_inbox").__version__


def test_given_the_hook_when_read_then_it_runs_a_verb_the_cli_has_and_survives_a_missing_cli():
    hooks = _json("plugin/hooks/hooks.json")["hooks"]
    commands = [h["command"] for event in hooks.values() for group in event for h in group["hooks"]]
    assert commands and all("git-inbox notices" in c and c.endswith("|| true") for c in commands)
    assert "notices" in cli.VERBS


def test_given_each_skill_when_read_then_it_names_only_verbs_the_cli_has():
    for skill in (ROOT / "plugin" / "skills").glob("*/SKILL.md"):
        text = skill.read_text(encoding="utf-8")
        assert text.startswith(f"---\nname: {skill.parent.name}\n")
        used = set(re.findall(r"`git-inbox ([a-z][a-z-]*)", text))
        used |= set(re.findall(r"^\s*git-inbox ([a-z][a-z-]*)", text, re.MULTILINE))
        assert used and used <= set(cli.VERBS), (skill, used - set(cli.VERBS))


@pytest.mark.skipif(shutil.which("claude") is None, reason="the claude CLI is not on PATH")
def test_given_the_repo_root_when_claude_validates_it_then_validation_passes():
    result = subprocess.run(
        ["claude", "plugin", "validate", "."], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0 and "Validation passed" in result.stdout
    assert "warning" not in result.stdout.lower()
