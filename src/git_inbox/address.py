"""`<session>@<host>`: the one form that names a session and the host it runs on.

`*@<host>` is every session on a host and `*@*` every session everywhere. Two aliases are
accepted and normalised: `machine:<host>` reads `*@<host>`, and `fleet` or `fleet:*` read `*@*`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

WILDCARD = "*"
NAME = r"[a-z0-9][a-z0-9-]*"
NAME_RE = re.compile(rf"^{NAME}$")
_ADDRESS_RE = re.compile(rf"^({NAME}|\*)@({NAME}|\*)$")


class AddressError(ValueError):
    """An address outside the grammar. The message names the address."""


@dataclass(frozen=True)
class Address:
    """`slug@machine`, either side possibly `*`."""

    slug: str
    machine: str

    def __str__(self) -> str:
        return f"{self.slug}@{self.machine}"

    @property
    def is_broadcast(self) -> bool:
        return self.slug == WILDCARD


def session_address(machine: str, slug: str) -> str:
    return str(Address(slug=slug, machine=machine))


def _alias(text: str) -> str:
    if text in ("fleet", "fleet:*"):
        return "*@*"
    if text.startswith("machine:"):
        return f"*@{text.removeprefix('machine:')}"
    return text


def parse_address(text: str) -> Address:
    """One address in canonical form."""
    raw = text.strip()
    match = _ADDRESS_RE.match(_alias(raw))
    if match is None:
        raise AddressError(f"not a slug@machine address: {raw!r}")
    return Address(slug=match.group(1), machine=match.group(2))


def parse_addresses(text: str) -> tuple[Address, ...]:
    """A comma-separated list, de-duplicated in order. An empty list or entry is refused."""
    if not text.strip():
        raise AddressError("empty address list")
    addresses: list[Address] = []
    for part in text.split(","):
        if not part.strip():
            raise AddressError(f"empty entry in address list {text.strip()!r}")
        address = parse_address(part)
        if address not in addresses:
            addresses.append(address)
    return tuple(addresses)


def format_addresses(addresses: Iterable[Address]) -> str:
    return ", ".join(str(address) for address in addresses)
