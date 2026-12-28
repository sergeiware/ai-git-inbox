"""The message file format, the address grammar and recipient matching."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import pytest

from git_inbox import envelope as env
from git_inbox.address import Address, AddressError, parse_address, parse_addresses
from git_inbox.config import Layout

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "synthetic"
LEGACY_LAYOUT = Layout(inbox_dir="notes/inbox")
NOW = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)
ALPHA = Address("example-alpha", "example-host-a")
BETA = Address("example-beta", "example-host-b")


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_given_the_fixtures_when_regenerated_then_the_bytes_are_unchanged():
    import importlib.util

    spec = importlib.util.spec_from_file_location("generate", FIXTURES / "generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name, text in module.fixtures().items():
        assert _fixture(name) == text, name


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a@m", Address("a", "m")),
        ("*@m", Address("*", "m")),
        ("machine:m", Address("*", "m")),
        ("fleet", Address("*", "*")),
        ("fleet:*", Address("*", "*")),
    ],
)
def test_given_an_address_or_alias_when_parsed_then_it_is_canonical(text, expected):
    assert parse_address(text) == expected


@pytest.mark.parametrize("text", ["", "a@m,", "A@m", "a@", "-a@m", "a@m.p"])
def test_given_a_bad_address_list_when_parsed_then_it_is_refused(text):
    with pytest.raises(AddressError):
        parse_addresses(text)


def test_given_a_repeated_entry_when_parsed_then_it_is_kept_once_in_order():
    assert parse_addresses("b@m, a@m, b@m") == (Address("b", "m"), Address("a", "m"))


def test_given_a_current_file_when_parsed_and_formatted_then_the_text_is_unchanged():
    text = _fixture("current.md")
    parsed = env.parse_envelope(text, path="x.md", source="test")
    assert parsed.from_ == ALPHA
    assert parsed.to == (BETA, Address("*", "example-host-c"))
    assert parsed.actions == (env.Action("example-task-1", "example-repo"),)
    assert env.format_envelope(parsed) == text


def test_given_an_unknown_header_key_when_parsed_then_it_is_refused_as_a_bad_header_line():
    with pytest.raises(env.EnvelopeError) as raised:
        env.parse_envelope(_fixture("unknown-key.md"), path="x.md", source="test")
    assert raised.value.reason == "malformed:header-line"


def test_given_a_legacy_parenthetical_header_when_parsed_then_it_names_slug_and_machine():
    parsed = env.parse_envelope(_fixture("legacy-header.md"), path="x.md", source="main")
    assert (parsed.from_, parsed.to) == (ALPHA, (BETA,))
    assert parsed.addressing == env.ADDRESSING_LEGACY_HEADER
    assert parsed.id == "main:x.md"


def test_given_a_parenthetical_that_is_not_a_machine_when_parsed_then_it_reads_any_machine():
    parsed = env.parse_envelope(_fixture("legacy-prose.md"), path="x.md", source="main")
    assert parsed.from_ == Address("example-alpha", "*")
    assert parsed.to == (Address("example-beta", "*"),)


def test_given_a_headerless_file_in_a_recipient_directory_when_parsed_then_the_dir_addresses_it():
    parsed = env.parse_envelope(
        _fixture("headerless.md"),
        path="notes/inbox/example-beta/2026-01-02T030405Z-from-example-alpha.md",
        source="main",
        layout=LEGACY_LAYOUT,
    )
    assert parsed.to == (Address("example-beta", "*"),)
    assert parsed.addressing == env.ADDRESSING_LEGACY_DIRECTORY


def test_given_a_headerless_file_outside_a_recipient_directory_when_parsed_then_it_is_unaddressed():
    with pytest.raises(env.EnvelopeError) as raised:
        env.parse_envelope(_fixture("headerless.md"), path="notes/inbox/x.md", source="main")
    assert raised.value.reason == "unaddressed"


def test_given_a_body_over_the_cap_when_built_then_it_is_refused_naming_both_sizes():
    with pytest.raises(env.SendRefused) as raised:
        env.build_message(sender=ALPHA, to=(BETA,), re="hi", body="x" * 11, max_bytes=10)
    assert raised.value.reason == "oversize"
    assert "12 bytes" in str(raised.value) and "max_bytes is 10" in str(raised.value)


def test_given_a_body_of_exactly_the_cap_without_a_newline_when_built_then_it_is_refused():
    with pytest.raises(env.SendRefused) as raised:
        env.build_message(sender=ALPHA, to=(BETA,), re="hi", body="x" * 10, max_bytes=10)
    assert raised.value.reason == "oversize"
    assert "11 bytes" in str(raised.value) and "max_bytes is 10" in str(raised.value)

    message = env.build_message(
        sender=ALPHA, to=(BETA,), re="hi", body="x" * 9 + "\n", max_bytes=10
    )
    assert message.envelope.body == "x" * 9 + "\n"


@pytest.mark.parametrize(
    ("secret", "shape"),
    [
        ("AKIA" + "ABCDEFGHIJKLMNOP", "aws-access-key-id"),
        ("ghp_" + "a" * 30, "github-token"),
        ("sk-" + "b" * 30, "sk-api-key"),
        ("Bearer " + "c" * 20, "bearer-token"),
    ],
)
def test_given_a_secret_shape_when_built_then_it_is_refused_naming_the_class_not_the_text(
    secret, shape
):
    with pytest.raises(env.SendRefused) as raised:
        env.build_message(sender=ALPHA, to=(BETA,), re="hi", body=f"value {secret}")
    assert raised.value.reason == "secret-shape"
    assert shape in str(raised.value)
    assert secret not in str(raised.value)


def test_given_a_deny_literal_when_built_then_it_is_refused_as_the_deny_class():
    with pytest.raises(env.SendRefused) as raised:
        env.build_message(
            sender=ALPHA, to=(BETA,), re="Project Lantern", body="x", deny_literals=("lantern",)
        )
    assert env.DENY_PATTERN_CLASS in str(raised.value)
    assert "Lantern" not in str(raised.value)


def test_given_a_launch_event_when_built_then_the_body_is_its_json_carrier_and_parses_back():
    event = {"kind": "relaunch", "session": "example-alpha"}
    message = env.build_message(
        sender=ALPHA, to=(BETA,), re="hi", body="start", launch_event=event, now=NOW
    )
    assert message.text.split("\n\n", 1)[1] == (
        '{"message":"start","launch_event":{"kind":"relaunch","session":"example-alpha"}}\n'
    )
    assert message.envelope.launch_event == event


def test_given_a_launch_event_that_fits_only_unwrapped_when_built_then_it_is_refused_as_oversize():
    env.build_message(sender=ALPHA, to=(BETA,), re="hi", body="x" * 9, max_bytes=10)
    with pytest.raises(env.SendRefused) as raised:
        env.build_message(
            sender=ALPHA, to=(BETA,), re="hi", body="x" * 9, launch_event={}, max_bytes=10
        )
    assert raised.value.reason == "oversize"


def test_given_a_secret_shape_inside_the_launch_event_when_built_then_it_is_refused():
    with pytest.raises(env.SendRefused) as raised:
        env.build_message(
            sender=ALPHA, to=(BETA,), re="hi", body="b", launch_event={"t": "ghp_" + "a" * 30}
        )
    assert raised.value.reason == "secret-shape"


def test_given_forwarded_for_and_a_lease_stamp_when_built_then_both_headers_parse_back():
    message = env.build_message(
        sender=ALPHA,
        to=(BETA,),
        re="hi",
        body="b",
        now=NOW,
        forwarded_for="example-router@example-host-a",
        firstmate_lease="epoch-7",
    )
    header = message.text.split("\n\n", 1)[0].splitlines()
    assert header[-2:] == [
        "FORWARDED-FOR: example-router@example-host-a",
        "FIRSTMATE-LEASE: epoch-7",
    ]
    assert message.envelope.forwarded_for == "example-router@example-host-a"
    assert message.envelope.firstmate_lease == "epoch-7"


def test_given_none_of_the_three_keywords_when_built_then_the_text_has_neither_header():
    message = env.build_message(sender=ALPHA, to=(BETA,), re="hi", body="b", now=NOW)
    assert "FORWARDED-FOR" not in message.text and "FIRSTMATE-LEASE" not in message.text
    assert message.text.endswith("\n\nb\n") and message.envelope.launch_event is None


def test_given_no_id_when_built_then_the_id_follows_the_stamp_pattern_and_the_path_its_recipient():
    message = env.build_message(sender=ALPHA, to=(BETA,), re="hi", body="b", now=NOW)
    assert re.fullmatch(
        r"2026-01-02T0304Z-example-alpha-example-host-a-[0-9a-f]{4}", message.envelope.id
    )
    assert message.path == ".git-inbox/example-beta/2026-01-02T030405Z-from-example-alpha.md"


def test_given_an_explicit_id_and_several_recipients_when_built_then_the_header_carries_it():
    message = env.build_message(
        sender=ALPHA,
        to=(BETA, Address("*", "m")),
        re="hi",
        body="b",
        message_id="custom-1",
        now=NOW,
    )
    assert message.envelope.id == "custom-1"
    assert "\nID: custom-1\n" in message.text
    assert message.path.startswith(".git-inbox/_broadcast/")


def test_given_a_direct_and_a_broadcast_entry_when_matched_then_the_direct_wins():
    result = env.match_recipients(
        parse_addresses("a@m, *@m"), machine="m", live=lambda: ["a", "b", "c"]
    )
    assert result.classes() == {"a": "direct", "b": "broadcast", "c": "broadcast"}


def test_given_a_named_target_with_no_session_when_matched_then_it_is_pending():
    result = env.match_recipients(parse_addresses("z@m"), machine="m", live=lambda: ["a"])
    assert (result.direct, result.pending) == ((), ("z",))


def test_given_a_failed_live_probe_when_matched_then_broadcast_is_undetermined_not_empty():
    def broken():
        raise RuntimeError("probe")

    result = env.match_recipients(parse_addresses("*@m, a@m"), machine="m", live=broken)
    assert result.broadcast is None and result.pending == ("a",)
    assert result.reason.startswith(env.REASON_LIVE_UNAVAILABLE)


def test_given_another_machine_when_matched_then_it_is_not_for_this_machine():
    result = env.match_recipients(parse_addresses("a@n"), machine="m", live=lambda: ["a"])
    assert not result.for_this_machine
    assert result.reason == env.REASON_NOT_FOR_THIS_MACHINE
