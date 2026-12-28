# Ports

The engine asks a port for everything that depends on the host it runs in. The package ships a
default for each port it can run alone with. A port with neither a supplied implementation nor a
default raises `PortMissing`, naming the port, before any write. A default that refuses a
capability refuses before any side effect and says so.

Supply an adapter in `ai-git-inbox.toml`:

```toml
[adapters]
actions = "your_package.adapters:action_provider"
```

Each value is `module:factory`; the factory is called with the resolved `Config`. The ports an
adapter can replace this way are `actions`, `evidence`, `commands`, `hold`, `sessions` and
`addressees`.

| Port | Answers | Package default |
|---|---|---|
| `ConfigSource` | the resolved config | `ai-git-inbox.toml` at the repo root, then `AI_GIT_INBOX_<KEY>` env overrides |
| `HostIdentity` | this host's id | the `host` key (`AI_GIT_INBOX_HOST`) |
| `SessionDirectory` | this session's name, live and registered sessions | `AI_GIT_INBOX_SESSION`; registration files written by `ai-git-inbox register`; with `tmux_session_prefixes` set, each tmux session named `<prefix><slug>` (longest prefix wins) |
| `GitRunner` | bounded git calls | subprocess git with a timeout and no prompts |
| `DeliveryLayer` (ordered) | puts a notice in front of a session | the file-marker layer (`hook`), read by the plugin's hook |
| `HoldPolicy` | whether a target must be held | `allow_senders` patterns |
| `ActionProvider` | check (with `published_head`), assign (with `keep_status`), settle and verify a message's actions | none: a send with actions exits 6, a take, settle or confirm exits 7 at `action-provider` |
| `AddresseeCheck` | whether each named addressee is a known session; `noted` warnings also ride the `hosted` dialect's send record | none: no check; `send --allow-unknown-session` skips one |
| `TakeEvidence` | extra facts a take must prove | nothing extra |
| `FetchRecord` | when this host's watcher last fetched, for `status` after a failed fetch | the watcher's `<state_dir>/status.json` |
| `Identities` | in the `hosted` dialect's take, settle and confirm: this session, the slug it is addressed as, whether it sent a message | the host and session ports; addressed and sent by that name only |
| `Recipients` | in the `hosted` dialect's send: the addressees of `--to`, extra known machines, forwarded copies owed and warnings | the parsed `--to` |
| `SendMessages` | in that send: the message to send, and each forwarded copy | `build_message` in the configured layout; no copies |
| `ActionsBody` | in that send: the `--action` entries' actions, the body with their section, and the actions note; raises `ActionRefused` | the `ActionProvider`'s check, body unchanged |
| `SendGuard` | in that send, past a dry run: why it may not go out | none |
| `Outbox` | in that send: the refusal of a message's text, the send journal and the push | the journal in `state_dir` and the git store's sender |
| `Reads` | in the `hosted` dialect's read: the reader, each id's outcome, a read handled elsewhere, recording before the texts print, each text, and recording after | none: the package's read |
| `InboxListing` | in the `hosted` dialect's inbox: this session's rows (`id`, `state`, `location`) | none: the package's inbox |
| `ReadStates` | a recipient's state behind what its receipts fold to | the folded state |
| `TaskSteps` | the task-store steps of a take, settle or confirm, and each receipt's evidence | the `ActionProvider` and `TakeEvidence` |
| `ReceiptSink` | commits a verb's receipts in one commit, and names the ref they land on | the git store's writer on `<inbox_ref_prefix><host>` |
| `AfterReceipts` | what runs once a verb's receipts landed, and its exit status | after a settle, the session's notice is cleared |
| `MachineCommandHandler` | applies a `session:` command addressed to `*@<host>` | none: settled once as `session-unsupported-machine-command` |
| `PeopleDirectory` | people, aliases, groups, host owners | none yet (typed recipients) |
| `HumanNotifier` | tells a person outside an AI session | none |
| `MessageStore` | where message bytes and receipts land | the git store |

## MessageStore

A store holds message bytes and lifecycle receipts. The core send path, `inbox`, `read`,
`status`, `take` and `confirm` all go through it, so a consumer can add a store (a second
remote, a message broker, a host-local spool) without touching the envelope or the lifecycle.

```python
class MessageStore(Protocol):
    name: str

    def put(self, message: Message) -> PutOutcome: ...
    def list(
        self, recipient: Address, cursor: str | None = None
    ) -> tuple[list[StoredMessage], str | None]: ...
    def get(self, message_id: str) -> StoredMessage: ...  # raises NotFound
    def put_receipt(
        self, message_id: str, recipient: str, event: str, detail: Mapping
    ) -> ReceiptOutcome: ...
    def receipts(self, message_id: str) -> list[Found]: ...
    def domain(self) -> str: ...
    def capabilities(self) -> Capabilities: ...  # max_body_bytes, receipts, holds, push
```

`put` takes a built `Message` (its envelope, path and exact text) and returns a `PutOutcome`
whose `state` is `sent` only when the store confirmed the write. `list` returns the messages
addressed to `recipient` (named directly, or through `*@<host>` or `*@*`) after `cursor`, oldest
first, with the next cursor. `receipts` returns every `recipient-state/1` record for a message
with the machine whose ref (or partition) carried it, which the fold uses to reject a receipt
written by the wrong party.

A store may also offer `messages(ids)` and `receipts_of(ids)`, each a dict keyed by id; then
`status` reads every id it names in one pass rather than one `get` and `receipts` per id. The
git store offers both.

### The core send path

```text
rung = resolve(message)              # the default resolver always answers "git"
store = stores[rung]                 # none registered: refused, naming the rung (exit 5)
body over store.capabilities().max_body_bytes: refused, naming both sizes and the store (exit 5)
journal the message                  # <state_dir>/send-pending.jsonl
outcome = store.put(message)         # bounded by put_timeout_s
sent    the store confirmed it                       (exit 0)
queued  not confirmed, and the journal holds it      (exit 0; `watch` resends it)
unsent  not confirmed, and the journal could not     (exit 1)
```

A put that raises, times out or returns an unconfirmed outcome is never reported as sent.

### The git store

`put` is the plumbing sender: the message lands on `<inbox_ref_prefix><host>` as a fast-forward,
the checkout's HEAD, index and working tree untouched, with a re-fetch and retry when another
writer moved the ref. Receipts land on the acting machine's own ref under
`<inbox_dir>/_receipts/<YYYY-MM-DD>/<message-id>/<slug>@<host>.<event>.json`. Reads fetch every
host's ref into `<read_namespace>*` once per process. Each read's git call is bounded by
`read_git_timeout_s` (0: `send_git_timeout_s`). A lookup by id also searches the local refs
`find_also` names, which it never fetches and never reads for receipts.

### The conformance suite

Every store adapter runs the same suite by subclassing it:

```python
from ai_git_inbox.testing.conformance import StoreConformance, StorePair


class TestMyStore(StoreConformance):
    def make_pair(self, tmp_path):
        return StorePair(sender_store=..., recipient_store=..., sender=..., recipient=...)
```

It checks that a put message round-trips field for field through `get` and `list`, that the
cursor advances, that an unknown id raises `NotFound`, that `read`, `taken`, `confirmed` and
`expired` receipts come back unchanged from either side, that the fold reaches `confirmed`, and
that the store names a domain and a body limit. `tests/test_store.py` runs it against the git
store with two clones of one local bare remote.
