"""Gravion v1.1 module entrypoint and typed API adapter for git-inbox."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from git_inbox import __version__

API_VERSION = "1.0.0"


class GitInboxModuleAPI(Protocol):
    api_version: str
    package_version: str

    def status_summary(self) -> dict[str, str]: ...


@dataclass(frozen=True)
class _GitInboxAPIImpl:
    api_version: str = API_VERSION
    package_version: str = __version__

    def status_summary(self) -> dict[str, str]:
        return {
            "name": "git-inbox",
            "version": self.package_version,
            "api_version": self.api_version,
        }


def get_api() -> GitInboxModuleAPI:
    return _GitInboxAPIImpl()


def get_manifest() -> Path:
    packaged = Path(__file__).resolve().parent / "gravion.module.toml"
    if packaged.is_file():
        return packaged
    return Path(__file__).resolve().parents[2] / "gravion.module.toml"
