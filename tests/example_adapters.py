"""Adapters the CLI tests load through `[adapters]`, steered by the module-level `BEHAVIOUR`."""

from __future__ import annotations

from git_inbox.ports import ActionCheck, ActionSettle, AddresseeVerdict

BEHAVIOUR: dict[str, str] = {}
TAKEN: dict[str, str] = {}
CALLS: list[tuple] = []


class Actions:
    def check(self, actions, *, allow_assigned, published_head=""):
        CALLS.append(("check", published_head))
        failure = BEHAVIOUR.get("check", "")
        if failure == "assigned" and allow_assigned:
            failure = ""
        return [ActionCheck(action=a, failure=failure) for a in actions]

    def take(self, action, taker, *, keep_status=False):
        CALLS.append(("take", str(action), keep_status))
        if BEHAVIOUR.get("take"):
            return BEHAVIOUR["take"]
        TAKEN[str(action)] = taker
        return ""

    def settle(self, action, taker, *, left_unassigned=None):
        if BEHAVIOUR.get("settle"):
            return ActionSettle(action=action, failure=BEHAVIOUR["settle"], detail=f"{action} open")
        return ActionSettle(
            action=action,
            settled=left_unassigned and "left-unassigned" or "closed",
            facts={"status": "closed"},
        )

    def verify(self, action, taker):
        if BEHAVIOUR.get("verify"):
            return BEHAVIOUR["verify"]
        return "" if TAKEN.get(str(action)) == taker else "assignee"


class Evidence:
    def prove(self, envelope, taker):
        return BEHAVIOUR.get("evidence", "")


class Addressees:
    def check(self, to):
        unknown = BEHAVIOUR.get("unknown", "")
        refused = tuple(str(a) for a in to if a.slug == unknown)
        return AddresseeVerdict(refused=refused, warnings=("roster is a day old",))


def actions(_config):
    return Actions()


def evidence(_config):
    return Evidence()


def addressees(_config):
    return Addressees()


LAST_FETCH_AT = "2026-01-02T03:04:05Z"


class Fetches:
    def last_fetch_at(self):
        return LAST_FETCH_AT


def fetches(_config):
    return Fetches()
