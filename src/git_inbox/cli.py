"""git-inbox: send, read and track messages between AI sessions, carried by git refs.

Exit codes: 0 done (a send that is queued for the drain also exits 0 with `"state": "queued"`);
1 a git or store step failed, or a send is neither landed nor queued; 2 usage; 5 refused before
any write (bad address, unknown machine, unresolved sender, oversize, secret shape, no store for
the rung); 6 an action check refused the send before any write; 7 a lifecycle verb refused at a
named step.

`cli_dialect = "hosted"` switches the printed lines and the JSON records to
those of the CLI this package was extracted from (docs/user-guide.md § Output dialects).
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from git_inbox import __version__, daemon, defaults, gitrun, hosted, lifecycle, watch
from git_inbox import config as config_mod
from git_inbox import receipts as rc
from git_inbox import state as rs
from git_inbox.address import WILDCARD, Address, AddressError, format_addresses, parse_addresses
from git_inbox.approval_proof import mark_if_unproved, missing_approval_proof
from git_inbox.config import Config
from git_inbox.core import Core
from git_inbox.envelope import (
    ACTIONS_NOTE_ASSIGNED_ALLOWED,
    EnvelopeError,
    SendRefused,
    build_message,
    file_stamp,
    match_recipients,
    parse_action,
    parse_envelope,
    read_deny_literals,
)
from git_inbox.ports import (
    STATE_QUEUED,
    STATE_SENT,
    STATE_UNSENT,
    ActionRefused,
    ListingUnreadable,
    Ports,
    StoreReadError,
)
from git_inbox.store import GitStore, InboxFile
from git_inbox.watch import LedgerUnreadable, Watcher

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_REFUSED = 5
EXIT_ACTION_REFUSED = 6
EXIT_STEP_REFUSED = 7

VERBS = (
    "send",
    "parse",
    "match",
    "inbox",
    "status",
    "read",
    "mark-read",
    "take",
    "settle",
    "confirm",
    "watch",
    "register",
    "notices",
    "whoami",
)

PROGRAM = "git-inbox"
DIALECT_PLAIN = "plain"
DIALECT_HOSTED = "hosted"
DIALECTS = (DIALECT_PLAIN, DIALECT_HOSTED)
#: The `hosted` dialect's name for the step that finds a message on a fetched ref.
GIT_INBOX_LOCATE_STEP = "message"
#: The `hosted` dialect's refusal name for an `--action` entry that does not parse.
GIT_INBOX_BAD_ACTION = "bad-action"
#: `parse --source main`: messages committed to the remote's main branch.
SOURCE_MAIN = "main"


def dialect(config: Config) -> str:
    """The configured `cli_dialect`; an unknown value falls back to the package's own."""
    return config.cli_dialect if config.cli_dialect in DIALECTS else DIALECT_PLAIN


def inbox_source(config: Config) -> str:
    """`parse --source` name for the fetched inbox refs: the inbox ref prefix's last part."""
    return config.inbox_ref_prefix.removeprefix("refs/heads/").strip("/")


@dataclass
class App:
    repo: Path
    env: Mapping[str, str]
    config: Config
    ports: Ports
    store: GitStore
    core: Core

    def me(self) -> Address | None:
        host = self.ports.need("host").host()
        slug = self.ports.need("sessions").current()
        return Address(slug, host) if host and slug else None


def _toplevel(start: Path) -> Path:
    found = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=start,
        capture_output=True,
        text=True,
        check=False,
    )
    return Path(found.stdout.strip()) if found.returncode == 0 else start


def build_app(repo: Path, env: Mapping[str, str]) -> App:
    cfg = config_mod.load(repo, env=env)
    ports = defaults.default_ports(cfg, env)
    store = GitStore(repo=repo, config=cfg)
    core = Core(
        stores={store.name: store}, state_dir=cfg.state_path, put_timeout_s=float(cfg.put_timeout_s)
    )
    return App(repo=repo, env=env, config=cfg, ports=ports, store=store, core=core)


def _git_inbox(args: argparse.Namespace) -> bool:
    return args.dialect == DIALECT_HOSTED


def _dumps(args: argparse.Namespace, record: Any) -> str:
    return json.dumps(record, indent=2 if _git_inbox(args) else None, sort_keys=True)


def _emit(
    args: argparse.Namespace, record: dict[str, Any], line: str, *, error: bool = False
) -> None:
    if args.json:
        print(_dumps(args, record))
    else:
        print(line, file=sys.stderr if error else sys.stdout)


def _refuse(args: argparse.Namespace, reason: str, detail: str, code: int = EXIT_REFUSED) -> int:
    record = (
        {"sent": False, "refused": reason, "detail": detail}
        if _git_inbox(args)
        else {"state": "refused", "reason": reason, "detail": detail}
    )
    _emit(args, record, f"{PROGRAM}: refused ({reason}): {detail}", error=True)
    return code


def _fetch_failure(app: App, args: argparse.Namespace) -> str:
    """Why the last inbox fetch failed, "" when it did not; the `hosted` dialect wraps it."""
    reason = app.store.fetch_reason
    return f"fetch failed ({reason})" if reason and _git_inbox(args) else reason


def _step_refused(
    args: argparse.Namespace,
    verb: str,
    exc: lifecycle.StepRefused,
    app: App | None = None,
    message_id: str = "",
) -> int:
    """With `app` and `message_id`, the `hosted` dialect names the read namespace and the
    failed fetch in a locate refusal."""
    if not _git_inbox(args):
        return _refuse(
            args, exc.step, f"{verb} refused at {exc.step}: {exc.detail}", EXIT_STEP_REFUSED
        )
    step, detail = exc.step, exc.detail
    if step == lifecycle.STEP_TIP:
        step = GIT_INBOX_LOCATE_STEP
        if app is not None and message_id:
            fetch = _fetch_failure(app, args)
            detail = f"{message_id} is on no fetched {app.config.read_namespace}* tip" + (
                f"; {fetch}" if fetch else ""
            )
    _emit(
        args,
        {"ok": False, "refused": step, "detail": detail},
        f"{PROGRAM}: {verb} refused at {step}: {detail}",
        error=True,
    )
    return EXIT_STEP_REFUSED


def _send_refused(args: argparse.Namespace, exc: SendRefused) -> int:
    """Both dialects name the reason once; the detail is the refusal's detail, else its reason."""
    return _refuse(args, exc.reason, exc.detail or exc.reason)


def _me_or_refuse(app: App, args: argparse.Namespace) -> Address | int:
    me = app.me()
    if me is None:
        return _refuse(
            args,
            "sender-unresolved",
            "set this host's id (`host` in git-inbox.toml or GIT_INBOX_HOST) and this "
            f"session's name ({defaults.SESSION_ENV})",
        )
    return me


def _body(args: argparse.Namespace) -> str:
    if args.body_file is None:
        return args.body
    try:
        return Path(args.body_file).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SendRefused("body-file-unreadable", f"{args.body_file}: {exc}") from exc


def _check_broadcast(
    app: App, args: argparse.Namespace, to: tuple[Address, ...], sender: Address
) -> None:
    """Validate wildcard broadcast reason when `broadcast_reasons` is configured."""
    cfg = app.config
    if not cfg.broadcast_reasons or not any(address.is_broadcast for address in to):
        return
    if any(args.re.startswith(prefix) for prefix in cfg.broadcast_exempt_re_prefixes):
        return
    if sender.slug in cfg.broadcast_exempt_senders:
        return
    reasons = cfg.broadcast_reasons
    key = cfg.config_key_prefix
    if not args.broadcast_reason:
        needs = (
            f"is for a fleet-wide {' or '.join(reasons)} only: pass --broadcast-reason "
            f"{'|'.join(reasons)} ({cfg.broadcast_rule_doc})"
            if cfg.broadcast_rule_doc
            else f"needs --broadcast-reason {'|'.join(reasons)}"
        )
        raise SendRefused(
            "broadcast-needs-reason",
            f"address the sessions that must act (slug@machine); a wildcard send {needs}",
        )
    if args.broadcast_reason not in reasons:
        raise SendRefused(
            "broadcast-reason-unknown",
            f"{args.broadcast_reason!r} is not one of {', '.join(reasons)} "
            f"({key}broadcast_reasons)",
        )


def _warn_addressees(warnings: Sequence[str]) -> None:
    for warning in warnings:
        print(f"git-inbox: warning (unverified-addressee): {warning}", file=sys.stderr)


def _provider_actions(
    app: App, args: argparse.Namespace, entries: Sequence[str], body: str
) -> tuple[str, tuple[Any, ...], str]:
    """The `ActionProvider`'s check of the `--action` entries; the body is unchanged."""
    try:
        actions = tuple(parse_action(entry) for entry in entries)
    except EnvelopeError as exc:
        raise SendRefused(GIT_INBOX_BAD_ACTION, str(exc)) from exc
    if not actions:
        return body, (), ""
    provider = app.ports.actions
    if provider is None:
        raise ActionRefused(
            actions[0],
            "no-action-provider",
            "a message with actions needs an ActionProvider adapter",
        )
    for check in provider.check(
        actions, allow_assigned=args.allow_assigned, published_head=args.published_head or ""
    ):
        if check.failure:
            raise ActionRefused(check.action, check.failure, check.detail)
    return body, actions, ACTIONS_NOTE_ASSIGNED_ALLOWED if args.allow_assigned else ""


def _git_inbox_message(
    app: App, args: argparse.Namespace, hooked: hosted.SendHooks
) -> tuple[Any, Any, Address, tuple[str, ...]]:
    """`(message, resolved, sender, noted warnings)` in the `git-inbox`
    CLI's order; raises `AddressError`, `SendRefused` or `ActionRefused` before any write."""
    resolved = hooked.recipients.resolve(",".join(args.to))
    to = resolved.to
    if not args.allow_unknown_machine:
        known = set(app.config.machines) | resolved.known_machines
        unknown = sorted({a.machine for a in to if a.machine != WILDCARD} - known)
        if unknown:
            raise SendRefused(
                "unknown-machine", f"{', '.join(unknown)} (pass --allow-unknown-machine)"
            )
    _warn_addressees(resolved.warnings)
    noted: tuple[str, ...] = ()
    checker = app.ports.addressees
    if checker is not None and not args.allow_unknown_session:
        verdict = checker.check(to)
        if verdict.refused:
            raise SendRefused(
                "unknown-session",
                f"{'; '.join(verdict.refused)} (pass --allow-unknown-session)",
            )
        noted = verdict.noted
        _warn_addressees((*noted, *verdict.warnings))
    me = hooked.identities.me()
    _check_broadcast(app, args, to, me)
    deny = read_deny_literals(Path(args.deny_pattern_file)) if args.deny_pattern_file else ()
    body = _body(args)
    entries = tuple(args.action or ())
    if hooked.actions_body is not None:
        body, actions, actions_note = hooked.actions_body.render(
            entries,
            body,
            allow_assigned=args.allow_assigned,
            published_head=args.published_head or "",
        )
    else:
        body, actions, actions_note = _provider_actions(app, args, entries, body)
    message = hooked.messages.build(
        sender=me,
        to=to,
        re=args.re,
        body=body,
        max_bytes=app.config.max_bytes,
        deny_literals=deny,
        message_id=args.id,
        actions=actions,
        actions_note=actions_note,
    )
    return message, resolved, me, noted


def _copy_state(record: Mapping[str, Any]) -> str:
    """Nothing for a pushed forwarded copy, else why it is not on the remote yet."""
    if record["sent"]:
        return ""
    reason = f": {record['reason']}" if record.get("reason") else ""
    held = "queued for the notifier to retry" if record["queued"] else "not queued"
    return f" not sent{reason}, {held}"


def _send_copies(outbox: Any, copies: Sequence[Any]) -> list[dict[str, Any]]:
    """Journal and push each forwarded copy; an unpushed copy stays journaled."""
    records = []
    for copy in copies:
        try:
            outbox.queue(copy)
            journaled = True
        except OSError:
            journaled = False
        outcome = outbox.send(copy)
        if outcome.sent:
            try:
                outbox.remove({copy.envelope.id})
            except OSError:
                pass
        records.append(
            {
                **outcome.as_record(),
                "forwarded_for": copy.envelope.forwarded_for,
                "queued": journaled and not outcome.sent,
            }
        )
    return records


def _git_inbox_deliver(  # noqa: PLR0913 - the send, its forwards and the record's warnings
    app: App,
    args: argparse.Namespace,
    hooked: hosted.SendHooks,
    message: Any,
    forwards: Sequence[Any],
    noted: tuple[str, ...],
) -> int:
    """Guard, journal, push and report the `git-inbox` CLI's way; `queued` is reported only for
    a message the journal holds."""
    if hooked.send_guard is not None and (refused := hooked.send_guard.refusal(message)):
        return _refuse(args, *refused)
    outbox = hooked.outbox
    withheld = outbox.withheld(message)
    if withheld is not None:
        _emit(
            args,
            {"id": message.envelope.id, "state": "refused", "reason": withheld},
            f"git-inbox: refused {message.envelope.id}: {withheld}",
            error=True,
        )
        return EXIT_REFUSED
    journal_error: OSError | None = None
    try:
        outbox.queue(message)
    except OSError as exc:
        journal_error = exc
    outcome = outbox.send(message)
    forwarded = _send_copies(outbox, hooked.messages.copies(message, forwards, outcome))

    def emit(record: dict[str, Any], line: str, *, error: bool = False) -> None:
        if noted:
            record["warnings"] = noted
        if forwarded:
            record = {**record, "forwarded": forwarded}
            line += "; forwarded " + ", ".join(
                f"{r['id']} -> {r['recipients']} ({r['forwarded_for']})" + _copy_state(r)
                for r in forwarded
            )
        _emit(args, record, line, error=error)

    if not outcome.sent and journal_error:
        emit(
            {
                **outcome.as_record(),
                "queued": False,
                "state": "failed",
                "reason": "journal-unavailable",
                "detail": f"queue-failed ({journal_error}); push: {outcome.reason}",
                "journal": "failed",
                "journal_error": type(journal_error).__name__,
            },
            f"git-inbox: unsent {outcome.id} on {outcome.ref}: {outcome.reason}; "
            f"NOT queued ({journal_error}), so nothing will resend it",
            error=True,
        )
        return EXIT_FAILED
    if journal_error:
        emit(
            {
                **outcome.as_record(),
                "state": "delivered",
                "journal": "failed",
                "journal_error": type(journal_error).__name__,
            },
            f"sent {outcome.id} -> {outcome.recipients}; verify: {outcome.verify}; "
            f"the outbox journal is unavailable ({type(journal_error).__name__})",
        )
        return EXIT_OK
    if not outcome.sent:
        verify = outbox.verify_command(message.path)
        emit(
            {**outcome.as_record(), "queued": True, "state": STATE_QUEUED, "verify": verify},
            f"git-inbox: queued {outcome.id} on {outcome.ref}: {outcome.reason}; "
            f"the notifier delivers it, do not re-send; verify: {verify}",
            error=True,
        )
        return EXIT_OK
    try:
        outbox.remove({message.envelope.id})
    except OSError:
        pass
    emit(
        outcome.as_record(),
        f"sent {outcome.id} -> {outcome.recipients}; verify: {outcome.verify}",
    )
    return EXIT_OK


def _git_inbox_send(app: App, args: argparse.Namespace) -> int:
    """`hosted`'s send steps in the `git-inbox` CLI's order, with its records and lines."""
    hooked = hosted.send_hooks(app)
    try:
        message, resolved, me, noted = _git_inbox_message(app, args, hooked)
    except AddressError as exc:
        return _refuse(args, "bad-address", str(exc))
    except SendRefused as exc:
        return _send_refused(args, exc)
    except ActionRefused as exc:
        _emit(
            args,
            {
                "sent": False,
                "refused": exc.check,
                "action": str(exc.action),
                "detail": exc.detail,
            },
            f"git-inbox: refused ({exc.check}): {exc.action}: {exc.detail}",
            error=True,
        )
        return EXIT_ACTION_REFUSED
    if args.dry_run:
        record: dict[str, Any] = {
            "sent": False,
            "dry_run": True,
            "id": message.envelope.id,
            "path": message.path,
            "text": message.text,
        }
        if noted:
            record["warnings"] = noted
        if copies := hooked.messages.copies(message, resolved.forwards, None):
            record["forwarded"] = [
                {"id": c.envelope.id, "path": c.path, "text": c.text} for c in copies
            ]
        _emit(
            args,
            record,
            f"dry-run {message.envelope.id} -> {format_addresses(message.envelope.to)}; "
            f"path {message.path}\n\n{message.text}",
        )
        return EXIT_OK
    return _git_inbox_deliver(app, args, hooked, message, resolved.forwards, noted)


def send_command(app: App, args: argparse.Namespace) -> int:
    if _git_inbox(args):
        return _git_inbox_send(app, args)
    try:
        to = parse_addresses(",".join(args.to))
    except AddressError as exc:
        return _refuse(args, "bad-address", str(exc))
    if not args.allow_unknown_machine:
        unknown = sorted(
            {a.machine for a in to if a.machine != WILDCARD} - set(app.config.machines)
        )
        if unknown:
            return _refuse(
                args, "unknown-machine", f"{', '.join(unknown)} (pass --allow-unknown-machine)"
            )
    checker = app.ports.addressees
    if checker is not None and not args.allow_unknown_session:
        verdict = checker.check(to)
        if verdict.refused:
            return _refuse(
                args,
                "unknown-session",
                f"{'; '.join(verdict.refused)} (pass --allow-unknown-session)",
            )
        for warning in verdict.warnings:
            print(f"{PROGRAM}: warning (unverified-addressee): {warning}", file=sys.stderr)
    me = _me_or_refuse(app, args)
    if isinstance(me, int):
        return me
    try:
        _check_broadcast(app, args, to, me)
    except SendRefused as exc:
        return _send_refused(args, exc)
    try:
        actions = tuple(parse_action(entry) for entry in args.action)
    except EnvelopeError as exc:
        if _git_inbox(args):
            return _send_refused(args, SendRefused(GIT_INBOX_BAD_ACTION, str(exc)))
        return _refuse(args, "malformed-action", str(exc))
    actions_note = ""
    if actions:
        provider = app.ports.actions
        if provider is None:
            return _refuse(
                args,
                "no-action-provider",
                "a message with actions needs an ActionProvider adapter",
                EXIT_ACTION_REFUSED,
            )
        for check in provider.check(
            actions, allow_assigned=args.allow_assigned, published_head=args.published_head or ""
        ):
            if check.failure:
                detail = f"{check.failure}: {check.action}" + (
                    f" ({check.detail})" if check.detail else ""
                )
                return _refuse(args, check.failure, detail, EXIT_ACTION_REFUSED)
        actions_note = ACTIONS_NOTE_ASSIGNED_ALLOWED if args.allow_assigned else ""
    try:
        deny = read_deny_literals(Path(args.deny_pattern_file)) if args.deny_pattern_file else ()
        message = build_message(
            sender=me,
            to=to,
            re=args.re,
            body=_body(args),
            max_bytes=app.config.max_bytes,
            deny_literals=deny,
            message_id=args.id,
            actions=actions,
            actions_note=actions_note,
            layout=app.config.layout,
        )
        rung, _store = app.core.check(message)
    except SendRefused as exc:
        return _send_refused(args, exc)
    if args.dry_run:
        record = {"state": "dry-run", "id": message.envelope.id, "path": message.path, "rung": rung}
        _emit(
            args,
            {**record, "text": message.text},
            f"dry-run {message.envelope.id} -> "
            f"{format_addresses(to)}; path {message.path}\n\n{message.text}",
        )
        return EXIT_OK
    result = app.core.send(message)
    outcome = result.outcome
    record = {
        "state": result.state,
        "sent": result.state == STATE_SENT,
        "id": message.envelope.id,
        "rung": result.rung,
        "path": outcome.location if outcome else message.path,
        "ref": outcome.route if outcome else "",
        "commit": outcome.confirmation if outcome else "",
        "reason": result.reason,
        "verify": outcome.verify if outcome else "",
    }
    if result.state == STATE_UNSENT:
        _emit(
            args,
            record,
            f"{PROGRAM}: unsent {message.envelope.id}: {result.reason}; not "
            "queued, so nothing will resend it",
            error=True,
        )
        return EXIT_FAILED
    if result.state == STATE_SENT:
        _emit(
            args,
            record,
            f"sent {message.envelope.id} -> {format_addresses(to)}; verify: {record['verify']}",
        )
        return EXIT_OK
    ref = f"{app.config.inbox_ref_prefix}{me.machine}"
    _emit(
        args,
        {**record, "ref": record["ref"] or ref},
        f"{PROGRAM}: queued "
        f"{message.envelope.id} on {ref}: {result.reason}; `watch` resends it, do not re-send",
        error=True,
    )
    return EXIT_OK


def _envelope_record(envelope: Any) -> dict[str, Any]:
    return {
        "id": envelope.id,
        "from": str(envelope.from_) if envelope.from_ else None,
        "to": [str(a) for a in envelope.to],
        "sent": envelope.sent,
        "re": envelope.re,
        "path": envelope.path,
        "source": envelope.source,
        "addressing": envelope.addressing,
        "actions": [str(a) for a in envelope.actions],
    }


def _source_files(
    app: App, args: argparse.Namespace, source: str
) -> list[tuple[str, InboxFile]] | None:
    """`(source name, file)` for every message on the `--source` refs; None when its ref is not
    fetched. `--to-slug` keeps one recipient's directory and `--since-hours` the recent stamps."""
    if source == SOURCE_MAIN:
        files = app.store.ref_files(f"refs/remotes/{app.config.remote}/main")
        if files is None:
            return None
        found = [(f"{app.config.remote}/main", file) for file in files]
    else:
        app.store.fetch()
        found = [(app.store.source_of(file.machine), file) for file in app.store.files()]
    if args.to_slug:
        directory = f"{app.config.inbox_dir}/{args.to_slug}/"
        found = [(name, file) for name, file in found if file.path.startswith(directory)]
    if args.since_hours:
        cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(hours=args.since_hours)
        found = [
            (name, file)
            for name, file in found
            if (stamp := file_stamp(file.path)) is None or stamp >= cutoff
        ]
    return found


def _git_inbox_source_files(
    app: App, args: argparse.Namespace, source: str
) -> list[tuple[str, InboxFile, str]]:
    """The `hosted` dialect's `--source`: the remote-tracking refs a plain `git fetch` left,
    read without fetching, each ref's files under the inbox (or `--to-slug`) directory in tree
    order, as `(source name, file, text)`. Raises :class:`StoreReadError` naming why not."""
    remote = app.config.remote
    if source == SOURCE_MAIN:
        refs = [f"refs/remotes/{remote}/main"]
    else:
        refs = app.store.refs_under(f"refs/remotes/{remote}/{source}/")
    if not refs:
        raise StoreReadError(f"no fetched {source} ref under refs/remotes/; run git fetch first")
    inbox_dir = app.config.inbox_dir
    directory = f"{inbox_dir}/{args.to_slug}" if args.to_slug else inbox_dir
    cutoff = (
        dt.datetime.now(dt.UTC) - dt.timedelta(hours=args.since_hours) if args.since_hours else None
    )
    found = []
    for ref in refs:
        for file in app.store.directory_files(ref, directory):
            stamp = file_stamp(file.path)
            if cutoff is None or stamp is None or stamp >= cutoff:
                found.append((ref.removeprefix("refs/remotes/"), file))
    texts = app.store.blob_texts([file.blob for _name, file in found])
    return [(name, file, texts.get(file.blob, "")) for name, file in found]


def _parse_record(
    app: App, args: argparse.Namespace, text: str, path: str, source: str
) -> dict[str, Any]:
    max_bytes = app.config.max_bytes if _git_inbox(args) else None
    try:
        envelope = parse_envelope(
            text, path=path, source=source, max_bytes=max_bytes, layout=app.config.layout
        )
    except EnvelopeError as exc:
        if _git_inbox(args):
            return {"source": source, "path": path, "refused": exc.reason, "detail": str(exc)}
        return {"path": path, "error": str(exc)}
    record = _envelope_record(envelope)
    if _git_inbox(args):
        del record["actions"]
    return record


def _print_parsed(args: argparse.Namespace, records: list[dict[str, Any]]) -> None:
    if args.json and _git_inbox(args):
        print(_dumps(args, records))
        return
    for record in records:
        if args.json:
            print(_dumps(args, record))
        elif "refused" in record:
            print(f"{record['source']}:{record['path']}  REFUSED {record['detail']}")
        elif "error" in record:
            print(f"{record['path']}: {record['error']}", file=sys.stderr)
        else:
            re_text = f"RE: {record['re']}" if _git_inbox(args) else record["re"]
            print(f"{record['id']}  {record['from']} -> {', '.join(record['to'])}  {re_text}")


def parse_command(app: App, args: argparse.Namespace) -> int:
    source = args.source
    if not args.files and not source:
        if _git_inbox(args):
            print(f"{PROGRAM} parse: name files or --source", file=sys.stderr)
            return EXIT_USAGE
        source = inbox_source(app.config)
    failed = False
    records = []
    for name in args.files:
        shown = (
            Path(os.path.relpath(Path(name).resolve(), app.repo.resolve())).as_posix()
            if _git_inbox(args)
            else name
        )
        try:
            text = Path(name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            if _git_inbox(args):
                _emit(args, {"error": str(exc)}, f"{PROGRAM}: {exc}", error=True)
                return EXIT_FAILED
            failed = True
            records.append({"path": shown, "error": str(exc)})
            continue
        record = _parse_record(app, args, text, shown, "file")
        failed = failed or "error" in record or "refused" in record
        records.append(record)
    if source and _git_inbox(args):
        try:
            sourced = _git_inbox_source_files(app, args, source)
        except StoreReadError as exc:
            _emit(args, {"error": str(exc)}, f"{PROGRAM}: {exc}", error=True)
            return EXIT_FAILED
        for name, file, text in sourced:
            record = _parse_record(app, args, text, file.path, name)
            failed = failed or "refused" in record
            records.append(record)
    elif source:
        found = _source_files(app, args, source)
        if found is None:
            detail = f"no fetched {source} ref under refs/remotes/; run git fetch first"
            _emit(args, {"error": detail}, f"{PROGRAM}: {detail}", error=True)
            return EXIT_FAILED
        for name, file in found:
            record = _parse_record(app, args, app.store.blob_text(file.blob) or "", file.path, name)
            failed = failed or ("refused" in record)
            records.append(record)
    _print_parsed(args, records)
    return EXIT_FAILED if failed else EXIT_OK


def _live(app: App, args: argparse.Namespace, machine: str) -> Any:
    """The live-session source for `match`: `--live`, else this host's session directory; a
    session list for another machine cannot be probed from here."""
    if args.live is not None:
        listed = [s for s in args.live.split(",") if s]
        return lambda: listed
    if machine != app.config.host:
        return lambda: None

    def probe() -> list[str] | None:
        sessions = app.ports.need("sessions").live()
        return None if sessions is None else list(sessions)

    return probe


def match_command(app: App, args: argparse.Namespace) -> int:
    try:
        to = parse_addresses(",".join(args.to))
    except AddressError as exc:
        return _refuse(args, "bad-address", str(exc))
    machine = args.machine or app.config.host
    if not machine:
        return _refuse(
            args,
            "machine-unresolved",
            "set `host` in git-inbox.toml or GIT_INBOX_HOST, or pass --machine",
        )
    registered = [s for s in (args.registered or "").split(",") if s]
    result = match_recipients(
        to, machine=machine, live=_live(app, args, machine), registered=registered
    )
    record = {
        "machine": machine,
        "to": [str(a) for a in to],
        "for_this_machine": result.for_this_machine,
        "direct": list(result.direct),
        "broadcast": None if result.broadcast is None else list(result.broadcast),
        "classes": result.classes(),
        "pending": list(result.pending),
        "reason": result.reason,
    }
    if _git_inbox(args):
        line = _git_inbox_match_line(machine, result)
    else:
        line = ", ".join(f"{slug}={kind}" for slug, kind in result.classes().items()) or "(none)"
        if result.pending:
            line += f"; pending {', '.join(result.pending)}"
        if result.reason:
            line += f"; {result.reason}"
    _emit(args, record, line)
    return EXIT_OK


def _git_inbox_match_line(machine: str, result: Any) -> str:
    if not result.for_this_machine:
        return f"{machine}: {result.reason}"
    broadcast = "undetermined" if result.broadcast is None else ", ".join(result.broadcast) or "-"
    line = (
        f"{machine}: direct {', '.join(result.direct) or '-'}; broadcast {broadcast}; "
        f"pending {', '.join(result.pending) or '-'}"
    )
    return line + (f"\n  ({result.reason})" if result.reason else "")


def _git_inbox_inbox(app: App, args: argparse.Namespace, listing: Any) -> int:
    """The `InboxListing`'s rows the `git-inbox` CLI's way: one indented list, or one line per
    row."""
    try:
        rows = listing.rows()
    except SendRefused as exc:
        return _refuse(args, exc.reason, exc.detail)
    except ListingUnreadable as exc:
        _emit(
            args,
            {"ok": False, "error": str(exc)},
            f"git-inbox: inbox unreadable ({exc}); listing nothing",
            error=True,
        )
        return EXIT_FAILED
    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
    else:
        for row in rows:
            print(f"{row['state']:9}  {row['id']}  {row['location']}")
    return EXIT_OK


def inbox_command(app: App, args: argparse.Namespace) -> int:
    if _git_inbox(args) and app.ports.listing is not None:
        return _git_inbox_inbox(app, args, app.ports.listing)
    me = _me_or_refuse(app, args)
    if isinstance(me, int):
        return me
    rows = lifecycle.inbox(app.store, me)
    if app.store.fetch_reason:
        print(
            f"{PROGRAM}: remote unreachable ({app.store.fetch_reason}); listing the last "
            "fetched tips",
            file=sys.stderr,
        )
    for stored, state in rows:
        envelope = stored.envelope
        record = {**_envelope_record(envelope), "state": state}
        _emit(args, record, f"{state:<12} {envelope.id}  from {envelope.from_}  {envelope.re}")
    if not rows and not args.json:
        print(f"no messages for {me}")
    return EXIT_OK


def git_inbox_status_records(app: App, message_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """`status <id> --json`'s `git-inbox` record for each id, from one fetch and one pass over
    the store's refs; a caller folding many ids pays that pass once."""
    app.store.ensure_fetched()
    reason = app.store.fetch_reason
    fetch = f"fetch failed ({reason})" if reason else ""
    records = {}
    for message_id, view in lifecycle.status_views(app.store, message_ids).items():
        envelope = view.stored.envelope if view.stored is not None else None
        records[message_id] = {
            "message_id": message_id,
            "found": envelope is not None,
            "from": str(envelope.from_) if envelope and envelope.from_ else None,
            "re": envelope.re if envelope else None,
            "recipients": [{**row.as_record(), "locations": row.locations} for row in view.rows],
            "foreign": [
                {"recipient": f.record.recipient, "event": f.record.event, "location": f.location}
                for f in view.foreign
            ],
            "fetch": fetch or "ok",
        }
    return records


def _last_fetch_at(app: App) -> str:
    fetches = app.ports.fetches
    return (
        fetches.last_fetch_at()
        if fetches is not None
        else watch.last_fetch_at(app.config.state_path)
    )


def _git_inbox_status(app: App, args: argparse.Namespace) -> int:
    """Exits 0 for an id on no fetched ref too: `found` is false and its receipts still fold."""
    record = git_inbox_status_records(app, [args.message_id])[args.message_id]
    if record["fetch"] != "ok":
        record["last_watcher_fetch_at"] = _last_fetch_at(app)
    if args.json:
        print(_dumps(args, record))
        return EXIT_OK
    print(
        f"{args.message_id}: "
        + (
            f"from {record['from']} RE: {record['re']}"
            if record["found"]
            else "not on any fetched tip"
        )
    )
    if record["fetch"] != "ok":
        print(
            f"  ({record['fetch']}; the notifier last fetched at "
            f"{record['last_watcher_fetch_at'] or 'unknown'})"
        )
    for row in record["recipients"]:
        events = " ".join(f"{event}={at}" for event, at in row["events"].items())
        print(f"{row['recipient']}  {row['state']}" + (f"  {events}" if events else ""))
    for item in record["foreign"]:
        print(f"{rs.FOREIGN_RECEIPT}  {item['recipient']} {item['event']} at {item['location']}")
    return EXIT_OK


def status_command(app: App, args: argparse.Namespace) -> int:
    """`status_deadline_s` bounds every git call of the read with one deadline, the fetch
    included; past it the read is unknown, so it exits 1 rather than print a partial fold."""
    seconds = app.config.status_deadline_s
    if seconds:
        store = dataclasses.replace(
            app.store, runner=gitrun.deadline_runner(app.store.runner, seconds)
        )
        app = dataclasses.replace(app, store=store)
    try:
        return _status(app, args)
    except gitrun.DeadlineExceeded:
        detail = f"status deadline exceeded ({seconds}s)"
        _emit(args, {"ok": False, "error": detail}, f"{PROGRAM}: {detail}", error=True)
        return EXIT_FAILED


def _status(app: App, args: argparse.Namespace) -> int:
    if _git_inbox(args):
        return _git_inbox_status(app, args)
    try:
        stored, rows = lifecycle.status(app.store, args.message_id)
    except lifecycle.StepRefused as exc:
        return _step_refused(args, "status", exc)
    if args.json:
        print(json.dumps({"id": args.message_id, "recipients": [r.as_record() for r in rows]}))
    else:
        print(f"{args.message_id}  {stored.envelope.re}")
        for row in rows:
            print(f"  {row.recipient:<40} {row.state}")
    return EXIT_OK


def _read_records(outcomes: Sequence[Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": o.message_id or o.requested,
            "ok": o.ok,
            "refused": o.refused or None,
            "detail": o.detail or None,
            "already_marked": o.already_marked,
            "has_actions": o.has_actions,
            "text": o.text if o.ok else None,
        }
        for o in outcomes
    ]


def _git_inbox_read(app: App, args: argparse.Namespace, reads: Any) -> int:
    """The `Reads` steps in the `git-inbox` CLI's order: who reads, the outcomes, then each text
    printed while the reads are held for recording, then what records them."""
    verb = getattr(args, "command", None) or args.verb
    try:
        reads.me()
    except lifecycle.StepRefused as exc:
        return _step_refused(args, verb, exc)
    outcomes = reads.read(list(args.message_ids))
    restricted = reads.restricted(outcomes)
    if restricted is not None:
        return EXIT_OK if restricted else EXIT_STEP_REFUSED
    try:
        with reads.printing(outcomes):
            if args.json:
                print(json.dumps(_read_records(outcomes), indent=2, sort_keys=True), flush=True)
            else:
                for outcome in outcomes:
                    if outcome.ok:
                        print(reads.render(outcome), flush=True)
                    else:
                        print(
                            f"git-inbox: {verb} refused at {outcome.refused}: {outcome.detail}",
                            file=sys.stderr,
                        )
    except lifecycle.StepRefused as exc:
        print(f"git-inbox: {verb} refused at {exc.step}: {exc.detail}", file=sys.stderr)
        return EXIT_STEP_REFUSED
    return reads.after(outcomes)


def read_command(app: App, args: argparse.Namespace) -> int:
    if _git_inbox(args) and app.ports.reads is not None:
        return _git_inbox_read(app, args, app.ports.reads)
    me = _me_or_refuse(app, args)
    if isinstance(me, int):
        return me
    code = EXIT_OK
    for message_id in args.message_ids:
        try:
            stored, receipt = lifecycle.mark_read(app.store, message_id, me)
        except lifecycle.StepRefused as exc:
            code = _step_refused(args, "read", exc)
            continue
        defaults.clear_notice(app.config.state_path, me.slug, message_id)
        text = stored.envelope.body
        unproved = bool(missing_approval_proof(stored.envelope.re, text))
        rendered = mark_if_unproved(
            stored.envelope.re,
            text,
            f"--- {message_id} from {stored.envelope.from_}: "
            f"{stored.envelope.re}\n{text}" + ("" if receipt else "(already read)"),
        )
        record = {
            **_envelope_record(stored.envelope),
            "body": text,
            "receipt": receipt,
            "unproved_approval": unproved,
        }
        _emit(args, record, rendered)
    return code


def _write_receipts(app: App, args: argparse.Namespace, records: list[Any]) -> int:
    """Commit `records` in one commit and print each one's check; a commit that did not land
    leaves them pending for the next writer (exit 1)."""
    sink = hosted.hooks(app).receipt_sink
    outcome = sink.commit(records)
    show = f"git show {app.config.remote}/{sink.ref.removeprefix('refs/heads/')}:"
    written = []
    for record in records:
        path = rc.receipt_path(record.message_id, record.recipient, record.event, app.config.layout)
        written.append(
            {
                "event": record.event,
                "message_id": record.message_id,
                "recipient": record.recipient,
                "path": path,
                "verify": show + path,
            }
        )
    result = {
        "ok": outcome.ok,
        "receipts": written,
        "pending": outcome.pending,
        "reason": outcome.reason,
    }
    if not outcome.ok:
        _emit(
            args,
            result,
            f"{PROGRAM}: receipt pending ({outcome.reason}); the notifier retries it",
            error=True,
        )
        return EXIT_FAILED
    lines = [
        f"{w['event']} {w['message_id']} for {w['recipient']}; verify: {w['verify']}"
        for w in written
    ]
    _emit(args, result, "\n".join(lines))
    return EXIT_OK


def _git_inbox_lifecycle(app: App, args: argparse.Namespace, verb: str) -> int:
    """`take`, `settle` or `confirm` in the `hosted` dialect (`git_inbox.hosted`)."""
    disagreements: list[tuple[str, Any]] = []
    try:
        if verb == "take":
            records = hosted.take(
                app, args.message_id, only=tuple(args.action or ()), keep_status=args.keep_status
            )
        elif verb == "settle":
            records = hosted.settle(
                app,
                args.message_id,
                only=tuple(args.action or ()),
                left_unassigned=args.left_unassigned,
            )
        else:
            records, disagreements = hosted.confirm(app, args.message_id)
    except SendRefused as exc:
        return _send_refused(args, exc)
    except lifecycle.StepRefused as exc:
        return _step_refused(args, verb, exc, app, args.message_id)
    written = _write_receipts(app, args, records)
    if written != EXIT_OK:
        return written
    code = hosted.hooks(app).after_receipts.after(verb, records)
    if not disagreements:
        return code
    for recipient, found in disagreements:
        print(
            f"{PROGRAM}: confirm refused at store: {found['action']} taken by {recipient}: "
            f"{found['field']} is {found['found'] or 'empty'}, not {found['expected']}",
            file=sys.stderr,
        )
    return EXIT_STEP_REFUSED


def take_command(app: App, args: argparse.Namespace) -> int:
    if _git_inbox(args):
        return _git_inbox_lifecycle(app, args, "take")
    me = _me_or_refuse(app, args)
    if isinstance(me, int):
        return me
    try:
        location = lifecycle.take(
            app.store,
            args.message_id,
            me,
            app.ports,
            only=tuple(args.action or ()),
            keep_status=args.keep_status,
        )
    except lifecycle.StepRefused as exc:
        return _step_refused(args, "take", exc, app, args.message_id)
    _emit(
        args,
        {"state": "taken", "id": args.message_id, "receipt": location},
        f"taken {args.message_id}; the sender confirms with `{PROGRAM} confirm {args.message_id}`",
    )
    return EXIT_OK


def settle_command(app: App, args: argparse.Namespace) -> int:
    if _git_inbox(args):
        return _git_inbox_lifecycle(app, args, "settle")
    me = _me_or_refuse(app, args)
    if isinstance(me, int):
        return me
    try:
        location = lifecycle.settle(
            app.store,
            args.message_id,
            me,
            app.ports,
            only=tuple(args.action or ()),
            left_unassigned=args.left_unassigned,
        )
    except lifecycle.StepRefused as exc:
        return _step_refused(args, "settle", exc, app, args.message_id)
    defaults.clear_notice(app.config.state_path, me.slug, args.message_id)
    _emit(
        args,
        {"state": "settled", "id": args.message_id, "receipt": location},
        f"settled {args.message_id}; its actions need nothing from {me}",
    )
    return EXIT_OK


def whoami_command(app: App, args: argparse.Namespace) -> int:
    me = _me_or_refuse(app, args)
    if isinstance(me, int):
        return me
    _emit(args, {"slug": me.slug, "machine": me.machine}, str(me))
    return EXIT_OK


def confirm_command(app: App, args: argparse.Namespace) -> int:
    if _git_inbox(args):
        return _git_inbox_lifecycle(app, args, "confirm")
    me = _me_or_refuse(app, args)
    if isinstance(me, int):
        return me
    try:
        outcomes = lifecycle.confirm(app.store, args.message_id, me, app.ports)
    except lifecycle.StepRefused as exc:
        return _step_refused(args, "confirm", exc, app, args.message_id)
    refused = [o for o in outcomes if o.field]
    for outcome in outcomes:
        _emit(
            args,
            {"recipient": outcome.recipient, "event": outcome.event, "field": outcome.field},
            f"{outcome.event} {outcome.recipient}"
            + (f" ({outcome.field})" if outcome.field else ""),
        )
    return EXIT_STEP_REFUSED if refused else EXIT_OK


def watch_command(app: App, args: argparse.Namespace) -> int:
    watcher = Watcher(store=app.store, config=app.config, ports=app.ports, drain=app.core.drain)
    if not app.config.host:
        return _refuse(args, "host-unresolved", "set `host` in git-inbox.toml or GIT_INBOX_HOST")

    def report(poll: Any) -> None:
        _emit(
            args,
            {
                "remote": poll.remote,
                "delivered": poll.delivered,
                "resent": poll.resent,
                "outcomes": poll.outcomes,
            },
            f"remote: {poll.remote}; delivered {len(poll.delivered)}"
            + (f"; resent {', '.join(poll.resent)}" if poll.resent else "")
            + (f"; {poll.delivery_reason}" if poll.delivery_reason else ""),
        )

    interval = args.interval if args.interval else app.config.poll_s
    daemon.run(
        watcher,
        interval_s=max(interval, 0.0),
        max_polls=1 if args.once else args.polls,
        on_poll=report,
    )
    return EXIT_OK


def register_command(app: App, args: argparse.Namespace) -> int:
    slug = args.name or app.ports.need("sessions").current()
    if not slug:
        return _refuse(args, "session-unresolved", f"pass --name or set {defaults.SESSION_ENV}")
    directory = defaults.FileSessionDirectory(app.config.state_path, app.env)
    try:
        path = directory.register(slug, client=args.client, pid=args.pid)
    except ValueError as exc:
        return _refuse(args, "bad-session-name", str(exc))
    _emit(args, {"slug": slug, "path": str(path)}, f"registered {slug}@{app.config.host or '?'}")
    return EXIT_OK


def notices_command(app: App, args: argparse.Namespace) -> int:
    slug = args.session or app.ports.need("sessions").current()
    if not slug:
        return EXIT_OK
    notices = defaults.pending_notices(app.config.state_path, slug)
    if args.json:
        print(json.dumps(notices))
    elif notices:
        print(f"{PROGRAM}: {len(notices)} message(s) for {slug}:")
        for notice in notices:
            print(
                f"- {notice['id']} from {notice['from']}: {notice['re']} "
                f"(read it: {PROGRAM} read {notice['id']})"
            )
    return EXIT_OK


def build_parser(config: Config = config_mod.DEFAULTS) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split("\n")[0])
    parser.add_argument("--version", action="version", version=f"git-inbox {__version__}")
    parser.add_argument("--repo", type=Path, default=None, help="the git checkout (default: cwd)")
    sub = parser.add_subparsers(dest="verb", required=True, metavar="{" + ",".join(VERBS) + "}")

    def verb(name: str, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true")
        return p

    p = verb("send", "send a message")
    p.add_argument("--to", action="append", required=True)
    p.add_argument("--re", required=True)
    body = p.add_mutually_exclusive_group(required=True)
    body.add_argument("--body")
    body.add_argument("--body-file")
    p.add_argument("--action", action="append", default=[])
    p.add_argument("--allow-assigned", action="store_true")
    p.add_argument("--id")
    p.add_argument("--deny-pattern-file")
    p.add_argument("--allow-unknown-machine", action="store_true")
    p.add_argument(
        "--allow-unknown-session",
        action="store_true",
        help="skip the addressee check (needs an `addressees` adapter to mean anything)",
    )
    p.add_argument(
        "--broadcast-reason",
        metavar="REASON",
        help="why a wildcard --to cannot be addressed; one of `broadcast_reasons` when set",
    )
    p.add_argument(
        "--published-head",
        metavar="HASH",
        help="the task-store head your own publish landed, passed to the action provider",
    )
    p.add_argument("--dry-run", action="store_true")

    p = verb("parse", "parse message files, or every message on the fetched inbox refs")
    p.add_argument("files", nargs="*")
    p.add_argument(
        "--source",
        choices=(inbox_source(config), SOURCE_MAIN),
        help="read the fetched inbox refs, or the remote's main branch",
    )
    p.add_argument("--to-slug", help="with --source, only this recipient's directory")
    p.add_argument(
        "--since-hours",
        type=float,
        help="with --source, only files whose name stamp is at most this many hours old",
    )

    p = verb("match", "show which sessions an address list reaches on a machine")
    p.add_argument("--to", action="append", required=True)
    p.add_argument("--machine")
    p.add_argument("--live")
    p.add_argument("--registered")

    verb("inbox", "list the messages addressed to this session")

    p = verb("status", "show each recipient's state for one message")
    p.add_argument("message_id")

    for name in ("read", "mark-read"):
        p = verb(name, "print messages and record that this session read them")
        p.add_argument("message_ids", nargs="+")

    p = verb("take", "take a message's actions after reading it")
    p.add_argument("message_id")
    p.add_argument(
        "--action",
        action="append",
        metavar="ID@REPO",
        help="take only this action (repeatable; default: every action)",
    )
    p.add_argument(
        "--keep-status",
        action="store_true",
        help="for an action you already hold: record its status as it is, unchanged",
    )

    p = verb("settle", "return a read message whose actions need nothing from you")
    p.add_argument("message_id")
    p.add_argument(
        "--action",
        action="append",
        metavar="ID@REPO",
        help="settle only this action (repeatable; default: every action)",
    )
    p.add_argument(
        "--left-unassigned",
        metavar="REASON",
        help="settle unassigned actions deliberately left so, recording REASON",
    )

    p = verb("confirm", "as the sender, confirm a recipient's take")
    p.add_argument("message_id")

    p = verb("watch", "run the watcher: fetch, match and write notices")
    p.add_argument("--once", action="store_true")
    p.add_argument("--polls", type=int, default=None)
    p.add_argument("--interval", type=float, default=None)

    p = verb("register", "register this session so the watcher can deliver to it")
    p.add_argument("--name")
    p.add_argument("--client", default="")
    p.add_argument("--pid", type=int, default=None)

    p = verb("notices", "print this session's undelivered notices (the plugin hook runs this)")
    p.add_argument("--session")

    verb("whoami", "print the address this session sends as")
    return parser


HANDLERS = {
    "send": send_command,
    "parse": parse_command,
    "match": match_command,
    "inbox": inbox_command,
    "status": status_command,
    "read": read_command,
    "mark-read": read_command,
    "take": take_command,
    "settle": settle_command,
    "confirm": confirm_command,
    "watch": watch_command,
    "register": register_command,
    "notices": notices_command,
    "whoami": whoami_command,
}


def _preloaded_config(argv: Sequence[str], env: Mapping[str, str]) -> Config:
    """The config before the arguments are parsed, which names the program and the `--source`
    choices; a config that cannot load is reported after parsing, by `build_app`."""
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--repo", type=Path, default=None)
    try:
        known, _rest = pre.parse_known_args(argv)
        return config_mod.load(_toplevel(known.repo or Path.cwd()), env=env)
    except (SystemExit, config_mod.ConfigError):
        return config_mod.DEFAULTS


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    config = _preloaded_config(argv, env)
    parser = build_parser(config)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0) if exc.code in (0, None) else EXIT_USAGE
    args.dialect = dialect(config)
    repo = _toplevel(args.repo or Path.cwd())
    try:
        app = build_app(repo, env)
    except (config_mod.ConfigError, ValueError, ImportError, AttributeError) as exc:
        print(f"{PROGRAM}: {exc}", file=sys.stderr)
        return EXIT_FAILED
    try:
        return HANDLERS[args.verb](app, args)
    except StoreReadError as exc:
        print(f"{PROGRAM}: store read failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except LedgerUnreadable as exc:
        print(f"{PROGRAM}: {exc}; the watcher stopped", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
