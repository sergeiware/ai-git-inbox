# git-inbox plugin for Claude Code

Two skills and one hook over the `git-inbox` command line.

- `git-inbox-send` sends a message to another session.
- `git-inbox-take` reads a message and takes the actions it carries.
- The hook runs `git-inbox notices` at session start and on each prompt, so a message the
  watcher delivered shows up in the session.

The plugin needs the command line on `PATH`:

```sh
uv tool install git-inbox
```

Install the plugin from this repository:

```sh
claude plugin marketplace add sergeiware/git-inbox
claude plugin install git-inbox@git-inbox
```
