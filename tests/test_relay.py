import asyncio
import time

import pytest

from mcp_proxy.config import DEFAULTS, _deep_merge
from mcp_proxy.policy import Policy
from mcp_proxy.relay import JobStore, MacDropped, MacLink, MacUnreachable, Relay
from mcp_proxy.server import Proxy

from test_worker import FakeBackend, allow_all, call, final, pool  # noqa: F401 - pool is a fixture


class FakeLink:
    """Stands in for MacLink; `up` decides health, `fail` makes the next forward raise."""

    def __init__(self):
        self.up = False
        self.fail = None
        self.hang = False
        self.calls = []

    async def healthy(self):
        return self.up

    async def description(self):
        return "Mac forward tool"

    async def forward(self, request, server=None, read_only=False):
        self.calls.append((request, server, read_only))
        if self.hang:
            await asyncio.Event().wait()  # never answers, like a Mac that went to sleep mid-request
        if self.fail:
            exc, self.fail = self.fail, None
            raise exc
        return f"answer to {request!r} read_only={read_only}"


def make_relay(link) -> Relay:
    cfg = _deep_merge(DEFAULTS, {"auth": {"token_env": "NO_SUCH_VAR", "keychain_service": None}})
    return Relay(cfg, link=link, store=JobStore(":memory:"))


def job_id(text: str) -> str:
    return text.split("job `", 1)[1].split("`", 1)[0]


async def test_online_passes_through():
    link = FakeLink()
    link.up = True
    relay = make_relay(link)
    out = await relay.forward("what's playing")
    assert out == "answer to \"what's playing\" read_only=False"
    assert relay.store.pending() == []


async def test_offline_queues_then_runs_read_only_when_back():
    link = FakeLink()
    relay = make_relay(link)
    out = await relay.forward("read my texts", "mac-messages")
    assert "offline" in out and "get_result" in out and link.calls == []
    jid = job_id(out)
    assert "waiting for the Mac" in await relay.get_result(jid)

    link.up = True
    assert await relay.check()
    assert await relay.drain() == 1
    [(sent, server, read_only)] = link.calls
    assert (server, read_only) == ("mac-messages", True)
    assert sent.startswith("[Sent ") and "tomorrow" in sent and sent.endswith("\nread my texts")
    res = await relay.get_result(jid)
    assert "read-only" in res and "read my texts" in res and "read_only=True" in res


async def test_unreachable_during_forward_queues():
    link = FakeLink()
    link.up = True
    relay = make_relay(link)
    await relay.check()
    link.fail = MacUnreachable("refused")
    out = await relay.forward("list events")
    assert "queued as job" in out and not relay.online


async def test_dropped_mid_request_says_unknown_and_queues():
    link = FakeLink()
    link.up = True
    relay = make_relay(link)
    await relay.check()
    link.fail = MacDropped("reset")
    out = await relay.forward("skip song")
    assert "went offline while this request was running" in out
    assert len(relay.store.pending()) == 1


async def test_drain_stops_when_mac_vanishes_and_gives_up_after_3():
    link = FakeLink()
    relay = make_relay(link)
    jid = job_id(await relay.forward("a"))
    link.up = True
    for attempt in range(3):
        await relay.check()
        link.fail = MacUnreachable("gone")
        await relay.drain()
    assert "failed after 3 attempts" in await relay.get_result(jid)


async def test_expired_jobs():
    link = FakeLink()
    relay = make_relay(link)
    jid = job_id(await relay.forward("old"))
    relay.store.update(jid, created=time.time() - 25 * 3600)
    link.up = True
    await relay.check()
    assert await relay.drain() == 0
    assert "expired" in await relay.get_result(jid) and link.calls == []


async def test_unknown_job():
    assert "No job" in await make_relay(FakeLink()).get_result("nope")


async def test_restart_requeues_running(tmp_path):
    store = JobStore(tmp_path / "r.db")
    job = store.add("x", None)
    store.update(job.id, status="running")
    assert [j.id for j in JobStore(tmp_path / "r.db").pending()] == [job.id]


async def test_maclink_against_real_proxy_in_process(pool):  # noqa: F811
    local = FakeBackend("ollama", [call("mac-messages__tool_get_recent_messages"), final("2 texts")], private=True)
    proxy = Proxy(_deep_merge(DEFAULTS, {}), pool=pool, backends=(local, None), screener=allow_all())
    proxy.register()
    link = MacLink("http://mac/mcp", None, target_factory=lambda: proxy.mcp, health=lambda: True)
    out = await link.forward("read texts", "mac-messages", read_only=True)
    assert "2 texts" in out and "ran read-only" in out
    names = {t["function"]["name"] for t in local.requests[0]["tools"]}
    assert names == {"mac-messages__tool_get_recent_messages", "mac-messages__tool_find_contact"}
    assert "Run a task on the user's Mac" in (await link.description() or "")


async def test_maclink_unreachable():
    def boom():
        raise ConnectionError("refused")

    link = MacLink("http://mac/mcp", None, target_factory=boom, health=lambda: False)
    with pytest.raises(MacUnreachable):
        await link.forward("x")


@pytest.mark.parametrize("name, expected", [
    ("tool_get_recent_messages", True), ("tool_send_message", False), ("spotify_next_track", False),
    ("spotify_get_volume", True), ("list_events", True), ("create_event", False), ("camera_snapshot", False),
    ("design_guidance", False), ("getCurrentlyPlaying", True), ("tool_get_attachment", False),
])
def test_read_only_names(name, expected):
    assert Policy.tool_read_only(name) is expected


def test_read_only_hints():
    assert Policy.tool_read_only("weird_tool", read_only_hint=True)
    assert not Policy.tool_read_only("weird_tool")
    assert not Policy.tool_read_only("get_thing", read_only_hint=True, destructive_hint=True)
    assert not Policy.tool_read_only("send_thing", read_only_hint=True)


async def test_mac_sleeping_mid_drain_requeues_without_using_an_attempt():
    link = FakeLink()
    relay = make_relay(link)
    relay.poll = 0.01
    jid = job_id(await relay.forward("what's on tomorrow"))
    link.up, link.hang = True, True
    await relay.check()

    async def lid_closed():
        await asyncio.sleep(0.03)
        link.up = False

    closer = asyncio.create_task(lid_closed())
    assert await asyncio.wait_for(relay.drain(), 2) == 0
    await closer
    job = relay.store.get(jid)
    assert job.status == "queued" and job.attempts == 0 and "asleep" in job.note
    assert not relay.online


async def test_mac_sleeping_mid_forward_answers_quickly_with_job():
    link = FakeLink()
    link.up = True
    relay = make_relay(link)
    relay.poll = 0.01
    await relay.check()
    link.hang = True

    async def lid_closed():
        await asyncio.sleep(0.03)
        link.up = False

    closer = asyncio.create_task(lid_closed())
    out = await asyncio.wait_for(relay.forward("list events"), 2)
    await closer
    assert "went offline while this request was running" in out and "queued as job" in out
