# User guide

## Install

```sh
uv tool install ai-git-inbox
ai-git-inbox --help
```

For Claude Code, add the plugin too:

```sh
claude plugin marketplace add sergeiwallace/ai-git-inbox
claude plugin install ai-git-inbox@ai-git-inbox
```

Codex and Gemini CLI users can paste `templates/AGENTS.md` or `templates/GEMINI.md` into their
instructions file.

## Set up a repository

Every machine shares one git remote. Copy `templates/ai-git-inbox.toml` to the repository root
as `ai-git-inbox.toml`, list the hosts in `machines`, and set each machine's own id where it
runs, for example with `AI_GIT_INBOX_HOST=example-host-a`. Each session names itself with
`AI_GIT_INBOX_SESSION` and registers so the watcher can deliver to it:

```sh
export AI_GIT_INBOX_SESSION=example-alpha
ai-git-inbox register
```

## Send

```sh
ai-git-inbox send --to example-beta@example-host-b --re "review the parser" --body "see the PR"
```

The message is committed to `refs/heads/ai-git-inbox/<this host>` by plumbing and pushed as a
fast-forward; your branch, index and working tree are not touched. The command prints a
`verify:` line that shows the file on the remote. A send that could not be confirmed is
journaled and reported `queued`; `watch` resends it, so do not send it again.

`--dry-run` prints the file and writes nothing. `--json` prints one JSON record. An unreadable
`--body-file` is refused (exit 5, `body-file-unreadable`).

A wildcard send (`*@host`, `*@*`) goes out as it is unless `broadcast_reasons` is set. With it
set, a wildcard send needs `--broadcast-reason <one of them>` (no per-sender rate cap is enforced;
retired `broadcast_window_s` and `broadcast_max_per_window` keys in existing configs are ignored).
A subject starting with one of `broadcast_exempt_re_prefixes`, or a sender named in
`broadcast_exempt_senders`, is not asked.

With an `addressees` adapter (see [Ports](ports.md)), a send to a session the adapter does not
know is refused (exit 5, `unknown-session`) unless you pass `--allow-unknown-session`.
`--published-head <hash>` hands the action provider the task-store head your own publish landed.

## Receive

Run the watcher on each machine:

```sh
ai-git-inbox watch            # polls every poll_interval_s (never more often than 15 s)
ai-git-inbox watch --once     # one poll
```

Each poll fetches every host's ref, writes one notice per matched session, holds a message from
a sender outside `allow_senders` under `<state_dir>/held/`, and records each id once in
`<state_dir>/delivered.jsonl`. If the remote cannot be reached, it says `remote: unreachable
(<reason>)` in its output and in `<state_dir>/status.json`, and still reads the tips it fetched
last.

The watcher does not read past a damaged ledger. A torn last line, the fragment of a crashed write, is
skipped and cut before the next record is appended; any other unreadable line stops the watcher
with exit 1 and names the line, because a partial ledger would deliver everything again. Repair
or move the file, then restart the watcher.

A machine command (`RE: session: ...` to `*@<host>`) with no `FROM:` is recorded as
`session-refused` and never runs, whatever `allow_senders` admits.

A tool that embeds the watcher can pin the loop's choices in config: extra refs to read
(`fetch_also`), reading this machine's mail first (`read_local_first`), ledger compaction
(`ledger_compact_above`, `ledger_compact_keep`; past `retention_days` a file is then skipped,
since its records may be gone), the pending clock (`pending_clock`), a strict delivery list and
its fallback (`delivery_strict`, `delivery_default`), delivering an over-cap body
(`oversize = "deliver"`), and leaving the held and status records to the caller (`write_held`,
`write_status`; the poll report's `held` list and `Watcher.status()` carry them).
`templates/ai-git-inbox.toml` lists each key with its default.

A tool that runs its own loop over the same `delivered.jsonl` can open it as `watch.Ledger` with
its own choices instead of writing a second ledger reader. By default a lock wait lasts 10 s and
then raises `LockBusy` naming the holder. `lock_wait_s`, `deadline` and `locked(blocking=False)`
change the wait (`math.inf` waits until the lock is free). A `lock_order` hook tries the lock once
while the tool holds a lock that must come after it, and `busy_error` builds the error a refused
wait raises from the lock file and a reason (`ledger-busy`, `ledger-lock-timeout`,
`ledger-deadline` or the hook's word). `unreadable` and `unreadable_label` name the error a damaged
ledger raises and its words. `lock_reads` makes `read`, `records` and `sliced` take the lock, and
`read_snapshot` never takes it. `note_holder`, `fsync` and `mode` replace the lock file's holder
line, the fsync call and the file's permission bits. `compact_above` and `compact_keep` set the
compaction bounds `compact()` uses when the call names none.

The plugin's hook prints a session's notices (`ai-git-inbox notices`). Then:

```sh
ai-git-inbox inbox                  # this session's messages and their state
ai-git-inbox read <id>              # print it and record a read receipt (alias: mark-read)
ai-git-inbox take <id>              # take its ACTIONS (needs an action-provider adapter)
ai-git-inbox settle <id>            # return it: its actions need nothing from you
ai-git-inbox status <id>            # each recipient's state, from any machine
ai-git-inbox confirm <id>           # as the sender, confirm a take
ai-git-inbox whoami                 # the address this session sends as
```

`take --action ID@REPO` (repeatable) takes only those actions, and `--keep-status` records an
action you already hold as it is. `settle` asks the action provider about each action without
writing it; one it cannot settle refuses the settle, and `--left-unassigned <reason>` settles
an action deliberately left unassigned.

`parse <files>` parses files on disk; `parse --source <inbox>` reads the fetched inbox refs
(the source name is the last part of `inbox_ref_prefix`, `ai-git-inbox` by default) and
`parse --source main` the remote's main branch. With `--source`, `--to-slug` keeps one
recipient's directory and `--since-hours` the files stamped that recently. `match` probes this
host's session directory when `--live` is not given.

`status_deadline_s` puts one deadline over every git call a `status` read makes, the fetch
included; past it `status` exits 1 with `status deadline exceeded (<n>s)` rather than print a
partial fold. `find_also` names local refs a lookup by id also searches, such as the
`refs/remotes/origin/main` a plain `git fetch` leaves; they are never fetched. A tool folding
many messages calls `cli.git_inbox_status_records(app, ids)`, one fetch and one pass for all.
`tracking_fallback` lets a lookup by id read the `refs/remotes/<remote>/<inbox prefix>` copies a
plain `git fetch` keeps when the inbox fetch failed.

## Output dialects

`cli_dialect = "git-inbox"` makes the CLI print what the `git-inbox` CLI this package was
extracted from printed, for callers that parse it:

| | `ai-git-inbox` (default) | `git-inbox` |
|---|---|---|
| program name and line prefix | `ai-git-inbox` | `git-inbox` |
| `--json` | one compact object per line | one indented document; `parse` prints a list |
| a refused send | `{"state": "refused", "reason", "detail"}` | `{"sent": false, "refused", "detail"}`; the detail starts `<reason>: ` |
| an `--action` entry that does not parse | `malformed-action` | `bad-action` |
| a refused lifecycle step | the send record; the locate step is `tip` | `{"ok": false, "refused", "detail"}`; the locate step is `message`, naming the read namespace and any `fetch failed (<reason>)` |
| `parse` with no input | reads the fetched inbox refs | exit 2: name files or `--source` |
| `parse` records | path as given, with `actions` | path relative to the checkout, no `actions`; text line `RE: <re>`; bodies checked against `max_bytes` |
| `parse` of a file it cannot read | an error record per file, the rest still parsed | one `{"error"}` record, exit 1 |
| `parse --source <inbox>` | fetches, then reads the fetched inbox refs | reads the remote-tracking `refs/remotes/<remote>/<inbox>/*` a plain `git fetch` left, without fetching; each record's `source` is the ref without `refs/remotes/` |
| `match` text line | `b=direct, c=broadcast` | `<machine>: direct b; broadcast c; pending -` |
| `status` of an id on no fetched ref | exit 7 at `tip` | exit 0, `found: false`, with `fetch` (`fetch failed (<reason>)` when it failed) and `last_watcher_fetch_at` |
| `send` | the core send path; `{"state", "sent", "id", "rung", ...}` | `ai_git_inbox.hosted`'s send steps in the `git-inbox` CLI's order, each host step a port (`docs/ports.md`): every refusal's detail starts `<reason>: `; an action refusal is `{"sent": false, "refused", "action", "detail"}`; a dry run is `{"sent": false, "dry_run": true, "id", "path", "text"}`; a send prints the sender's outcome record, `queued` (exit 0) when the journal holds an unlanded message, and `state: failed` (exit 1) when neither landed nor journaled |
| `read`, `mark-read` with a `Reads` adapter | the package's read | its steps in the `git-inbox` CLI's order: one indented list of `{id, ok, refused, detail, already_marked, has_actions, text}` in `--json`, else each text and `<verb> refused at <step>: <detail>`; the adapter's last step sets the exit |
| `inbox` with an `InboxListing` adapter | the package's inbox | the listing's rows as one indented list, or `<state>  <id>  <location>` per row; exit 1 with `{"ok": false, "error"}` when it cannot list |
| `take`, `settle`, `confirm` | `lifecycle`'s steps; one receipt commit per recipient | `ai_git_inbox.hosted`'s steps in the `git-inbox` CLI's order, each host step a port (`docs/ports.md`): an unread recipient refuses at `state` with `<refusal> (state <label>)`, every receipt lands in one commit, and each prints `<event> <id> for <recipient>; verify: git show <remote>/<ref>:<path>` (`{"ok", "receipts", "pending", "reason"}` in `--json`; exit 1 while pending) |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | done; a send reported `queued` also exits 0 |
| 1 | a git or store step failed, or a send is neither landed nor queued |
| 2 | usage |
| 5 | refused before any write: bad address, unknown machine, unresolved sender, oversize, secret shape, no store for the rung |
| 6 | an action check refused the send before any write |
| 7 | a lifecycle verb refused at a named step |

A refusal before any write (exit 5) includes `body-file-unreadable`, `broadcast-needs-reason`,
`broadcast-reason-unknown`, `unknown-session` and, for `match`,
`machine-unresolved`.

## Further reading

- [Address grammar](address-grammar.md)
- [Envelope format](envelope-format.md)
- [Ports](ports.md), including the `MessageStore` port and its conformance suite
