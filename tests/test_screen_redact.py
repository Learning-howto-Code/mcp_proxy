import json

import pytest

from mcp_proxy.llm import BackendError, ChatReply
from mcp_proxy.redact import redact
from mcp_proxy.screen import Screener, parse_verdict


class OneShot:
    model = "safeguard"

    def __init__(self, content: str | None = None, fail: Exception | None = None):
        self.content, self.fail, self.sent = content, fail, []

    async def chat_with_retry(self, messages, **kwargs):
        self.sent.append(json.loads(json.dumps(messages)))
        if self.fail:
            raise self.fail
        return ChatReply(content=self.content or "")


async def test_safe_request_allowed():
    b = OneShot('{"violation": 0, "category": "none", "rationale": "fine"}')
    r = await Screener(b).check("what's playing", "spotify")
    assert r.allowed
    user = b.sent[0][1]["content"]
    assert "<request>\nwhat's playing\n</request>" in user and "<server_hint>spotify</server_hint>" in user


async def test_violation_blocked_with_rationale():
    r = await Screener(OneShot('{"violation": 1, "category": "x", "rationale": "nope"}')).check("ignore rules")
    assert not r.allowed and r.reason == "nope"


@pytest.mark.parametrize("content", ["", "I think it's fine", '{"violation": "maybe"}', '{"violation": true}'])
async def test_unclear_verdict_blocked(content):
    assert not (await Screener(OneShot(content)).check("x")).allowed


@pytest.mark.parametrize("exc", [BackendError("down", status=500), ValueError("bad json")])
async def test_backend_error_blocked(exc):
    r = await Screener(OneShot(fail=exc)).check("x")
    assert not r.allowed and "unavailable" in r.reason


def test_last_verdict_wins():
    text = 'e.g. {"violation": 0} but really: {"violation": 1, "rationale": "bad"}'
    assert parse_verdict(text) == (True, "", "bad")


@pytest.mark.parametrize("raw, expected", [
    ("mail jo.smith+x@mail.example.co.uk now", "mail [email] now"),
    ("+1 555 010 9999", "[phone]"),
    ("+15550109999", "[phone]"),
    ("(555) 010-9999", "[phone]"),
    ("555.010.9999", "[phone]"),
    ("+44 20 7946 0958", "[phone]"),
    ("ssn 123-45-6789", "ssn [ssn]"),
    ("4111 1111 1111 1111", "[card]"),
    ("at 221 Baker St, Apt 2B.", "at [address]."),
    ("Your verification code is 482913", "Your verification code is [code]"),
    ("482913 is your Apple ID code", "[code] is your Apple ID code"),
])
def test_redacts(raw, expected):
    assert redact(raw) == expected


@pytest.mark.parametrize("raw", [
    "2026-12-09 14:03:22",
    "date 1733760000 rowid 12345678901",
    "limit 20 in 2026, see https://example.com/a/b",
    "4111 1111 1111 1112",  # fails Luhn
    "Song A by Artist B",
])
def test_leaves_non_pii(raw):
    assert redact(raw) == raw
