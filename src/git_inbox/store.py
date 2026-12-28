"""The git store: the package's default `MessageStore`.

`put` is the plumbing sender, so a message lands on this host's own inbox ref exactly as the
sender writes it. Reads fetch every host's inbox ref into the private read namespace and walk
those trees; a fetch failure is recorded and the last fetched tips are still read.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from git_inbox import receipts as rc
from git_inbox import state as rs
from git_inbox.address import NAME_RE, WILDCARD, Address
from git_inbox.config import Config
from git_inbox.envelope import (
    EnvelopeError,
    Message,
    file_stamp,
    is_message_path,
    parse_envelope,
)
from git_inbox.gitrun import GitRunner, refusal_reason, run_git
from git_inbox.ports import (
    STATE_SENT,
    STATE_UNSENT,
    Capabilities,
    NotFound,
    PutOutcome,
    ReceiptOutcome,
    StoredMessage,
    StoreReadError,
)
from git_inbox.sender import InboxSender

STORE_NAME = "git"
#: Blobs one `git cat-file --batch` call reads.
BLOB_BATCH = 500
#: Receipt directories one `git ls-tree` call lists, kept short of any OS's argument limit.
PATHSPEC_BATCH = 200


def _batch_texts(data: bytes, blobs: list[str]) -> dict[str, str]:
    """`{blob: text}` from one `cat-file --batch` answer to `blobs`, in the order asked."""
    texts: dict[str, str] = {}
    position = 0
    for blob in blobs:
        end = data.find(b"\n", position)
        header = data[position:end].decode("utf-8", "replace").split() if end >= 0 else []
        if header == [blob, "missing"]:
            position = end + 1
            continue
        if len(header) != 3 or not header[2].isdigit() or end + 1 + int(header[2]) > len(data):
            raise StoreReadError(f"cat-file --batch answered {blob} with no readable object")
        start, stop = end + 1, end + 1 + int(header[2])
        body = data[start:stop].decode("utf-8", "replace").replace("\r\n", "\n")
        texts[blob] = body.strip() + "\n"
        position = stop + 1
    return texts


@dataclass(frozen=True)
class InboxFile:
    ref: str
    machine: str
    path: str
    blob: str


def addressed_to(envelope_to: tuple[Address, ...], recipient: Address) -> bool:
    """`recipient` is named directly, or covered by a `*@<host>` or `*@*` entry."""
    for address in envelope_to:
        machine_ok = address.machine in (recipient.machine, WILDCARD)
        if machine_ok and address.slug in (recipient.slug, WILDCARD):
            return True
    return False


@dataclass
class GitStore:
    repo: Path
    config: Config
    runner: GitRunner = run_git
    now: Any = field(default=lambda: dt.datetime.now(dt.UTC))
    name: str = STORE_NAME
    fetch_reason: str = ""
    fetched: bool = False

    @property
    def sender(self) -> InboxSender:
        cfg = self.config
        return InboxSender(
            repo=self.repo,
            machine=cfg.host,
            remote=cfg.remote,
            ref_prefix=cfg.inbox_ref_prefix,
            read_namespace=cfg.read_namespace,
            retention_days=cfg.retention_days,
            layout=cfg.layout,
            subject_prefix=cfg.commit_subject_prefix,
            trailers=cfg.commit_trailers,
            push_attempts=cfg.send_push_attempts,
            lock_timeout_s=float(cfg.send_lock_timeout_s),
            lock_name=cfg.send_lock_name,
            git_timeout_s=float(cfg.send_git_timeout_s),
            runner=self.runner,
        )

    def _git(self, args: list[str]) -> Any:
        return self.runner(args, self.repo, None, timeout_s=self.config.read_timeout_s)

    # Writes

    def put(self, message: Message) -> PutOutcome:
        if not self.config.host:
            raise ValueError("the git store needs this host's id to name its ref")
        outcome = self.sender.send(message, now=self.now())
        return PutOutcome(
            state=STATE_SENT if outcome.sent else STATE_UNSENT,
            id=outcome.id,
            location=outcome.path,
            route=outcome.ref,
            confirmation=outcome.commit if outcome.sent else "",
            reason=outcome.reason,
            verify=outcome.verify,
            detail={"dropped": list(outcome.dropped), "parent": outcome.parent},
        )

    @property
    def receipts_ref(self) -> str:
        return f"{self.config.inbox_ref_prefix}{self.config.host}"

    def commit(self, records: list[rs.RecipientRecord]) -> rc.WriteOutcome:
        """Commit `records` to this host's ref in one commit, through the pending set."""
        writer = rc.ReceiptWriter(
            sender=self.sender,
            state_dir=self.config.state_path,
            subject_prefix=self.config.receipts_subject_prefix,
        )
        return writer.commit(records, now=self.now())

    def put_receipt(
        self, message_id: str, recipient: str, event: str, detail: Mapping[str, Any]
    ) -> ReceiptOutcome:
        record = rc.build(
            message_id=message_id,
            recipient=recipient,
            event=event,
            at=rc.iso(self.now()),
            message_ref=str(detail.get("message_ref", "")),
            evidence=detail.get("evidence") or {},
        )
        outcome = self.commit([record])
        path = rc.receipt_path(message_id, recipient, event, self.config.layout)
        return ReceiptOutcome(
            written=outcome.ok, location=path, reason=outcome.reason, pending=outcome.pending
        )

    # Reads

    @property
    def also_fetched(self) -> list[tuple[str, str]]:
        """`fetch_also` as `(remote ref, local ref)` pairs; a malformed entry is ignored."""
        pairs = []
        for pair in self.config.fetch_also:
            remote_ref, sep, local_ref = pair.lstrip("+").partition(":")
            if sep and remote_ref and local_ref:
                pairs.append((remote_ref, local_ref))
        return pairs

    @property
    def also_read(self) -> dict[str, str]:
        """Each `fetch_also` local ref, named by its remote ref's last segment (`main`)."""
        return {local: remote.rsplit("/", 1)[-1] for remote, local in self.also_fetched}

    def fetch(self) -> str:
        """Fetch every inbox ref into the read namespace, plus `fetch_also`, in one call.

        "" on success, else the reason."""
        cfg = self.config
        result = self._git(
            [
                "fetch",
                "--quiet",
                "--prune",
                cfg.remote,
                f"+{cfg.inbox_ref_prefix}*:{cfg.read_namespace}*",
                *(f"+{remote}:{local}" for remote, local in self.also_fetched),
            ]
        )
        self.fetch_reason = "" if result.rc == 0 else refusal_reason(result)
        self.fetched = True
        return self.fetch_reason

    def ensure_fetched(self) -> None:
        if not self.fetched:
            self.fetch()

    def read_refs(self, *, find: bool = False) -> list[tuple[str, str]]:
        """`(ref, machine)` for every fetched inbox ref; a `fetch_also` ref carries its name.

        With `find`, each `find_also` ref that exists is listed too, named the same way."""
        also = self.also_read
        if find:
            also = {**also, **{ref: ref.rsplit("/", 1)[-1] for ref in self.config.find_also}}
        listed = self._git(
            ["for-each-ref", "--format=%(refname)", self.config.read_namespace, *also]
        )
        if listed.rc != 0:
            return []
        prefix = self.config.read_namespace
        return [
            (ref, also[ref] if ref in also else ref[len(prefix) :])
            for ref in listed.out.splitlines()
            if ref
        ]

    def _tree(self, ref: str) -> list[tuple[str, str]]:
        listed = self._git(["ls-tree", "-r", "-z", "--full-tree", ref])
        if listed.rc != 0:
            return []
        entries = []
        for entry in listed.out.split("\0"):
            if not entry:
                continue
            meta, _, path = entry.partition("\t")
            _mode, kind, oid = meta.split()
            if kind == "blob":
                entries.append((path, oid))
        return entries

    def files(self, local: set[str] | None = None) -> Iterator[InboxFile]:
        """Every message file on every fetched inbox ref, oldest stamp first.

        With `local`, files directly under one of those inbox subdirectories come first, each
        group oldest first, so this machine's own mail is read before a backlog for others.
        """
        found = []
        for ref, machine in self.read_refs():
            for path, blob in self._tree(ref):
                if is_message_path(path, self.config.layout):
                    found.append(InboxFile(ref=ref, machine=machine, path=path, blob=blob))
        epoch = dt.datetime.min.replace(tzinfo=dt.UTC)
        depth = len(self.config.layout.inbox_parts)

        def order(f: InboxFile) -> tuple:
            parts = f.path.split("/")
            directory = parts[depth] if len(parts) > depth + 1 else ""
            first = 0 if local is None or directory in local else 1
            return (first, file_stamp(f.path) or epoch, f.path, f.machine)

        found.sort(key=order)
        yield from found

    def ref_files(self, ref: str) -> list[InboxFile] | None:
        """Every message file on `ref`, which need not be an inbox ref; None if it is absent."""
        if self._git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]).rc != 0:
            return None
        return [
            InboxFile(ref=ref, machine="", path=path, blob=blob)
            for path, blob in self._tree(ref)
            if is_message_path(path, self.config.layout)
        ]

    def refs_under(self, prefix: str) -> list[str]:
        """Every ref under `prefix`; [] when none is there or the listing fails."""
        listed = self._git(["for-each-ref", "--format=%(refname)", prefix])
        return [ref for ref in listed.out.splitlines() if ref] if listed.rc == 0 else []

    def directory_files(self, ref: str, directory: str) -> list[InboxFile]:
        """Every message file on `ref` under `directory`, in tree order; raises
        :class:`StoreReadError` naming `ref` when it cannot be listed."""
        listed = self._git(["ls-tree", "-r", "-z", ref, "--", directory])
        if listed.rc != 0:
            raise StoreReadError(f"cannot list {ref}: {listed.err.strip() or listed.rc}")
        files = []
        for entry in filter(None, listed.out.split("\0")):
            meta, _, path = entry.partition("\t")
            if is_message_path(path, self.config.layout):
                files.append(InboxFile(ref=ref, machine="", path=path, blob=meta.split()[-1]))
        return files

    def blob_text(self, blob: str) -> str | None:
        shown = self._git(["cat-file", "blob", blob])
        return shown.out + "\n" if shown.rc == 0 else None

    def blob_texts(self, blobs: list[str], *, per_call: int = BLOB_BATCH) -> dict[str, str]:
        """`{blob: text}` read `per_call` blobs to one `git cat-file --batch`; each text as
        :meth:`blob_text` gives it. A blob git reports missing is absent; a failed call raises
        :class:`StoreReadError`."""
        texts: dict[str, str] = {}
        wanted = list(dict.fromkeys(blobs))
        for first in range(0, len(wanted), max(per_call, 1)):
            chunk = wanted[first : first + max(per_call, 1)]
            shown = self.runner(
                ["cat-file", "--batch"],
                self.repo,
                "".join(f"{blob}\n" for blob in chunk).encode("utf-8"),
                timeout_s=self.config.read_timeout_s,
            )
            if shown.rc != 0:
                raise StoreReadError(f"cat-file --batch failed ({refusal_reason(shown)})")
            texts.update(_batch_texts(shown.raw, chunk))
        return texts

    def source_of(self, machine: str) -> str:
        found = {ref.rsplit("/", 1)[-1] for ref in self.config.find_also}
        if machine in found or machine in self.also_read.values():
            return machine
        return f"{self.config.inbox_ref_prefix.removeprefix('refs/heads/')}{machine}"

    def _envelope(self, file: InboxFile, *, max_bytes: int | None) -> StoredMessage | None:
        text = self.blob_text(file.blob)
        if text is None:
            return None
        try:
            envelope = parse_envelope(
                text,
                path=file.path,
                source=self.source_of(file.machine),
                max_bytes=max_bytes,
                layout=self.config.layout,
            )
        except EnvelopeError:
            return None
        return StoredMessage(envelope=envelope, location=file.path, source=file.ref)

    def list(
        self, recipient: Address, cursor: str | None = None
    ) -> tuple[list[StoredMessage], str | None]:
        """Messages addressed to `recipient` after `cursor`, oldest first; the next cursor."""
        self.ensure_fetched()
        found: list[StoredMessage] = []
        last = cursor
        for file in self.files():
            key = f"{file.path}|{file.machine}"
            if cursor is not None and key <= cursor:
                continue
            stored = self._envelope(file, max_bytes=None)
            if stored is not None and addressed_to(stored.envelope.to, recipient):
                found.append(stored)
                last = key if last is None or key > last else last
        return found, last

    def get(self, message_id: str) -> StoredMessage:
        self.ensure_fetched()
        for ref, machine in self.read_refs(find=True):
            grep = self._git(["grep", "-l", "-F", "-e", f"ID: {message_id}", ref, "--"])
            if grep.rc != 0:
                continue
            for line in grep.out.splitlines():
                path = line.removeprefix(f"{ref}:")
                if not is_message_path(path, self.config.layout):
                    continue
                blob = self._git(["rev-parse", f"{ref}:{path}"]).out
                stored = self._envelope(
                    InboxFile(ref=ref, machine=machine, path=path, blob=blob), max_bytes=None
                )
                if stored is not None and stored.envelope.id == message_id:
                    return stored
        raise NotFound(message_id)

    def tracking_refs(self) -> list[tuple[str, str]]:
        """`(ref, machine)` for each remote-tracking inbox ref a plain `git fetch` keeps."""
        tail = self.config.inbox_ref_prefix.removeprefix("refs/heads/")
        prefix = f"refs/remotes/{self.config.remote}/{tail}"
        return [
            (ref, machine)
            for ref in self.refs_under(prefix)
            if NAME_RE.fullmatch(machine := ref.removeprefix(prefix))
        ]

    def messages(
        self, message_ids: Iterable[str], refs: list[tuple[str, str]] | None = None
    ) -> dict[str, StoredMessage]:
        """The first copy of each of `message_ids` on the fetched inbox refs and `find_also`, or
        on `refs` (`(ref, machine)` pairs) when given.

        Refs are read in name order and each ref's inbox directory is listed once, so many ids
        cost one pass: one `ls-tree` per ref and every body in `cat-file --batch` calls. A ref
        that cannot be listed or read raises :class:`StoreReadError`.
        """
        self.ensure_fetched()
        wanted = set(message_ids)
        files = [
            InboxFile(ref=ref, machine=machine, path=file.path, blob=file.blob)
            for ref, machine in (self.read_refs(find=True) if refs is None else refs)
            for file in self.directory_files(ref, self.config.inbox_dir)
        ]
        texts = self.blob_texts([file.blob for file in files])
        found: dict[str, StoredMessage] = {}
        for file in files:
            text = texts.get(file.blob)
            if text is None:
                continue
            try:
                envelope = parse_envelope(
                    text,
                    path=file.path,
                    source=self.source_of(file.machine),
                    max_bytes=None,
                    layout=self.config.layout,
                )
            except EnvelopeError:
                continue
            if envelope.id in wanted:
                found.setdefault(
                    envelope.id,
                    StoredMessage(envelope=envelope, location=file.path, source=file.ref),
                )
        return found

    def receipts(self, message_id: str) -> list[rs.Found]:
        """Every receipt for `message_id` on every fetched ref, read by blob id.

        The listing uses a pathspec and each blob is read by its object id, never by a
        `<ref>:<path>` revision: receipt names carry `@`, which that syntax does not read on
        every platform. A failed listing or read raises :class:`StoreReadError`, because "no
        receipts" read from a git call that failed would look like an unread message.
        """
        return self.receipts_of([message_id])[message_id]

    def receipts_of(self, message_ids: Iterable[str]) -> dict[str, list[rs.Found]]:
        """:meth:`receipts` for each of `message_ids`, listed per ref in pathspec batches and
        read in `cat-file --batch` calls."""
        self.ensure_fetched()
        layout = self.config.layout
        directories = {rc.message_receipts_dir(mid, layout): mid for mid in message_ids}
        found: dict[str, list[rs.Found]] = {mid: [] for mid in directories.values()}
        names = sorted(directories)
        entries = []
        for ref, machine in self.read_refs():
            for first in range(0, len(names), PATHSPEC_BATCH):
                chunk = names[first : first + PATHSPEC_BATCH]
                listed = self._git(
                    ["ls-tree", "-z", "--full-tree", ref, "--", *(f"{d}/" for d in chunk)]
                )
                if listed.rc != 0:
                    raise StoreReadError(f"ls-tree {ref} failed ({refusal_reason(listed)})")
                for entry in listed.out.split("\0"):
                    meta, _, path = entry.partition("\t")
                    if not path.endswith(".json") or len(meta.split()) != 3:
                        continue
                    _mode, kind, oid = meta.split()
                    directory = path.rpartition("/")[0]
                    if kind == "blob" and directory in directories:
                        entries.append((directories[directory], machine, ref, path, oid))
        texts = self.blob_texts([oid for *_rest, oid in entries])
        for message_id, machine, ref, path, oid in entries:
            if oid not in texts:
                raise StoreReadError(f"cat-file {oid} found no object")
            try:
                record = rc.parse(texts[oid])
            except rs.RecordError:
                continue
            found[message_id].append(
                rs.Found(writer_machine=machine, record=record, location=f"{ref}:{path}")
            )
        return found

    def domain(self) -> str:
        return self.config.domain

    def capabilities(self) -> Capabilities:
        return Capabilities(
            max_body_bytes=self.config.max_bytes,
            receipts=self.config.receipts,
            holds=False,
            push=True,
        )
