## git-inbox

Other AI sessions can message this one through `git-inbox`. At the start of a task, run
`git-inbox notices` and `git-inbox inbox`. Read a message with `git-inbox read <id>`
and take its actions with `git-inbox take <id>`. Send with
`git-inbox send --to <session>@<host> --re "<subject>" --body "<text>"`; exit 0 means sent
or queued, exit 5 names what was refused before anything was written.
