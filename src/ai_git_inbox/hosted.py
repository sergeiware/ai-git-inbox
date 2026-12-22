"""The `git-inbox` dialect's send, take, settle and confirm, each host step a port.

A send resolves its addressees (`Recipients`), checks their machines and sessions, its sender
and broadcast reason validation, renders its actions (`ActionsBody`), builds the message
(`SendMessages`), then, past a dry run, asks the `SendGuard`, journals and pushes it through
the `Outbox`, and sends each forwarded copy the same way. Unset, each is the package's own: the
parsed `--to`, `build_message` with no copies, the `ActionProvider`'s check, no guard, and the
send journal and the git store's sender.

The steps run in the order the `git-inbox` CLI ran them: who this session is, the message on a
fetched ref (and, when that fetch failed and `tracking_fallback` is set, on the remote-tracking
copies), whom it is addressed as, that recipient's state, the task-store steps, then the
receipts in one commit and what the host runs after them. A port the host leaves unset is the
package's own behaviour: its session ports, the fold, the `ActionProvider` and `TakeEvidence`,
the git store's receipt writer, and, after a settle, clearing the session's notice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ai_git_inbox import defaults, journal, lifecycle
from ai_git_inbox import receipts as rc
from ai_git_inbox import state as rs
from ai_git_inbox.address import Address, parse_addresses
from ai_git_inbox.envelope import Action, Envelope, Message, SendRefused, build_message, utcnow
from ai_git_inbox.lifecycle import StepRefused
from ai_git_inbox.ports import PortMissing, Resolved, StoredMessage
from ai_git_inbox.sender import SendOutcome
from ai_git_inbox.store import addressed_to

STEP_STATE = "state"


@dataclass(frozen=True)
class PackageIdentities:
    """`me` from the host and session ports; addressed and sent by that name only."""

    app: Any

    def me(self) -> Address:
        me = self.app.me()
        if me is None:
            raise SendRefused(
                "sender-unresolved",
                "set this host's id (`host` in ai-git-inbox.toml or AI_GIT_INBOX_HOST) and this "
                f"session's name ({defaults.SESSION_ENV})",
            )
        return me

    def addressed_as(self, envelope: Envelope, me: Address) -> str:
        return me.slug if addressed_to(envelope.to, me) else ""

    def sent_by(self, envelope: Envelope, me: Address) -> bool:
        return envelope.from_ == me


class FoldedStates:
    """The state the receipts fold to."""

    def state(self, envelope: Envelope, recipient: str, folded: str) -> str:
        return folded


@dataclass(frozen=True)
class ProviderSteps:
    """The task-store steps through the `ActionProvider`, and a take's `TakeEvidence`."""

    app: Any

    def _provider(self) -> Any:
        try:
            return self.app.ports.need("actions")
        except PortMissing as exc:
            raise StepRefused(lifecycle.STEP_ACTION_PROVIDER, str(exc)) from exc

    def take(
        self,
        envelope: Envelope,
        actions: Sequence[Action],
        recipient: Address,
        me: Address,
        *,
        keep_status: bool,
    ) -> Mapping[str, Any]:
        provider = self._provider()
        for action in actions:
            if failed := provider.take(action, str(recipient), keep_status=keep_status):
                raise StepRefused(failed, str(action))
        evidence = self.app.ports.evidence
        if evidence is not None and (failed := evidence.prove(envelope, str(recipient))):
            raise StepRefused(failed)
        record: dict[str, Any] = {"actions": [str(action) for action in actions]}
        if keep_status:
            record["keep_status"] = True
        return record

    def settle(
        self,
        envelope: Envelope,
        actions: Sequence[Action],
        recipient: Address,
        me: Address,
        *,
        left_unassigned: str | None,
    ) -> Mapping[str, Any]:
        provider = self._provider()
        entries = []
        for action in actions:
            found = provider.settle(action, str(recipient), left_unassigned=left_unassigned)
            if found.failure:
                raise StepRefused(found.failure, found.detail or str(action))
            entries.append({**found.facts, "action": str(action), "settled": found.settled})
        return {"actions": entries}

    def confirm(
        self, envelope: Envelope, takers: Sequence[rs.RecipientView]
    ) -> list[tuple[Mapping[str, Any], Mapping[str, str] | None]]:
        provider = self._provider()
        checked: list[tuple[Mapping[str, Any], Mapping[str, str] | None]] = []
        for view in takers:
            disagreement = None
            for action in envelope.actions:
                if field := provider.verify(action, view.recipient):
                    disagreement = {
                        "action": str(action),
                        "field": field,
                        "expected": view.recipient,
                        "found": "",
                    }
                    break
            evidence = disagreement or {"actions": [str(a) for a in envelope.actions]}
            checked.append((evidence, disagreement))
        return checked


@dataclass(frozen=True)
class StoreSink:
    """The git store's receipt writer, on this host's inbox ref."""

    app: Any

    @property
    def ref(self) -> str:
        return self.app.store.receipts_ref

    def commit(self, records: Sequence[rs.RecipientRecord]) -> Any:
        return self.app.store.commit(list(records))


@dataclass(frozen=True)
class ClearNotices:
    """After a settle, the settled message's notice is cleared for its recipient."""

    app: Any

    def after(self, verb: str, records: Sequence[rs.RecipientRecord]) -> int:
        if verb == "settle":
            for record in records:
                slug = record.recipient.partition("@")[0]
                defaults.clear_notice(self.app.config.state_path, slug, record.message_id)
        return 0


@dataclass(frozen=True)
class Hooks:
    identities: Any
    read_states: Any
    task_steps: Any
    receipt_sink: Any
    after_receipts: Any


def hooks(app: Any) -> Hooks:
    """The app's ports for this flow, each unset one the package's own."""
    ports = app.ports
    return Hooks(
        identities=ports.identities or PackageIdentities(app),
        read_states=ports.read_states or FoldedStates(),
        task_steps=ports.task_steps or ProviderSteps(app),
        receipt_sink=ports.receipt_sink or StoreSink(app),
        after_receipts=ports.after_receipts or ClearNotices(app),
    )


class ParsedRecipients:
    """The `--to` list as parsed."""

    def resolve(self, to: str) -> Resolved:
        return Resolved(parse_addresses(to))


@dataclass(frozen=True)
class BuiltMessages:
    """`build_message` in the configured layout; no forwarded copies."""

    app: Any

    def build(self, **fields: Any) -> Message:
        return build_message(layout=self.app.config.layout, **fields)

    def copies(self, message: Message, forwards: Sequence[Any], landed: Any) -> list[Message]:
        return []


@dataclass(frozen=True)
class StoreOutbox:
    """The send journal in `state_dir`, and the git store's sender."""

    app: Any

    @property
    def _sender(self) -> Any:
        return self.app.store.sender

    def withheld(self, message: Message) -> str | None:
        refuse = self._sender.refuse
        return None if refuse is None else refuse(message.text)

    def queue(self, message: Message) -> None:
        journal.queue_send(
            self.app.config.state_path,
            message_id=message.envelope.id,
            path=message.path,
            text=message.text,
            at=rc.iso(utcnow()),
        )

    def remove(self, ids: set[str]) -> None:
        journal.unqueue_send(self.app.config.state_path, ids)

    def send(self, message: Message) -> SendOutcome:
        return self._sender.send(message, now=self.app.store.now())

    def verify_command(self, path: str) -> str:
        return self._sender.verify_command(path)


@dataclass(frozen=True)
class SendHooks:
    identities: Any
    recipients: Any
    messages: Any
    actions_body: Any
    send_guard: Any
    outbox: Any


def send_hooks(app: Any) -> SendHooks:
    """The app's ports for a send, each unset one the package's own; `actions_body` and
    `send_guard` stay None when unset."""
    ports = app.ports
    return SendHooks(
        identities=ports.identities or PackageIdentities(app),
        recipients=ports.recipients or ParsedRecipients(),
        messages=ports.send_messages or BuiltMessages(app),
        actions_body=ports.actions_body,
        send_guard=ports.send_guard,
        outbox=ports.outbox or StoreOutbox(app),
    )


def locate(app: Any, message_id: str) -> StoredMessage:
    """The message on a fetched inbox ref, else, after a failed fetch with `tracking_fallback`,
    on a remote-tracking copy; raises `StepRefused(tip)`."""
    store = app.store
    found = store.messages([message_id]).get(message_id)
    if found is None and store.fetch_reason and app.config.tracking_fallback:
        found = store.messages([message_id], store.tracking_refs()).get(message_id)
    if found is None:
        raise StepRefused(lifecycle.STEP_TIP, f"{message_id} is on no fetched inbox ref")
    return found


def _state(app: Any, hooked: Hooks, stored: StoredMessage, recipient: str) -> str:
    folded = lifecycle.folded_view(app.store, stored, recipient).state
    return hooked.read_states.state(stored.envelope, recipient, folded)


def _target(
    app: Any, hooked: Hooks, message_id: str, me: Address, event: str, only: tuple[str, ...]
) -> tuple[StoredMessage, tuple[Action, ...], Address]:
    """The message, its selected actions and the recipient `me` answers as, once `event` (take
    or settle) may move that recipient's state. A recipient addressed by a name `me` held, whose
    own state shows nothing read, takes `me`'s state, the name a redirected read was made in."""
    stored = locate(app, message_id)
    envelope = stored.envelope
    alias = hooked.identities.addressed_as(envelope, me)
    if not alias:
        raise StepRefused(lifecycle.STEP_RECIPIENT, f"{me} is not a recipient of {envelope.id}")
    recipient = Address(alias, me.machine)
    actions = lifecycle.select_actions(envelope, only)
    state = _state(app, hooked, stored, str(recipient))
    if recipient != me and state in (rs.NONE, rs.DELIVERED_PENDING):
        redirected = _state(app, hooked, stored, str(me))
        if redirected != rs.NONE:
            state = redirected
    check = rs.step(state, event, has_actions=bool(actions), checks_pass=True)
    if not check.ok:
        raise StepRefused(STEP_STATE, f"{check.refused} (state {rs.state_label(state)})")
    return stored, actions, recipient


def _record(
    stored: StoredMessage, recipient: str, event: str, at: str, evidence: Mapping[str, Any]
) -> rs.RecipientRecord:
    return rc.build(
        message_id=stored.envelope.id,
        recipient=recipient,
        event=event,
        at=at,
        message_ref=f"{stored.source}:{stored.location}",
        evidence=evidence,
    )


def take(
    app: Any, message_id: str, *, only: tuple[str, ...] = (), keep_status: bool = False
) -> list[rs.RecipientRecord]:
    """The `taken` receipt to write; raises `SendRefused` or `StepRefused` before any."""
    hooked = hooks(app)
    me = hooked.identities.me()
    stored, actions, recipient = _target(app, hooked, message_id, me, rs.TAKE, only)
    evidence = hooked.task_steps.take(
        stored.envelope, actions, recipient, me, keep_status=keep_status
    )
    at = rc.iso(app.store.now())
    return [_record(stored, str(recipient), rs.EVENT_TAKEN, at, evidence)]


def settle(
    app: Any, message_id: str, *, only: tuple[str, ...] = (), left_unassigned: str | None = None
) -> list[rs.RecipientRecord]:
    """The `settled` receipt to write; raises `SendRefused` or `StepRefused` before any."""
    hooked = hooks(app)
    me = hooked.identities.me()
    stored, actions, recipient = _target(app, hooked, message_id, me, rs.SETTLE, only)
    reason = left_unassigned.strip() if left_unassigned is not None else None
    if left_unassigned is not None and not reason:
        raise StepRefused(lifecycle.STEP_ARGS, "--left-unassigned requires a non-empty reason")
    evidence = hooked.task_steps.settle(
        stored.envelope, actions, recipient, me, left_unassigned=reason
    )
    at = rc.iso(app.store.now())
    return [_record(stored, str(recipient), rs.EVENT_SETTLED, at, evidence)]


def confirm(
    app: Any, message_id: str
) -> tuple[list[rs.RecipientRecord], list[tuple[str, Mapping[str, str]]]]:
    """One `confirmed` or `confirm-refused` receipt per taker, and each refusal's disagreement;
    raises `SendRefused` or `StepRefused` before any receipt."""
    hooked = hooks(app)
    me = hooked.identities.me()
    stored = locate(app, message_id)
    envelope = stored.envelope
    if not hooked.identities.sent_by(envelope, me):
        raise StepRefused(
            lifecycle.STEP_SENDER, f"{envelope.id} was sent by {envelope.from_}, not {me}"
        )
    views = rs.fold(app.store.receipts(envelope.id), sender_machine=me.machine).rung(
        rs.RUNG_GIT_INBOX
    )
    takers = [view for view in views.values() if view.state == rs.TAKEN]
    if not takers:
        states = {view.state for view in views.values()}
        state = rs.CONFIRMED if rs.CONFIRMED in states else rs.READ
        refused = rs.step(state, rs.CONFIRM_OK).refused
        raise StepRefused(STEP_STATE, f"{refused}: no unconfirmed taken receipt for {envelope.id}")
    at = rc.iso(app.store.now())
    records, disagreements = [], []
    for view, (evidence, disagreement) in zip(
        takers, hooked.task_steps.confirm(envelope, takers), strict=True
    ):
        event = rs.EVENT_CONFIRMED if disagreement is None else rs.EVENT_CONFIRM_REFUSED
        records.append(_record(stored, view.recipient, event, at, evidence))
        if disagreement is not None:
            disagreements.append((view.recipient, disagreement))
    return records, disagreements
