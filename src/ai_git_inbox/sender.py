"""Append files to `<inbox_ref_prefix><machine>` by plumbing and push them as a fast-forward.

`hash-object`, `mktree`, `commit-tree` and `push` only, so the checkout keeps its HEAD, index and
working tree untouched. No force flag exists on any path. A raced push re-fetches and retries
within the attempt budget; a push that did not land is checked against the remote tip before it
is reported unsent, because it may have landed from elsewhere.

A host adapts the sender with fields rather than a subclass: `refuse` vetoes a body before any git
call, `lock_name` names the send-lock file other senders on the checkout share, `budget` reads the
attempt and lock-wait bounds on every send, `push_observer` wraps the push, and `log_prefix`
starts every log line.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import random
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ai_git_inbox.address import format_addresses
from ai_git_inbox.config import Layout
from ai_git_inbox.envelope import (
    DEFAULT_LAYOUT,
    Envelope,
    EnvelopeError,
    Message,
    parse_envelope,
    receipt_layout,
    retention_stamp,
    utcnow,
)
from ai_git_inbox.gitrun import GitResult, GitRunner, refusal_reason, run_git

DEFAULT_SEND_LOCK_TIMEOUT_S = 20.0
DEFAULT_SEND_PUSH_ATTEMPTS = 6
DEFAULT_SEND_LOCK_NAME = "ai-git-inbox-send"
_SEND_LOCK_POLL_S = 0.05
_SEND_RETRY_BASE_S = 0.2
_SEND_RETRY_CAP_S = 4.0
_TREE_MODE = "040000"
_BLOB_MODE = "100644"


@dataclass(frozen=True)
class SendOutcome:
    """The remote's state after a send. `sent` only when the files are on the remote tip."""

    sent: bool
    id: str
    path: str
    ref: str
    commit: str = ""
    parent: str = ""
    recipients: str = ""
    reason: str = ""
    dropped: tuple[str, ...] = ()
    verify: str = ""

    def as_record(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "id": self.id,
            "path": self.path,
            "ref": self.ref,
            "commit": self.commit,
            "parent": self.parent,
            "recipients": self.recipients,
            "reason": self.reason,
            "dropped": list(self.dropped),
            "verify": self.verify,
        }


@dataclass(frozen=True)
class SendBudget:
    """The bounds one send runs under: total push attempts and the send-lock wait."""

    push_attempts: int = DEFAULT_SEND_PUSH_ATTEMPTS
    lock_timeout_s: float = DEFAULT_SEND_LOCK_TIMEOUT_S


#: `(sender, files, commit, parent)` -> a context the push runs inside.
PushObserver = Callable[["InboxSender", Mapping[str, str], str, str], AbstractContextManager[Any]]


class GitFailure(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class _ReadRefContended(GitFailure):
    """A fetch raced another writer of the shared local read ref."""


class _RemoteTipChanged(_ReadRefContended):
    """The fetched remote tip changed before its commit was available."""


_PUSH_REJECTION = re.compile(
    r"^\s*!\s+\[(rejected|remote rejected)\]\s+[^\n]+? -> \S+ \((.*)\)\s*$", re.MULTILINE
)
_REF_LOCK_REASON = re.compile(
    r"(?:cannot lock ref\b|failed to lock\b|reference already exists\b|is at \S+ but expected \S+)"
)
_REF_COMPARE_MISMATCH = re.compile(r"(?:is at \S+ but expected \S+|reference already exists)")
_PERMANENT_REFUSAL = re.compile(
    r"\b(?:permission denied|operation not permitted|protected branch|hook declined)\b",
    re.IGNORECASE,
)


def retryable_push(result: GitResult, ref: str) -> bool:
    match = _PUSH_REJECTION.search(result.err)
    if match is None:
        return False
    status, reason = match.groups()
    if status == "rejected":
        return reason in {"non-fast-forward", "fetch first"}
    if reason == "incorrect old value provided":
        return not _PERMANENT_REFUSAL.search(result.err)
    if reason == "failed to update ref":
        prefix = f"remote: error: cannot lock ref '{ref}'"
        return any(
            line.startswith(prefix) and not _PERMANENT_REFUSAL.search(line)
            for line in result.err.splitlines()
        )
    return bool(_REF_LOCK_REASON.match(reason) and not _PERMANENT_REFUSAL.search(reason))


def _parents(path: str) -> Iterator[str]:
    while "/" in path:
        path = path.rpartition("/")[0]
        yield path


def _unchanged_trees(
    before: Mapping[str, str], after: Mapping[str, str], trees: Mapping[str, str]
) -> dict[str, str]:
    """The tip's directories a rebuild of `after` would write byte for byte, keyed by path."""
    occupied = {parent for path in before for parent in _parents(path)}
    dirty = {
        parent
        for path in before.keys() | after.keys()
        if before.get(path) != after.get(path)
        for parent in _parents(path)
    }
    for path in trees:
        if path not in occupied:
            dirty.add(path)
            dirty.update(_parents(path))
    return {path: oid for path, oid in trees.items() if path not in dirty}


@dataclass
class InboxSender:
    repo: Path
    machine: str
    remote: str = "origin"
    ref_prefix: str = "refs/heads/ai-git-inbox/"
    read_namespace: str = "refs/ai-git-inbox/"
    retention_days: int | None = 30
    layout: Layout = DEFAULT_LAYOUT
    subject_prefix: str = "ai-git-inbox"
    trailers: tuple[str, ...] = ()
    push_attempts: int = DEFAULT_SEND_PUSH_ATTEMPTS
    lock_timeout_s: float = DEFAULT_SEND_LOCK_TIMEOUT_S
    #: Each git call's bound, passed to `runner` as `timeout_s`; None passes none, so an injected
    #: runner keeps its own timing.
    git_timeout_s: float | None = None
    runner: GitRunner = run_git
    log: Callable[[str], None] = field(default=lambda _message: None)
    sleep: Callable[[float], None] = time.sleep
    random: Callable[[], float] = random.random
    #: The body cap a copy already on the tip is parsed with; None reads any size.
    max_bytes: int | None = None
    #: `<git-common-dir>/<lock_name>-<key>.lock`; senders sharing the name exclude each other.
    lock_name: str = DEFAULT_SEND_LOCK_NAME
    #: Called on every send; None keeps `push_attempts` and `lock_timeout_s`.
    budget: Callable[[], SendBudget] | None = None
    #: The joined text of every file to commit -> a refusal reason, or None to send.
    refuse: Callable[[str], str | None] | None = None
    push_observer: PushObserver | None = None
    log_prefix: str = "send"

    @property
    def ref(self) -> str:
        return f"{self.ref_prefix}{self.machine}"

    @property
    def read_ref(self) -> str:
        return f"{self.read_namespace}{self.machine}"

    def verify_command(self, path: str) -> str:
        return f"git show {self.remote}/{self.ref.removeprefix('refs/heads/')}:{path}"

    def _git(self, args: list[str], stdin: str | None = None) -> GitResult:
        if self.git_timeout_s is None:
            return self.runner(args, self.repo, stdin)
        return self.runner(args, self.repo, stdin, timeout_s=self.git_timeout_s)

    def _need(self, args: list[str], what: str, stdin: str | None = None) -> str:
        result = self._git(args, stdin)
        if result.rc != 0:
            raise GitFailure(f"{what}-failed ({refusal_reason(result)})")
        return result.out

    def fetch_tip(
        self, lock_timeout_s: float = DEFAULT_SEND_LOCK_TIMEOUT_S, *, update_read_ref: bool = True
    ) -> str:
        """Fetch the remote tip without holding the shared lock over network calls."""
        listed = self._git(["ls-remote", self.remote, self.ref])
        if listed.rc != 0:
            raise GitFailure(f"remote-unreachable ({refusal_reason(listed)})")
        if not listed.out:
            if update_read_ref:
                # Honor the sender lock even before the remote ref has been created.
                with self._send_lock(lock_timeout_s):
                    pass
            return ""
        tip = listed.out.split()[0]
        if [tip, self.ref] in [line.split() for line in listed.out.splitlines()]:
            retained = self._git(
                ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                stdin=f"{self.read_ref}\n",
            )
            if retained.rc == 0 and retained.out.strip() == f"{tip} commit":
                if not update_read_ref:
                    return tip
                with self._send_lock(lock_timeout_s):
                    current = self._git(["rev-parse", "--verify", "--quiet", self.read_ref])
                    if current.rc == 0 and current.out.strip() == tip:
                        return tip
        fetched = self._git(
            ["fetch", "--quiet", "--no-write-fetch-head", "--refmap=", self.remote, self.ref]
        )
        if fetched.rc != 0:
            reason = f"fetch-failed ({refusal_reason(fetched)})"
            contended = (
                f"cannot lock ref '{self.read_ref}'",
                f"fetching ref {self.read_ref} failed: reference already exists",
            )
            if any(m in fetched.err for m in contended) and not _PERMANENT_REFUSAL.search(
                fetched.err
            ):
                raise _ReadRefContended(reason)
            raise GitFailure(reason)
        available = self._git(["cat-file", "-e", f"{tip}^{{commit}}"])
        if available.rc != 0:
            if "not a valid object name" in available.err.lower():
                raise _RemoteTipChanged("remote ref changed before its advertised tip was fetched")
            raise GitFailure(f"tip-check-failed ({refusal_reason(available)})")
        if update_read_ref:
            for delay in (0.0, 0.05, 0.1):
                if delay:
                    self.sleep(delay)
                with self._send_lock(lock_timeout_s):
                    current = self._git(["rev-parse", "--verify", "--quiet", self.read_ref])
                    if current.rc not in (0, 1):
                        raise GitFailure(f"read-ref-failed ({refusal_reason(current)})")
                    old = current.out.strip() if current.rc == 0 else ""
                    if old and (
                        old == tip or self._git(["merge-base", "--is-ancestor", old, tip]).rc != 0
                    ):
                        break
                    updated = self._git(["update-ref", self.read_ref, tip, old])
                    if updated.rc == 0:
                        break
                    reason = f"read-ref-update-failed ({refusal_reason(updated)})"
                    if not _REF_LOCK_REASON.search(updated.err) or _PERMANENT_REFUSAL.search(
                        updated.err
                    ):
                        raise GitFailure(reason)
                    if delay == 0.1:
                        raise _ReadRefContended(reason)
        return tip

    def landed_envelope(self, path: str) -> Envelope | None:
        """The message at `path` on the remote's current tip; None when absent or unreadable."""
        try:
            tip = self.fetch_tip(update_read_ref=False)
        except GitFailure:
            return None
        if not tip:
            return None
        shown = self._git(["show", f"{tip}:{path}"])
        if shown.rc != 0:
            return None
        try:
            return parse_envelope(
                shown.out, path=path, source="forward", max_bytes=self.max_bytes, layout=self.layout
            )
        except EnvelopeError:
            return None

    def tip_tree(self, tip: str) -> tuple[dict[str, str], dict[str, str]]:
        """`(blobs, trees)`: every file's blob and every directory's tree object on `tip`."""
        if not tip:
            return {}, {}
        listing = self._need(["ls-tree", "-r", "-t", "-z", "--full-tree", tip], "ls-tree")
        blobs: dict[str, str] = {}
        trees: dict[str, str] = {}
        for entry in listing.split("\0"):
            if not entry:
                continue
            meta, _, path = entry.partition("\t")
            mode, kind, oid = meta.split()
            if kind == "tree" and mode == _TREE_MODE:
                trees[path] = oid
            elif kind == "blob" and mode == _BLOB_MODE:
                blobs[path] = oid
            else:
                raise GitFailure(f"unexpected-tree-entry ({mode} {kind} {path})")
        return blobs, trees

    def _write_tree(
        self, blobs: Mapping[str, str], reuse: Mapping[str, str], prefix: str = ""
    ) -> str:
        """Build the nested tree bottom-up, reusing each untouched directory's tree object."""
        if prefix in reuse:
            return reuse[prefix]
        files: list[tuple[str, str]] = []
        subdirs: dict[str, dict[str, str]] = {}
        for path, oid in blobs.items():
            head, sep, rest = path.partition("/")
            if sep:
                subdirs.setdefault(head, {})[rest] = oid
            else:
                files.append((head, oid))
        lines = [f"{_BLOB_MODE} blob {oid}\t{name}" for name, oid in files]
        lines += [
            f"{_TREE_MODE} tree "
            f"{self._write_tree(children, reuse, f'{prefix}/{name}' if prefix else name)}\t{name}"
            for name, children in subdirs.items()
        ]
        return self._need(
            ["mktree", "-z"], "mktree", "".join(f"{line}\0" for line in sorted(lines))
        )

    def _relaid(self, blobs: Mapping[str, str]) -> dict[str, str]:
        relaid = {p: oid for p, oid in blobs.items() if receipt_layout(p, self.layout) == p}
        for path, oid in blobs.items():
            relaid.setdefault(receipt_layout(path, self.layout), oid)
        return relaid

    def _attempt(
        self,
        files: Mapping[str, str],
        *,
        subject: str,
        now: dt.datetime,
        rename: Callable[[str], str] | None,
        message_id: str | None = None,
        lock_timeout_s: float = DEFAULT_SEND_LOCK_TIMEOUT_S,
    ) -> tuple[str, str, tuple[str, ...], list[str], GitResult | None]:
        """One build and push. The push is None when the rebuilt tree equals the tip's."""
        for delay in (0.0, 0.05, 0.1):
            if delay:
                self.sleep(delay)
            try:
                parent = self.fetch_tip(lock_timeout_s)
                break
            except _RemoteTipChanged:
                if delay == 0.1:
                    raise
        if message_id and parent and (held := self._id_paths(parent, message_id, files)):
            return self._confirm_unchanged(parent, held, lock_timeout_s)
        blobs, trees = self.tip_tree(parent)
        before = dict(blobs)
        blobs = self._relaid(blobs)
        cutoff = (
            now - dt.timedelta(days=self.retention_days)
            if self.retention_days is not None
            else None
        )
        dropped = tuple(
            sorted(
                path
                for path in blobs
                if cutoff is not None
                and (stamp := retention_stamp(path, self.layout)) is not None
                and stamp < cutoff
            )
        )
        for path in dropped:
            del blobs[path]
        written: list[str] = []
        for path, text in files.items():
            oid = self._need(["hash-object", "-w", "--stdin"], "hash-object", text)
            target = path
            while target in blobs and rename is not None and blobs[target] != oid:
                target = rename(target)
            if target in blobs:
                continue
            blobs[target] = oid
            written.append(target)
        if parent and blobs == before:
            return self._confirm_unchanged(parent, written, lock_timeout_s)
        tree = self._write_tree(blobs, _unchanged_trees(before, blobs, trees))
        args = ["commit-tree", tree]
        if parent:
            args += ["-p", parent]
        args += ["-m", subject]
        if self.trailers:
            args += ["-m", "\n".join(self.trailers)]
        commit = self._need(args, "commit-tree")
        observed = (
            self.push_observer(self, files, commit, parent) if self.push_observer else nullcontext()
        )
        # The remote checks fast-forward atomically. A long push or its pre-push hooks must
        # not prevent another sender from fetching and trying its own candidate.
        with observed:
            pushed = self._git(["push", "--quiet", self.remote, f"{commit}:{self.ref}"])
        if pushed.rc == 0:
            # Git's compare-and-swap refuses to overwrite a concurrently advanced read ref.
            for delay in (0.0, 0.05, 0.1):
                if delay:
                    self.sleep(delay)
                updated = self._git(["update-ref", self.read_ref, commit, parent])
                if (
                    updated.rc == 0
                    or not _REF_LOCK_REASON.search(updated.err)
                    or _PERMANENT_REFUSAL.search(updated.err)
                    or _REF_COMPARE_MISMATCH.search(updated.err)
                ):
                    break
            if updated.rc != 0:
                caught_up = False
                if _REF_COMPARE_MISMATCH.search(updated.err):
                    current = self._git(["rev-parse", "--verify", "--quiet", self.read_ref])
                    if current.rc == 0:
                        current_tip = current.out.strip()
                        caught_up = (
                            current_tip == commit
                            or self._git(["merge-base", "--is-ancestor", commit, current_tip]).rc
                            == 0
                        )
                if not caught_up:
                    self.log(
                        f"{self.log_prefix}: read-ref update deferred ({refusal_reason(updated)})"
                    )
        return commit, parent, dropped, written, pushed

    def _confirm_unchanged(
        self, parent: str, written: list[str], lock_timeout_s: float
    ) -> tuple[str, str, tuple[str, ...], list[str], GitResult | None]:
        # Preserve the lock's exclusion contract without holding it during network I/O.
        with self._send_lock(lock_timeout_s):
            pass
        remote = self._git(["ls-remote", self.remote, self.ref])
        if remote.rc != 0:
            raise GitFailure(f"remote-unreachable ({refusal_reason(remote)})")
        if remote.out.split()[:1] != [parent]:
            rejected = GitResult(
                rc=1, err=f" ! [rejected]        {parent} -> {self.ref} (non-fast-forward)\n"
            )
            return parent, parent, (), written, rejected
        return parent, parent, (), written, None

    def _id_paths(self, tip: str, message_id: str, files: Mapping[str, str]) -> list[str]:
        """The paths on `tip`, in the directories of `files`, whose envelope id is `message_id`."""
        directories = sorted({path.rpartition("/")[0] for path in files})
        found = self._git(["grep", "-l", "-F", "-e", f"ID: {message_id}", tip, "--", *directories])
        if found.rc == 1:
            return []
        if found.rc != 0:
            raise GitFailure(f"grep-failed ({refusal_reason(found)})")
        held = []
        for line in found.out.splitlines():
            path = line.removeprefix(f"{tip}:")
            shown = self._need(["show", f"{tip}:{path}"], "show")
            try:
                envelope = parse_envelope(
                    shown, path=path, source="send", max_bytes=self.max_bytes, layout=self.layout
                )
            except EnvelopeError:
                continue
            if envelope.id == message_id:
                held.append(path)
        return held

    def _landed(
        self, files: Mapping[str, str], rename: Callable[[str], str] | None, message_id: str | None
    ) -> tuple[str, tuple[str, ...]]:
        """The remote commit that already holds every one of `files`, and their paths; else ""."""
        if not files:
            return "", ()
        try:
            tip = self.fetch_tip(update_read_ref=False)
            if not tip:
                return "", ()
            paths = (self._id_paths(tip, message_id, files) if message_id else []) or (
                self._blob_paths(tip, files, rename)
            )
            if not paths:
                return "", ()
            landed = self._need(["log", "-1", "--format=%H", tip, "--", *paths], "log")
        except GitFailure:
            return "", ()
        return landed or tip, tuple(paths)

    def _blob_paths(
        self, tip: str, files: Mapping[str, str], rename: Callable[[str], str] | None
    ) -> list[str]:
        blobs, _ = self.tip_tree(tip)
        paths: list[str] = []
        for path, text in files.items():
            if rename is None:
                if path not in blobs:
                    return []
                paths.append(path)
                continue
            oid = self._need(["hash-object", "--stdin"], "hash-object", text)
            found, candidate = None, path
            while found is None and candidate in blobs:
                found = candidate if blobs[candidate] == oid else None
                candidate = rename(candidate)
            if found is None:
                return []
            paths.append(found)
        return paths

    @contextmanager
    def _send_lock(self, timeout_s: float) -> Iterator[None]:
        if os.name == "nt":
            yield
            return
        import fcntl

        common_dir = self._need(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"], "send-lock"
        )
        key = hashlib.sha256(f"{self.remote}\0{self.ref}".encode()).hexdigest()
        lock = Path(common_dir) / f"{self.lock_name}-{key}.lock"
        try:
            fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError as exc:
            raise GitFailure(f"send-lock-failed ({type(exc).__name__})") from exc
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise GitFailure(f"send-lock-timeout on {self.ref}") from None
                    time.sleep(min(_SEND_LOCK_POLL_S, remaining))
            yield
        finally:
            os.close(fd)

    def _send_locked(
        self,
        files: Mapping[str, str],
        *,
        subject: str,
        now: dt.datetime,
        rename: Callable[[str], str] | None,
        outcome: Callable[..., SendOutcome],
        message_id: str | None = None,
    ) -> SendOutcome:
        """Build and push outside the send lock; serialize shared-ref fetches.

        `refuse` reads the files before any git call. A failure, a lock timeout included, reads
        the remote before it reports unsent: another sender may have landed the same files.
        """
        refused = self.refuse("\n".join(files.values())) if self.refuse is not None else None
        if refused is not None:
            self.log(f"{self.log_prefix} unsent: {refused}")
            return outcome(sent=False, reason=refused)
        budget = (
            self.budget()
            if self.budget is not None
            else SendBudget(self.push_attempts, self.lock_timeout_s)
        )
        try:
            return self._push_loop(
                files,
                subject=subject,
                now=now,
                rename=rename,
                outcome=outcome,
                attempts=budget.push_attempts,
                lock_timeout_s=budget.lock_timeout_s,
                message_id=message_id,
            )
        except GitFailure as exc:
            if landed := self._landed_outcome(files, rename, message_id, outcome, exc.reason):
                return landed
            self.log(f"{self.log_prefix} unsent: {exc.reason}")
            return outcome(sent=False, reason=exc.reason)

    def _landed_outcome(
        self,
        files: Mapping[str, str],
        rename: Callable[[str], str] | None,
        message_id: str | None,
        outcome: Callable[..., SendOutcome],
        reason: str,
    ) -> SendOutcome | None:
        landed, paths = self._landed(files, rename, message_id)
        if not landed:
            return None
        self.log(f"{self.log_prefix}: {reason}, but already on {self.ref} at {landed}")
        return outcome(sent=True, commit=landed, written=paths)

    def _push_loop(
        self,
        files: Mapping[str, str],
        *,
        subject: str,
        now: dt.datetime,
        rename: Callable[[str], str] | None,
        outcome: Callable[..., SendOutcome],
        attempts: int,
        lock_timeout_s: float,
        message_id: str | None = None,
    ) -> SendOutcome:
        def already_landed(reason: str) -> SendOutcome | None:
            return self._landed_outcome(files, rename, message_id, outcome, reason)

        def unpushed(reason: str, **extra: Any) -> SendOutcome:
            if landed := already_landed(reason):
                return landed
            self.log(f"{self.log_prefix} unsent: {reason}")
            return outcome(sent=False, reason=reason, **extra)

        delay = _SEND_RETRY_BASE_S
        attempts = max(1, attempts)
        previous_rejection = ""
        for attempt in range(1, attempts + 1):
            try:
                commit, parent, dropped, written, pushed = self._attempt(
                    files,
                    subject=subject,
                    now=now,
                    rename=rename,
                    message_id=message_id,
                    lock_timeout_s=lock_timeout_s,
                )
            except _ReadRefContended:
                raise
            else:
                if pushed is None or pushed.rc == 0:
                    # Nothing to push after a rejection: a rival may have landed these files.
                    if (
                        pushed is None
                        and previous_rejection
                        and (landed := already_landed(previous_rejection))
                    ):
                        return landed
                    return outcome(
                        sent=True,
                        commit=commit,
                        parent=parent,
                        dropped=dropped,
                        written=tuple(written),
                    )
                reason = refusal_reason(pushed)
                if not retryable_push(pushed, self.ref):
                    return unpushed(f"push-failed ({reason})", commit=commit, parent=parent)
                if attempt == attempts:
                    return unpushed(
                        f"push-rejected-non-fast-forward after {attempts} attempts on "
                        f"{self.ref} ({reason})",
                        commit=commit,
                        parent=parent,
                    )
                previous_rejection = reason
            self.log(
                f"{self.log_prefix}: {self.ref} moved under us (attempt {attempt}); "
                f"re-fetching ({reason})"
            )
            self.sleep(delay * (1 + self.random()))
            delay = min(delay * 2, _SEND_RETRY_CAP_S)
        raise AssertionError("send needs at least one attempt")

    def send(self, message: Message, *, now: dt.datetime | None = None) -> SendOutcome:
        """Commit and push one message; each path collision appends the id's suffix again."""
        recipients = format_addresses(message.envelope.to)
        suffix = message.envelope.id.rsplit("-", 1)[-1]

        def outcome(*, written: tuple[str, ...] = (), **fields: Any) -> SendOutcome:
            path = written[0] if written else message.path
            return SendOutcome(
                id=message.envelope.id,
                path=path,
                ref=self.ref,
                recipients=recipients,
                verify=self.verify_command(path) if fields.get("sent") else "",
                **fields,
            )

        return self._send_locked(
            {message.path: message.text},
            subject=f"{self.subject_prefix}: {message.envelope.id}",
            now=now or utcnow(),
            rename=lambda path: path.removesuffix(".md") + f"-{suffix}.md",
            outcome=outcome,
            message_id=message.envelope.id,
        )

    def commit_files(
        self, files: Mapping[str, str], *, subject: str, now: dt.datetime | None = None
    ) -> SendOutcome:
        """Add `files` to the tip; a path already there keeps its blob (first write wins)."""

        def outcome(*, written: tuple[str, ...] = (), **fields: Any) -> SendOutcome:
            return SendOutcome(id=subject, path=",".join(written), ref=self.ref, **fields)

        return self._send_locked(
            files, subject=subject, now=now or utcnow(), rename=None, outcome=outcome
        )
