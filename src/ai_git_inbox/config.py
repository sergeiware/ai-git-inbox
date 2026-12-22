"""The resolved inbox config: neutral package defaults, one TOML file, then env overrides.

A consumer that keeps its own names (refs, directories, state paths) pins them here, so no
message, receipt or ledger it already has moves. A wrongly typed or non-positive value falls back
to its default rather than raising, so one bad key never stops a watcher.
"""

from __future__ import annotations

import dataclasses
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from platformdirs import user_state_dir

CONFIG_ENV = "AI_GIT_INBOX_CONFIG"
ENV_PREFIX = "AI_GIT_INBOX_"
DEFAULT_CONFIG_NAME = "ai-git-inbox.toml"
POLL_FLOOR_S = 15


@dataclass(frozen=True)
class Layout:
    """Where messages and receipts live inside an inbox ref's tree."""

    inbox_dir: str = ".ai-git-inbox"
    broadcast_dir: str = "_broadcast"
    receipts_dir: str = "_receipts"
    heartbeat_dir: str = "_heartbeat"
    undated_dir: str = "undated"

    @property
    def inbox_parts(self) -> tuple[str, ...]:
        return tuple(self.inbox_dir.split("/"))

    @property
    def receipts_root(self) -> str:
        return f"{self.inbox_dir}/{self.receipts_dir}"

    @property
    def non_message_dirs(self) -> frozenset[str]:
        return frozenset({self.heartbeat_dir, self.receipts_dir})


@dataclass(frozen=True)
class Config:
    host: str = ""
    remote: str = "origin"
    inbox_ref_prefix: str = "refs/heads/ai-git-inbox/"
    read_namespace: str = "refs/ai-git-inbox/"
    inbox_dir: str = ".ai-git-inbox"
    broadcast_dir: str = "_broadcast"
    receipts_dir: str = "_receipts"
    state_dir: str = ""
    people_file: str = "people.toml"
    poll_interval_s: int = 60
    max_bytes: int = 4096
    retention_days: int = 30
    pending_ttl_s: int = 604800
    send_git_timeout_s: int = 120
    #: The bound on each git call a store read makes; 0 uses `send_git_timeout_s`.
    read_git_timeout_s: int = 0
    #: One deadline over every git call of a `status` read, the fetch included; 0: none.
    status_deadline_s: int = 0
    send_lock_timeout_s: int = 20
    send_push_attempts: int = 6
    send_lock_name: str = "ai-git-inbox-send"
    put_timeout_s: int = 300
    receipts: bool = True
    delivery: tuple[str, ...] = ("hook",)
    allow_senders: tuple[str, ...] = ("*",)
    machines: tuple[str, ...] = ()
    commit_subject_prefix: str = "ai-git-inbox"
    #: Put before `receipts: <n>` in a receipt commit's subject; empty writes `receipts: <n>`.
    receipts_subject_prefix: str = ""
    commit_trailers: tuple[str, ...] = ()
    domain: str = "unclassified"
    #: The CLI's output: `ai-git-inbox`, or `git-inbox` for the records, lines and program name of
    #: the CLI this package was extracted from (see docs/user-guide.md § Output dialects).
    cli_dialect: str = "ai-git-inbox"
    #: A wildcard send needs `--broadcast-reason`, one of these; empty means no reason is asked.
    broadcast_reasons: tuple[str, ...] = ()
    broadcast_exempt_re_prefixes: tuple[str, ...] = ()
    broadcast_exempt_senders: tuple[str, ...] = ()
    #: Set, a wildcard send with no reason names this rule (a document) and every listed reason.
    broadcast_rule_doc: str = ""
    #: Put before each config key a send refusal names, as in `[section].broadcast_reasons`.
    config_key_prefix: str = ""
    #: Watcher-loop choices a consumer can pin; each default is the standalone watcher's.
    #: `<remote ref>:<local ref>` pairs fetched beside the inbox refs and read as message tips.
    fetch_also: tuple[str, ...] = ()
    #: Local refs searched for a message by its id beside the fetched inbox refs, never fetched
    #: and never read for receipts; each source is named by the ref's last segment.
    find_also: tuple[str, ...] = ()
    #: When the inbox fetch failed, a lookup by id also reads the remote-tracking copies a plain
    #: `git fetch` keeps under `refs/remotes/<remote>/<inbox ref prefix>` (the `git-inbox` dialect).
    tracking_fallback: bool = False
    #: Read files under a registered session's or the broadcast directory before the rest.
    read_local_first: bool = False
    #: Compact the delivered ledger once it passes this many lines (0: never).
    ledger_compact_above: int = 0
    ledger_compact_keep: int = 5000
    #: A pending target's TTL runs from `first-seen` (its first ledger record) or `sent`.
    pending_clock: str = "first-seen"
    #: The layer list used when `delivery` is refused.
    delivery_default: tuple[str, ...] = ("hook",)
    #: Refuse a `delivery` list naming an unknown layer or a repeat, not only one without the hook.
    delivery_strict: bool = False
    #: `refuse` an over-cap body, or `deliver` it with `oversize_body` recorded.
    oversize: str = "refuse"
    #: Write `held/<id>--<target>.json` and `status.json`; off, the poll report alone carries them.
    write_held: bool = True
    write_status: bool = True
    #: tmux session-name prefixes (`c-`, `cx-r-`): a live tmux session `<prefix><slug>` is a live
    #: session `<slug>` beside the registration files; the longest matching prefix wins.
    tmux_session_prefixes: tuple[str, ...] = ()
    #: `[adapters]`: port name -> `module:factory`, each factory called with this config.
    adapters: tuple[tuple[str, str], ...] = ()

    @property
    def layout(self) -> Layout:
        return Layout(
            inbox_dir=self.inbox_dir,
            broadcast_dir=self.broadcast_dir,
            receipts_dir=self.receipts_dir,
        )

    @property
    def state_path(self) -> Path:
        return Path(self.state_dir) if self.state_dir else Path(user_state_dir("ai-git-inbox"))

    @property
    def read_timeout_s(self) -> float:
        return float(self.read_git_timeout_s or self.send_git_timeout_s)

    @property
    def poll_s(self) -> int:
        return max(self.poll_interval_s, POLL_FLOOR_S)


DEFAULTS = Config()
_FIELDS = {f.name: f for f in dataclasses.fields(Config)}


def _coerce(name: str, value: Any) -> Any:
    """`value` typed like the default of `name`, else the default."""
    default = getattr(DEFAULTS, name)
    if name == "adapters":
        if isinstance(value, dict) and all(isinstance(v, str) for v in value.values()):
            return tuple(sorted((str(k), v) for k, v in value.items()))
        return default
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("1", "true", "yes", "0", "false", "no"):
            return value.lower() in ("1", "true", "yes")
        return default
    if isinstance(default, int):
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            value = int(value)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        return default
    if isinstance(default, tuple):
        if isinstance(value, str):
            value = [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return tuple(value)
        return default
    return value if isinstance(value, str) else default


def config_path(repo: Path, env: Mapping[str, str]) -> Path:
    explicit = env.get(CONFIG_ENV)
    return Path(explicit) if explicit else repo / DEFAULT_CONFIG_NAME


def load(repo: Path, *, env: Mapping[str, str] | None = None, path: Path | None = None) -> Config:
    """The config for `repo`: defaults, the TOML file (absent is fine), then env overrides."""
    env = os.environ if env is None else env
    source = path or config_path(repo, env)
    raw: dict[str, Any] = {}
    try:
        raw = tomllib.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{source}: {exc}") from exc
    values: dict[str, Any] = {}
    for name in _FIELDS:
        if name in raw:
            values[name] = _coerce(name, raw[name])
        env_value = env.get(f"{ENV_PREFIX}{name.upper()}")
        if env_value is not None:
            values[name] = _coerce(name, env_value)
    return dataclasses.replace(DEFAULTS, **values)


class ConfigError(ValueError):
    """The config file exists but cannot be read or parsed. Names the file."""
