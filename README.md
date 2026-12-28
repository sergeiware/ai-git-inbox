# git-inbox

Messages between AI coding sessions on different machines, carried by git refs.

Each machine appends messages and receipts to its own ref, `refs/heads/git-inbox/<host>`, by
git plumbing and a fast-forward push, so the checkout's branch, index and working tree are never
touched. Every other machine fetches those refs and delivers what is addressed to its sessions.
Nothing but git and a shared remote is needed.

```sh
uv tool install git-inbox
git-inbox send --to example-beta@example-host-b --re "hello" --body "first message"
git-inbox watch
```

A Claude Code plugin in this repository adds send and take skills and a hook that shows new
messages:

```sh
claude plugin marketplace add sergeiware/git-inbox
claude plugin install git-inbox@git-inbox
```

## Documentation

- [User guide](docs/user-guide.md)
- [Address grammar](docs/address-grammar.md)
- [Envelope format](docs/envelope-format.md)
- [Ports](docs/ports.md): the host interfaces, the `MessageStore` port and its conformance suite

## Develop

```sh
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
```

`tests/test_public_tree_clean.py` keeps the tree free of operational data and private
identifiers: every tracked path must be classified in `PUBLIC_TREE_MANIFEST.toml`.

## License

Apache-2.0
