"""The package stands alone: no module imports the host harness it was extracted from."""

from __future__ import annotations

import ast
import importlib
import pkgutil
import sys
from pathlib import Path

import git_inbox

SRC = Path(git_inbox.__file__).resolve().parent
FORBIDDEN = "ai_harness"


def _imported_names(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_given_every_package_module_when_its_imports_are_read_then_none_names_the_host_harness():
    offenders = {
        str(path.relative_to(SRC)): sorted(
            n for n in _imported_names(path) if n.split(".")[0] == FORBIDDEN
        )
        for path in SRC.rglob("*.py")
    }
    assert {k: v for k, v in offenders.items() if v} == {}


def test_given_the_package_when_every_module_is_imported_then_the_host_harness_is_not_loaded():
    sys.modules.pop(FORBIDDEN, None)
    for module in pkgutil.walk_packages([str(SRC)], prefix="git_inbox."):
        if module.name != "git_inbox.__main__":
            importlib.import_module(module.name)
    assert FORBIDDEN not in sys.modules
