---
name: git-inbox-send
description: Send a message to another AI session through git-inbox. Use when asked to message, notify or hand work to a session on this or another machine.
---

# Send an git-inbox message

1. Check the command line is installed: `command -v git-inbox`. If it is missing, tell the
   user to run `uv tool install git-inbox` and stop.
2. Address the recipient as `<session>@<host>`. `*@<host>` reaches every session on a host and
   `fleet` reaches every session everywhere. Run `git-inbox match --to <address>` to check
   who an address reaches.
3. Send:

   ```sh
   git-inbox send --to <session>@<host> --re "<one-line subject>" --body-file <path>
   ```

   Use `--body "<text>"` for a short body. Add `--action <task-id>@<repo>` for each task the
   recipient should take; that needs an action-provider adapter in `git-inbox.toml`.
4. Read the result. Exit 0 with `sent` means the message is on the remote; exit 0 with
   `queued` means it will be resent by `git-inbox watch`, so do not send it again. Exit 5
   names what was refused before anything was written (a bad address, an unknown machine, an
   oversize body, a secret-shaped value). Fix that and send again.
5. Tell the user the message id and the `verify:` command the send printed.
