"""The message file: header parse and format, the message id, the secret-shape refusal, recipient
matching, and the paths a message and its receipts live at.

A file is a header of known `KEY: value` lines, a blank line, then an opaque body. The header ends
at the first blank line. An unknown key on a header line is refused, so an old reader never
misreads a newer file. A file with no header is read through the legacy forms: `FROM: slug
(machine)` and, with no `TO:` line, the recipient directory it sits in.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from git_inbox.address import (
    NAME,
    NAME_RE,
    WILDCARD,
    Address,
    AddressError,
    format_addresses,
    parse_address,
    parse_addresses,
)
from git_inbox.approval_proof import missing_approval_proof
from git_inbox.config import Layout

DEFAULT_LAYOUT = Layout()
DEFAULT_MAX_BYTES = 4096

_LEGACY_ADDRESS_RE = re.compile(rf"^({NAME})\s*\(([^)]*)\)")
_HEADER_LINE_RE = re.compile(r"^([A-Z][A-Z-]*):[ \t]?(.*)$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
HEADER_KEYS = (
    "FROM",
    "TO",
    "SENT",
    "RE",
    "ID",
    "ACTIONS",
    "ACTIONS-NOTE",
    "FORWARDED-FOR",
    "FIRSTMATE-LEASE",
)
_ACTION_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")
_ACTION_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ACTIONS_NOTE_ASSIGNED_ALLOWED = "assigned-allowed"

ADDRESSING_HEADER = "header"
ADDRESSING_LEGACY_HEADER = "legacy-header"
ADDRESSING_LEGACY_DIRECTORY = "legacy-directory"

CLASS_DIRECT = "direct"
CLASS_BROADCAST = "broadcast"

#: `SENT:` and `ID:` stamp, and the filename stamp, which carries seconds so two sends in one
#: minute from one session cannot share a path.
SENT_FORMAT = "%Y-%m-%dT%H%MZ"
FILENAME_STAMP_FORMAT = "%Y-%m-%dT%H%M%SZ"
_FILENAME_STAMP_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2})(\d{2})(\d{2})?Z")
NON_MESSAGE_NAMES = frozenset({"README.md"})


class EnvelopeError(ValueError):
    """A file the parser refuses. `reason` is `unaddressed`, `oversize` or `malformed:<why>`."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


class SendRefused(ValueError):
    """A send refused before any write. `reason` is a class name, never the matched text."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


@dataclass(frozen=True)
class Action:
    """One `ACTIONS:` entry: a task id and the repo whose task store owns it."""

    id: str
    repo: str

    def __str__(self) -> str:
        return f"{self.id}@{self.repo}"


def parse_action(entry: str) -> Action:
    display_id, at_sign, repo = entry.strip().rpartition("@")
    if not (at_sign and _ACTION_ID_RE.match(display_id) and _ACTION_REPO_RE.match(repo)):
        raise EnvelopeError("malformed:actions", f"{entry.strip()!r} is not <task-id>@<repo>")
    return Action(id=display_id, repo=repo)


def parse_actions(value: str) -> tuple[Action, ...]:
    return tuple(parse_action(entry) for entry in value.split(",") if entry.strip())


@dataclass(frozen=True)
class Envelope:
    """One parsed message. `id` is the header's `ID:`, else `<source>:<path>` (stable per file)."""

    from_: Address | None
    to: tuple[Address, ...]
    sent: str
    re: str
    id: str
    body: str
    path: str = ""
    source: str = ""
    addressing: str = ADDRESSING_HEADER
    actions: tuple[Action, ...] = ()
    actions_note: str = ""
    forwarded_for: str = ""
    firstmate_lease: str = ""
    launch_event: object | None = None


def _legacy_address(value: str) -> Address | None:
    """`slug (machine[, prose])` -> `slug@machine`; a non-machine parenthetical -> `slug@*`."""
    match = _LEGACY_ADDRESS_RE.match(value.strip())
    if match is None:
        return None
    machine = match.group(2).split(",")[0].strip()
    return Address(slug=match.group(1), machine=machine if NAME_RE.match(machine) else WILDCARD)


def recipient_directory(path: str, layout: Layout = DEFAULT_LAYOUT) -> str | None:
    """The slug of `<inbox_dir>/<slug>/<file>`, or None (broadcast dir, top level, other)."""
    parts = Path(path).parts
    head = layout.inbox_parts
    if len(parts) != len(head) + 2 or tuple(parts[: len(head)]) != head:
        return None
    directory = parts[len(head)]
    return directory if NAME_RE.match(directory) else None


def is_message_path(path: str, layout: Layout = DEFAULT_LAYOUT) -> bool:
    """A `.md` under the inbox directory that is neither a README, heartbeat state nor a receipt."""
    parts = path.split("/")
    head = layout.inbox_parts
    if len(parts) <= len(head) or tuple(parts[: len(head)]) != head:
        return False
    if parts[-1] in NON_MESSAGE_NAMES or not parts[-1].endswith(".md"):
        return False
    return not any(part in layout.non_message_dirs for part in parts[len(head) : -1])


def _split_header(text: str) -> tuple[dict[str, str], str]:
    lines = text.split("\n")
    first = _HEADER_LINE_RE.match(lines[0].rstrip("\r")) if lines else None
    if first is None or first.group(1) not in HEADER_KEYS:
        return {}, text
    header: dict[str, str] = {}
    for number, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r")
        if not line.strip():
            return header, "\n".join(lines[number:])
        match = _HEADER_LINE_RE.match(line)
        if match is None or match.group(1) not in HEADER_KEYS:
            raise EnvelopeError("malformed:header-line", f"line {number} is not a known header key")
        if match.group(1) in header:
            raise EnvelopeError(
                "malformed:duplicate-header", f"{match.group(1)} repeated at line {number}"
            )
        header[match.group(1)] = match.group(2).strip()
    return header, ""


def _parse_from(value: str) -> Address:
    legacy = _legacy_address(value)
    if legacy is not None:
        return legacy
    try:
        address = parse_address(value)
    except AddressError as exc:
        raise EnvelopeError("malformed:from", str(exc)) from exc
    if WILDCARD in (address.slug, address.machine):
        raise EnvelopeError(
            "malformed:from", f"a sender must be one session on one machine: {value!r}"
        )
    return address


def parse_envelope(
    text: str,
    *,
    path: str,
    source: str,
    max_bytes: int | None = DEFAULT_MAX_BYTES,
    layout: Layout = DEFAULT_LAYOUT,
) -> Envelope:
    """Parse one message file, new or legacy header. `max_bytes=None` disables the body cap."""
    header, body = _split_header(text)
    size = len(body.encode("utf-8"))
    if max_bytes is not None and size > max_bytes:
        raise EnvelopeError("oversize", f"body is {size} bytes, max_bytes is {max_bytes}")

    addressing = ADDRESSING_HEADER
    to_value = header.get("TO", "")
    if to_value:
        legacy = _legacy_address(to_value)
        if legacy is not None:
            to: tuple[Address, ...] = (legacy,)
            addressing = ADDRESSING_LEGACY_HEADER
        else:
            try:
                to = parse_addresses(to_value)
            except AddressError as exc:
                raise EnvelopeError("malformed:to", str(exc)) from exc
    else:
        directory = recipient_directory(path, layout)
        if directory is None:
            raise EnvelopeError("unaddressed", f"{path} has no TO: line and no recipient directory")
        to = (Address(slug=directory, machine=WILDCARD),)
        addressing = ADDRESSING_LEGACY_DIRECTORY

    from_value = header.get("FROM", "")
    sender = _parse_from(from_value) if from_value else None
    if (
        sender is not None
        and addressing == ADDRESSING_HEADER
        and _LEGACY_ADDRESS_RE.match(from_value)
    ):
        addressing = ADDRESSING_LEGACY_HEADER

    message_id = header.get("ID", "")
    if message_id and not ID_RE.match(message_id):
        raise EnvelopeError(
            "malformed:id", f"ID {message_id!r} carries a character outside [A-Za-z0-9._:-]"
        )
    launch_event = None
    try:
        carrier = json.loads(body)
    except ValueError:
        carrier = None
    if isinstance(carrier, dict) and "launch_event" in carrier:
        launch_event = carrier["launch_event"] or {}
    return Envelope(
        from_=sender,
        to=to,
        sent=header.get("SENT", ""),
        re=header.get("RE", ""),
        id=message_id or f"{source}:{path}",
        body=body,
        path=path,
        source=source,
        addressing=addressing,
        actions=parse_actions(header.get("ACTIONS", "")),
        actions_note=header.get("ACTIONS-NOTE", ""),
        forwarded_for=header.get("FORWARDED-FOR", ""),
        firstmate_lease=header.get("FIRSTMATE-LEASE", ""),
        launch_event=launch_event,
    )


def format_envelope(envelope: Envelope) -> str:
    """The canonical file text. The only form a sender writes."""
    if envelope.from_ is None:
        raise EnvelopeError("malformed:from", "a sent message must name its sender")
    lines = [
        f"FROM: {envelope.from_}",
        f"TO: {format_addresses(envelope.to)}",
        f"SENT: {envelope.sent}",
        f"RE: {envelope.re}",
        f"ID: {envelope.id}",
    ]
    if envelope.actions:
        lines.append(f"ACTIONS: {', '.join(str(a) for a in envelope.actions)}")
    if envelope.actions_note:
        lines.append(f"ACTIONS-NOTE: {envelope.actions_note}")
    if envelope.forwarded_for:
        lines.append(f"FORWARDED-FOR: {envelope.forwarded_for}")
    if envelope.firstmate_lease:
        lines.append(f"FIRSTMATE-LEASE: {envelope.firstmate_lease}")
    lines += ["", envelope.body if envelope.body.endswith("\n") else envelope.body + "\n"]
    return "\n".join(lines)


def message_id_for(
    *, sent: str, sender: Address, to: Iterable[Address], re: str, body: str, salt: str = ""
) -> str:
    """`<SENT>-<slug>-<machine>-<4 hex>`; the suffix hashes the content and `salt`."""
    digest = hashlib.sha256(
        "\0".join([sent, str(sender), format_addresses(to), re, body, salt]).encode("utf-8")
    ).hexdigest()
    return f"{sent}-{sender.slug}-{sender.machine}-{digest[:4]}"


# Secret-shape refusal: the sender's stand-in for a push-time scan the inbox ref does not run.

SECRET_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("pem-private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github-token", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("sk-api-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("bearer-token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
)
DENY_PATTERN_CLASS = "deny-pattern-file"


def secret_shape(text: str, deny_literals: Iterable[str] = ()) -> str | None:
    """The first matching pattern CLASS, never the matched text; None when nothing matches."""
    for name, pattern in SECRET_SHAPES:
        if pattern.search(text):
            return name
    folded = text.casefold()
    if any(literal.casefold() in folded for literal in deny_literals if literal):
        return DENY_PATTERN_CLASS
    return None


def read_deny_literals(path: Path) -> tuple[str, ...]:
    """One literal per line; blank lines and `#` comments skipped. Unreadable is a refusal."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SendRefused("deny-pattern-file-unreadable", f"{path}: {exc.strerror or exc}") from exc
    return tuple(
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


# Recipient matching


@dataclass(frozen=True)
class MatchResult:
    """What one message means on one machine.

    `broadcast` is None when a `*@M`/`*@*` entry applies but the live-session source failed:
    undetermined, never an empty set that would read as "delivered to nobody".
    """

    for_this_machine: bool
    direct: tuple[str, ...] = ()
    broadcast: tuple[str, ...] | None = ()
    pending: tuple[str, ...] = ()
    reason: str = ""

    def classes(self) -> dict[str, str]:
        """`{slug: class}`; a direct beats a broadcast for the same session."""
        result = dict.fromkeys(self.broadcast or (), CLASS_BROADCAST)
        result.update(dict.fromkeys(self.direct, CLASS_DIRECT))
        return result


REASON_NOT_FOR_THIS_MACHINE = "not-for-this-machine"
REASON_LIVE_UNAVAILABLE = "live-sessions-unavailable"


def match_recipients(
    to: Iterable[Address],
    *,
    machine: str,
    live: Callable[[], Iterable[str | None] | None],
    registered: Iterable[str] = (),
    canonical: Callable[[str], str] = lambda name: name,
) -> MatchResult:
    """Resolve a `TO:` list against `machine`.

    `live` returns the live session slugs; None or an exception means the probe cannot be trusted,
    and then every named target that could be here is `pending` and the broadcast set is
    undetermined. `registered` slugs are named targets, never broadcast targets. `canonical` maps
    a renamed machine to its current name.
    """
    machine = canonical(machine)
    to = [
        address
        if address.machine == WILDCARD
        else Address(address.slug, canonical(address.machine))
        for address in to
    ]
    relevant = [address for address in to if address.machine in (machine, WILDCARD)]
    if not relevant:
        return MatchResult(for_this_machine=False, reason=REASON_NOT_FOR_THIS_MACHINE)
    named = [address for address in relevant if not address.is_broadcast]
    wants_broadcast = any(address.is_broadcast for address in relevant)

    reason = ""
    try:
        sessions = live()
    except Exception as exc:  # noqa: BLE001 - any probe failure is "cannot tell", reported
        sessions = None
        reason = f"{REASON_LIVE_UNAVAILABLE} ({type(exc).__name__})"
    if sessions is None:
        return MatchResult(
            for_this_machine=True,
            pending=tuple(dict.fromkeys(address.slug for address in named)),
            broadcast=None if wants_broadcast else (),
            reason=reason or REASON_LIVE_UNAVAILABLE,
        )

    live_slugs = [slug for slug in sessions if slug]
    known = set(live_slugs) | set(registered)
    direct: list[str] = []
    pending: list[str] = []
    for address in named:
        if address.slug in known:
            if address.slug not in direct:
                direct.append(address.slug)
        elif address.machine == machine and address.slug not in pending:
            pending.append(address.slug)
    broadcast: tuple[str, ...] = ()
    if wants_broadcast:
        broadcast = tuple(slug for slug in dict.fromkeys(live_slugs) if slug not in direct)
    return MatchResult(
        for_this_machine=True, direct=tuple(direct), broadcast=broadcast, pending=tuple(pending)
    )


# Building a message


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@dataclass(frozen=True)
class Message:
    """A built, validated message: the file's path and text, ready for a store."""

    envelope: Envelope
    path: str
    text: str


def message_path(
    sender: Address, to: tuple[Address, ...], moment: dt.datetime, layout: Layout = DEFAULT_LAYOUT
) -> str:
    """`<inbox_dir>/<dir>/<UTC-ts>-from-<sender-slug>.md`; `<dir>` is the one recipient's slug."""
    directory = to[0].slug if len(to) == 1 and not to[0].is_broadcast else layout.broadcast_dir
    stamp = moment.astimezone(dt.UTC).strftime(FILENAME_STAMP_FORMAT)
    return f"{layout.inbox_dir}/{directory}/{stamp}-from-{sender.slug}.md"


def build_message(
    *,
    sender: Address,
    to: tuple[Address, ...],
    re: str,
    body: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    deny_literals: Iterable[str] = (),
    message_id: str | None = None,
    now: dt.datetime | None = None,
    actions: tuple[Action, ...] = (),
    actions_note: str = "",
    layout: Layout = DEFAULT_LAYOUT,
    launch_event: object | None = None,
    forwarded_for: str = "",
    firstmate_lease: str = "",
) -> Message:
    """Validate and format one message. Every refusal here precedes any write.

    A `launch_event` wraps the body into the JSON carrier `{"message": ..., "launch_event": ...}`
    before the size and secret checks, so both run on the bytes that are stored.
    `forwarded_for` and `firstmate_lease` are written as the `FORWARDED-FOR:` and
    `FIRSTMATE-LEASE:` headers. The formatted text is re-read through :func:`parse_envelope`, so
    what is stored is exactly what every reader will parse.
    """
    if not to:
        raise SendRefused("no-recipients", "--to is empty")
    if WILDCARD in (sender.slug, sender.machine):
        raise SendRefused("sender-unresolved", f"sender {sender} is not one session on one machine")
    if "\n" in re or "\r" in re:
        raise SendRefused("malformed-subject", "RE must be one line")
    if launch_event is not None:
        body = json.dumps({"message": body, "launch_event": launch_event}, separators=(",", ":"))
    stored = body if body.endswith("\n") else body + "\n"
    size = len(stored.encode("utf-8"))
    if size > max_bytes:
        raise SendRefused("oversize", f"body is {size} bytes, max_bytes is {max_bytes}")
    shape = secret_shape(f"{re}\n{body}", deny_literals)
    if shape is not None:
        raise SendRefused("secret-shape", f"the message matches the {shape} pattern class")
    missing_proof = missing_approval_proof(re, body)
    if missing_proof:
        raise SendRefused(
            "unproved-approval",
            "approval claim requires the owner's exact quote, time (YYYY-MM-DD), "
            f"and source location (missing: {', '.join(missing_proof)})",
        )
    if message_id is not None and not ID_RE.match(message_id):
        raise SendRefused(
            "malformed-id", f"--id {message_id!r} carries a character outside [A-Za-z0-9._:-]"
        )

    moment = now or utcnow()
    sent = moment.astimezone(dt.UTC).strftime(SENT_FORMAT)
    stamp = moment.astimezone(dt.UTC).strftime(FILENAME_STAMP_FORMAT)
    envelope = Envelope(
        from_=sender,
        to=to,
        sent=sent,
        re=re,
        id=message_id
        or message_id_for(sent=sent, sender=sender, to=to, re=re, body=body, salt=stamp),
        body=stored,
        actions=actions,
        actions_note=actions_note,
        forwarded_for=forwarded_for,
        firstmate_lease=firstmate_lease,
    )
    path = message_path(sender, to, moment, layout)
    text = format_envelope(envelope)
    reparsed = parse_envelope(text, path=path, source="send", max_bytes=max_bytes, layout=layout)
    if (
        reparsed.to != to
        or reparsed.from_ != sender
        or reparsed.id != envelope.id
        or reparsed.actions != actions
        or reparsed.actions_note != actions_note
        or reparsed.forwarded_for != forwarded_for
        or reparsed.firstmate_lease != firstmate_lease
    ):
        raise SendRefused(
            "self-check-failed", "the formatted envelope does not parse back to itself"
        )
    return Message(envelope=reparsed, path=path, text=text)


def file_stamp(path: str) -> dt.datetime | None:
    """The UTC moment a sender-written filename carries, or None."""
    match = _FILENAME_STAMP_RE.match(Path(path).name)
    if match is None:
        return None
    year, month, day, hour, minute, second = match.groups()
    try:
        return dt.datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second or 0), tzinfo=dt.UTC
        )
    except ValueError:
        return None


def receipt_day(message_dir: str, layout: Layout = DEFAULT_LAYOUT) -> str:
    """The `YYYY-MM-DD` bucket of a receipt directory: its message id's UTC day, else undated."""
    stamp = file_stamp(message_dir)
    return stamp.strftime("%Y-%m-%d") if stamp is not None else layout.undated_dir


def receipt_layout(path: str, layout: Layout = DEFAULT_LAYOUT) -> str:
    """`path` in the day-bucket layout: a flat `_receipts/<dir>/<file>` moves under its day."""
    head = (*layout.inbox_parts, layout.receipts_dir)
    parts = path.split("/")
    if tuple(parts[: len(head)]) != head or len(parts) != len(head) + 2:
        return path
    message_dir = parts[len(head)]
    return "/".join([*head, receipt_day(message_dir, layout), *parts[len(head) :]])


def retention_stamp(path: str, layout: Layout = DEFAULT_LAYOUT) -> dt.datetime | None:
    """The moment retention ages `path` by: a receipt by its message id, a message by its name.

    A receipt whose message id carries no stamp, or any other path under the receipts directory,
    returns None and is never dropped.
    """
    head = (*layout.inbox_parts, layout.receipts_dir)
    parts = Path(path).parts
    if tuple(parts[: len(head)]) == head:
        if len(parts) != len(head) + 3:
            return None
        return file_stamp(parts[len(head) + 1])
    return file_stamp(path)
