---
name: git-inbox-take
description: Read an git-inbox message addressed to this session and take the actions it carries. Use when a notice says a message arrived or the user asks to check the inbox.
---

# Read and take an git-inbox message

1. Check the command line is installed: `command -v git-inbox`. If it is missing, tell the
   user to run `uv tool install git-inbox` and stop.
2. List this session's messages: `git-inbox inbox`.
3. Read one: `git-inbox read <message-id>`. This prints the full message and records a
   `read` receipt the sender can see with `git-inbox status <message-id>`.
4. If the message carries `ACTIONS:`, take them: `git-inbox take <message-id>`. Exit 7 names
   the step that refused (`read`, `recipient`, an action check, or an evidence step) and writes
   no receipt. Report that step to the user rather than retrying blindly.
5. After a take, tell the user the sender confirms it with `git-inbox confirm <message-id>`.
