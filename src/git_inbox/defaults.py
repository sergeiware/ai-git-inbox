"""The package's own port implementations, so it runs with nothing but git installed.

- Host identity: the config's `host` key (or `GIT_INBOX_HOST`).
- Session directory: this session's slug from `GIT_INBOX_SESSION`; registered sessions are the
  files `register` writes under `<state_dir>/sessions/`; a session is live while its registered
  process id runs (a registration with no process id counts as live). With
  `tmux_session_prefixes` set, each tmux session named `<prefix><slug>` is a live, registered
  session too; no tmux, or no tmux server, adds none.
- Delivery: the file-marker layer, one JSON notice per (session, message) under
  `<state_dir>/notices/<slug>/`, which the plugin's hook prints.
- Hold: an allow-list of sender patterns (`*` admits every sender).
- Take evidence: nothing extra to prove.
- Action provider and machine-command handler: none. A send with actions is refused, and a
  machine command is settled once as unsupported.
"""

from __future__ import annotations

import contextlib
import fnmatch
import importlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from git_inbox.address import NAME_RE
from git_inbox.config import Config
from git_inbox.envelope import Envelope
from git_inbox.ports import Notice, Ports

SESSION_ENV = "GIT_INBOX_SESSION"
LAYER_HOOK = "hook"
_SAFE = re.compile(r"[^A-Za-z0-9._:-]")
TMUX_TIMEOUT_S = 5


@dataclass
class ConfigHostIdentity:
    config: Config

    def host(self) -> str | None:
        host = self.config.host
        return host if host and NAME_RE.match(host) else None


def _alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def tmux_slugs(prefixes: Iterable[str], env: Mapping[str, str]) -> list[str]:
    """Slugs of the tmux sessions named `<prefix><slug>`, longest prefix first; [] without tmux."""
    ordered = sorted((p for p in prefixes if p), key=len, reverse=True)
    tmux = shutil.which("tmux") if ordered else None
    if not tmux:
        return []
    run_env = dict(os.environ)
    for key in ("TMUX", "TMUX_TMPDIR"):
        if key in env:
            run_env[key] = env[key]
        else:
            run_env.pop(key, None)
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [tmux, "list-sessions", "-F", "#{session_name}"],
            capture_output=True,
            text=True,
            timeout=TMUX_TIMEOUT_S,
            env=run_env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    slugs: list[str] = []
    for name in proc.stdout.splitlines():
        prefix = next((p for p in ordered if name.startswith(p)), None)
        slug = name[len(prefix) :] if prefix else ""
        if NAME_RE.match(slug) and slug not in slugs:
            slugs.append(slug)
    return slugs


@dataclass
class FileSessionDirectory:
    state_dir: Path
    env: Mapping[str, str]
    tmux_prefixes: tuple[str, ...] = ()

    @property
    def directory(self) -> Path:
        return self.state_dir / "sessions"

    def current(self) -> str | None:
        slug = self.env.get(SESSION_ENV, "")
        return slug if NAME_RE.match(slug) else None

    def _records(self) -> list[dict[str, Any]]:
        records = []
        for path in sorted(self.directory.glob("*.json")):
            with contextlib.suppress(OSError, ValueError):
                record = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(record, dict) and NAME_RE.match(str(record.get("slug", ""))):
                    records.append(record)
        return records

    def _with_tmux(self, slugs: list[str]) -> list[str]:
        return slugs + [s for s in tmux_slugs(self.tmux_prefixes, self.env) if s not in slugs]

    def registered(self) -> Iterable[str]:
        return self._with_tmux([str(r["slug"]) for r in self._records()])

    def live(self) -> Iterable[str] | None:
        return self._with_tmux([str(r["slug"]) for r in self._records() if _alive(r.get("pid"))])

    def register(self, slug: str, *, client: str = "", pid: int | None = None) -> Path:
        if not NAME_RE.match(slug):
            raise ValueError(f"not a session name: {slug!r}")
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{slug}.json"
        record = {"slug": slug, "client": client, "pid": pid}
        path.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
        return path


def notice_dir(state_dir: Path, slug: str) -> Path:
    return state_dir / "notices" / slug


@dataclass
class FileMarkerLayer:
    state_dir: Path
    name: str = LAYER_HOOK

    def deliver(self, notice: Notice) -> str:
        directory = notice_dir(self.state_dir, notice.slug)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{_SAFE.sub('_', notice.message_id)}.json"
        record = {
            "id": notice.message_id,
            "from": notice.sender,
            "re": notice.subject,
            "class": notice.message_class,
            "location": notice.location,
            "at": notice.at,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return "written"


def pending_notices(state_dir: Path, slug: str) -> list[dict[str, Any]]:
    notices = []
    for path in sorted(notice_dir(state_dir, slug).glob("*.json")):
        with contextlib.suppress(OSError, ValueError):
            notices.append(json.loads(path.read_text(encoding="utf-8")))
    return notices


def clear_notice(state_dir: Path, slug: str, message_id: str) -> bool:
    path = notice_dir(state_dir, slug) / f"{_SAFE.sub('_', message_id)}.json"
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


@dataclass
class AllowListHold:
    patterns: tuple[str, ...]

    def held(self, target: str, sender: str) -> bool:
        return not any(fnmatch.fnmatchcase(sender, pattern) for pattern in self.patterns)


class NoTakeEvidence:
    def prove(self, envelope: Envelope, taker: str) -> str:
        return ""


ADAPTER_PORTS = (
    "actions",
    "evidence",
    "commands",
    "hold",
    "sessions",
    "addressees",
    "fetches",
)


def load_adapter(spec: str, config: Config) -> Any:
    """`module:factory` called with the config; an import or call failure names the spec."""
    module_name, _, attr = spec.partition(":")
    if not module_name or not attr:
        raise ValueError(f"adapter {spec!r} is not module:factory")
    factory = getattr(importlib.import_module(module_name), attr)
    return factory(config)


def default_ports(config: Config, env: Mapping[str, str]) -> Ports:
    state = config.state_path
    ports = Ports(
        host=ConfigHostIdentity(config),
        sessions=FileSessionDirectory(state, env, config.tmux_session_prefixes),
        layers=(FileMarkerLayer(state),),
        hold=AllowListHold(config.allow_senders),
        evidence=NoTakeEvidence(),
    )
    for name, spec in config.adapters:
        if name not in ADAPTER_PORTS:
            raise ValueError(f"no port named {name!r}; one of {', '.join(ADAPTER_PORTS)}")
        setattr(ports, name, load_adapter(spec, config))
    return ports
