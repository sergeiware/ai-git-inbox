"""The interfaces a host supplies. The package ships a default for each it can run alone with.

A port with neither a supplied implementation nor a default raises :class:`PortMissing`, naming
the port, before any write. A default that refuses a capability refuses before any side effect.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Protocol

from ai_git_inbox.address import Address
from ai_git_inbox.config import Config
from ai_git_inbox.envelope import Action, Envelope, Message
from ai_git_inbox.state import Found, RecipientRecord, RecipientView

MACHINE_TARGET = "__machine__"


class PortMissing(LookupError):
    """A call needed a port nobody supplied and the package has no default for."""

    def __init__(self, port: str) -> None:
        self.port = port
        super().__init__(f"no {port} is configured")


# The store port


STATE_SENT = "sent"
STATE_QUEUED = "queued"
STATE_UNSENT = "unsent"


@dataclass(frozen=True)
class Capabilities:
    max_body_bytes: int
    receipts: bool = True
    holds: bool = False
    push: bool = True


@dataclass(frozen=True)
class PutOutcome:
    """What a store did with one message. `state` is `sent` only on the store's confirmation."""

    state: str
    id: str
    location: str = ""
    route: str = ""
    confirmation: str = ""
    reason: str = ""
    verify: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def sent(self) -> bool:
        return self.state == STATE_SENT


@dataclass(frozen=True)
class ReceiptOutcome:
    written: bool
    location: str = ""
    reason: str = ""
    pending: int = 0


@dataclass(frozen=True)
class StoredMessage:
    envelope: Envelope
    location: str
    source: str


class NotFound(LookupError):
    """No message with that id is in the store."""


class StoreReadError(OSError):
    """A store read failed, so its answer is unknown rather than empty."""


class MessageStore(Protocol):
    """Where message bytes and their receipts land. The git store is the package default."""

    name: str

    def put(self, message: Message) -> PutOutcome: ...

    def list(
        self, recipient: Address, cursor: str | None = None
    ) -> tuple[list[StoredMessage], str | None]: ...

    def get(self, message_id: str) -> StoredMessage: ...

    def put_receipt(
        self, message_id: str, recipient: str, event: str, detail: Mapping[str, Any]
    ) -> ReceiptOutcome: ...

    def receipts(self, message_id: str) -> list[Found]: ...

    def domain(self) -> str: ...

    def capabilities(self) -> Capabilities: ...


# The host ports


class ConfigSource(Protocol):
    def load(self) -> Config: ...


class HostIdentity(Protocol):
    def host(self) -> str | None: ...


class SessionDirectory(Protocol):
    def current(self) -> str | None:
        """This process's own session slug, or None when it cannot be resolved."""

    def live(self) -> Iterable[str] | None:
        """Live session slugs on this host; None when the probe cannot be trusted."""

    def registered(self) -> Iterable[str]:
        """Registered session slugs on this host, live or idle."""


@dataclass(frozen=True)
class Notice:
    message_id: str
    slug: str
    sender: str
    subject: str
    message_class: str
    location: str
    at: str


class DeliveryLayer(Protocol):
    name: str

    def deliver(self, notice: Notice) -> str:
        """The layer's outcome for one notice (`written`, `unavailable(<why>)`, ...)."""


class HoldPolicy(Protocol):
    def held(self, target: str, sender: str) -> bool: ...


@dataclass(frozen=True)
class ActionCheck:
    action: Action
    failure: str = ""
    detail: str = ""


@dataclass(frozen=True)
class ActionSettle:
    """How `settle` found one action: `settled` names its state (closed, owned elsewhere, ...),
    or `failure` names why it cannot be settled. `facts` ride on the settled receipt."""

    action: Action
    settled: str = ""
    failure: str = ""
    detail: str = ""
    facts: Mapping[str, str] = field(default_factory=dict)


class ActionProvider(Protocol):
    def check(
        self, actions: Sequence[Action], *, allow_assigned: bool, published_head: str = ""
    ) -> list[ActionCheck]:
        """Each action's send-time check: a failure of `missing`, `unpublished`, `assigned`,
        `not-open`, or "" when it passes. `published_head` is the task-store head the sender's
        own publish landed, from `send --published-head`; "" when not given."""

    def take(self, action: Action, taker: str, *, keep_status: bool = False) -> str:
        """Assign the action to `taker`; "" on success, else the failing step's name. With
        `keep_status`, an action `taker` already holds is recorded as it is, unchanged."""

    def settle(
        self, action: Action, taker: str, *, left_unassigned: str | None = None
    ) -> ActionSettle:
        """Read the action without writing it: settled when nothing is left for `taker` to take.
        `left_unassigned` is the reason an unassigned action is deliberately left so."""

    def verify(self, action: Action, taker: str) -> str:
        """ "" when the store agrees `taker` holds the action, else the disagreeing field."""


@dataclass(frozen=True)
class AddresseeVerdict:
    """`refused` names each addressee no session matches; `warnings` each one not checked."""

    refused: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    #: Printed before `warnings`; the `hosted` dialect's send also carries them on its record.
    noted: tuple[str, ...] = ()


class AddresseeCheck(Protocol):
    def check(self, to: Sequence[Address]) -> AddresseeVerdict:
        """Whether each named addressee is a known session; `send --allow-unknown-session`
        skips this."""


class ActionRefused(Exception):
    """One action failed a send's check; `check` names the check."""

    def __init__(self, action: Action, check: str, detail: str) -> None:
        self.action = action
        self.check = check
        self.detail = detail
        super().__init__(f"{action}: {check}: {detail}")


@dataclass(frozen=True)
class Resolved:
    """Whom a `hosted` dialect send goes to. `known_machines` join `machines` for the
    unknown-machine check; `forwards` are handed to `SendMessages.copies`; `warnings` print
    as unverified addressees once the machines pass."""

    to: tuple[Address, ...]
    known_machines: frozenset[str] = frozenset()
    forwards: tuple[Any, ...] = ()
    warnings: tuple[str, ...] = ()


class Recipients(Protocol):
    def resolve(self, to: str) -> Resolved:
        """The addressees of a comma-separated `--to`; raises `AddressError`."""


class SendMessages(Protocol):
    def build(
        self,
        *,
        sender: Address,
        to: tuple[Address, ...],
        re: str,
        body: str,
        max_bytes: int,
        deny_literals: Sequence[str],
        message_id: str | None,
        actions: tuple[Action, ...],
        actions_note: str,
    ) -> Message:
        """The message to send; raises `SendRefused`."""

    def copies(self, message: Message, forwards: Sequence[Any], landed: Any) -> list[Message]:
        """One message per forward; `landed` is the original's `SendOutcome`, None in a dry run."""


class ActionsBody(Protocol):
    def render(
        self,
        entries: Sequence[str],
        body: str,
        *,
        allow_assigned: bool,
        published_head: str,
    ) -> tuple[str, tuple[Action, ...], str]:
        """`(body, actions, actions note)` for the `--action` entries once every action passes;
        raises `SendRefused` for an entry that does not parse, else `ActionRefused`."""


class SendGuard(Protocol):
    def refusal(self, message: Message) -> tuple[str, str] | None:
        """`(reason, detail)` when this send may not go out, checked after a dry run."""


class Outbox(Protocol):
    """Where a `hosted` dialect send goes: the journal it waits in, and the push."""

    def withheld(self, message: Message) -> str | None:
        """Why the push would refuse `message`'s text, None to send."""

    def queue(self, message: Message) -> None:
        """Journal `message` before its first write; raises `OSError`."""

    def remove(self, ids: set[str]) -> None:
        """Drop the landed `ids` from the journal; raises `OSError`."""

    def send(self, message: Message) -> Any:
        """Commit and push `message`; a `sender.SendOutcome`."""

    def verify_command(self, path: str) -> str: ...


class Reads(Protocol):
    """The host steps of a `hosted` dialect read, in the order they run."""

    def me(self) -> str:
        """The reading session's name; raises `StepRefused` at `recipient` when unknown."""

    def read(self, message_ids: Sequence[str]) -> list[Any]:
        """One result per id, in order, each with `requested`, `message_id`, `text`,
        `refused` and `detail` (empty when read), `ok`, `already_marked` and `has_actions`."""

    def restricted(self, outcomes: Sequence[Any]) -> bool | None:
        """None to print; else the read was handled elsewhere, and whether it succeeded."""

    def printing(self, outcomes: Sequence[Any]) -> AbstractContextManager[Any]:
        """Held while the texts print, so a read is recorded before its body is shown; raises
        `StepRefused` naming the step that could not record."""

    def render(self, outcome: Any) -> str:
        """The text printed for a read outcome."""

    def after(self, outcomes: Sequence[Any]) -> int:
        """Record the reads once every text printed; the verb's exit status."""


class ListingUnreadable(Exception):
    """The record a `hosted` dialect inbox lists from cannot be read."""


class InboxListing(Protocol):
    def rows(self) -> list[Mapping[str, Any]]:
        """This session's messages, each with `id`, `state` and `location`; raises
        `SendRefused` when the session is unknown, `ListingUnreadable` when nothing can list."""


class TakeEvidence(Protocol):
    def prove(self, envelope: Envelope, taker: str) -> str:
        """ "" when every extra fact a take needs holds, else the failing step's name."""


class FetchRecord(Protocol):
    def last_fetch_at(self) -> str:
        """When this host's watcher last fetched the remote; "" when unknown."""


class Identities(Protocol):
    """Who this session is on a message, for the `hosted` dialect's take, settle and confirm."""

    def me(self) -> Address:
        """This session's address; raises `SendRefused("sender-unresolved", ...)` when unknown."""

    def addressed_as(self, envelope: Envelope, me: Address) -> str:
        """The slug `me` is addressed as on `envelope` (its own, or a name it held), "" if none."""

    def sent_by(self, envelope: Envelope, me: Address) -> bool:
        """Whether `me` sent `envelope`, under its own name or one it held when it was sent."""


class ReadStates(Protocol):
    def state(self, envelope: Envelope, recipient: str, folded: str) -> str:
        """`recipient`'s state given `folded`, the state its receipts fold to; a host that
        records reads before their receipt lands answers from that record."""


class TaskSteps(Protocol):
    """The task-store steps of a take, settle or confirm; each raises `StepRefused` naming the
    step that failed and returns the receipt's evidence."""

    def take(
        self,
        envelope: Envelope,
        actions: Sequence[Action],
        recipient: Address,
        me: Address,
        *,
        keep_status: bool,
    ) -> Mapping[str, Any]: ...

    def settle(
        self,
        envelope: Envelope,
        actions: Sequence[Action],
        recipient: Address,
        me: Address,
        *,
        left_unassigned: str | None,
    ) -> Mapping[str, Any]: ...

    def confirm(
        self, envelope: Envelope, takers: Sequence[RecipientView]
    ) -> list[tuple[Mapping[str, Any], Mapping[str, str] | None]]:
        """Per taker, in order: the evidence, and the first disagreement (`action`, `field`,
        `expected`, `found`) or None when the task store agrees with the take."""


class ReceiptSink(Protocol):
    @property
    def ref(self) -> str:
        """The ref the receipts land on."""

    def commit(self, records: Sequence[RecipientRecord]) -> Any:
        """Commit `records` in one commit; a `receipts.WriteOutcome`."""


class AfterReceipts(Protocol):
    def after(self, verb: str, records: Sequence[RecipientRecord]) -> int:
        """Run once `verb`'s receipts landed; the verb's exit status."""


@dataclass(frozen=True)
class CommandResult:
    outcome: str
    exit_status: int | None = None
    output: str = ""


class MachineCommandHandler(Protocol):
    def apply(self, envelope: Envelope) -> CommandResult: ...


class PeopleDirectory(Protocol):
    def owners(self, host: str) -> tuple[str, ...]: ...


class HumanNotifier(Protocol):
    def notify(self, person: str, envelope: Envelope) -> str: ...


@dataclass
class Ports:
    """The ports one run uses. `None` means not supplied; :meth:`need` turns that into
    :class:`PortMissing`."""

    host: HostIdentity | None = None
    sessions: SessionDirectory | None = None
    layers: tuple[DeliveryLayer, ...] = ()
    hold: HoldPolicy | None = None
    actions: ActionProvider | None = None
    evidence: TakeEvidence | None = None
    commands: MachineCommandHandler | None = None
    people: PeopleDirectory | None = None
    notifiers: tuple[HumanNotifier, ...] = ()
    addressees: AddresseeCheck | None = None
    fetches: FetchRecord | None = None
    identities: Identities | None = None
    read_states: ReadStates | None = None
    task_steps: TaskSteps | None = None
    receipt_sink: ReceiptSink | None = None
    after_receipts: AfterReceipts | None = None
    recipients: Recipients | None = None
    send_messages: SendMessages | None = None
    actions_body: ActionsBody | None = None
    send_guard: SendGuard | None = None
    outbox: Outbox | None = None
    reads: Reads | None = None
    listing: InboxListing | None = None

    def need(self, name: str) -> Any:
        value = getattr(self, name)
        if value is None:
            raise PortMissing(_PORT_NAMES[name])
        return value


_PORT_NAMES = {
    "host": "HostIdentity",
    "sessions": "SessionDirectory",
    "hold": "HoldPolicy",
    "actions": "ActionProvider",
    "evidence": "TakeEvidence",
    "commands": "MachineCommandHandler",
    "people": "PeopleDirectory",
    "addressees": "AddresseeCheck",
    "fetches": "FetchRecord",
    "identities": "Identities",
    "read_states": "ReadStates",
    "task_steps": "TaskSteps",
    "receipt_sink": "ReceiptSink",
    "after_receipts": "AfterReceipts",
    "recipients": "Recipients",
    "send_messages": "SendMessages",
    "actions_body": "ActionsBody",
    "send_guard": "SendGuard",
    "outbox": "Outbox",
    "reads": "Reads",
    "listing": "InboxListing",
}
