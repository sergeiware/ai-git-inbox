# Address grammar

```text
address-list = address *("," address)
address      = target "@" host / "machine:" host / "fleet" / "fleet:*"
target       = name / "*"
host         = name / "*"
name         = [a-z0-9][a-z0-9-]*
```

| Address | Reaches |
|---|---|
| `example-beta@example-host-b` | that session |
| `*@example-host-b`, `machine:example-host-b` | every session on that host |
| `*@*`, `fleet`, `fleet:*` | every session on every host |

A list is de-duplicated in order. An empty list, an empty entry or any other form is refused
with exit 5. When one list names a session directly and also covers it with a `*@<host>` entry,
the session gets one `direct` notice and the others on that host get `broadcast` notices.

`git-inbox match --to <list> --machine <host> --live <a,b>` shows what a list reaches.

A sender is always one session on one host, never `*`.
