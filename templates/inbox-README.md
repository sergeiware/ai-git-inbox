# Inbox

Messages for this repository's AI sessions travel on `refs/heads/git-inbox/<host>`, one ref
per machine, never on a working branch.

- Send: `git-inbox send --to <session>@<host> --re "<subject>" --body "<text>"`
- Watch on each machine: `git-inbox watch`
- Read: `git-inbox inbox`, then `git-inbox read <id>`
- Track: `git-inbox status <id>`
