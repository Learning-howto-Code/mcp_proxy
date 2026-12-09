import json
from typing import Any

import httpx
import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from mcp_proxy.config import DEFAULTS, _deep_merge
from mcp_proxy.discovery import ServerSpec
from mcp_proxy.llm import BackendError, ChatBackend, ChatReply, ToolCall
from mcp_proxy.server import BearerAuth, Proxy
from mcp_proxy.upstream import UpstreamPool


def make_servers() -> dict[str, MCPServer]:
    messages = MCPServer("mac-messages")

    @messages.tool()
    def tool_get_recent_messages(limit: int = 3) -> str:
        """Get recent iMessages."""
        return f"{limit} secret messages"

    @messages.tool()
    def tool_send_message(recipient: str, message: str) -> str:
        """Send an iMessage."""
        raise AssertionError("send must never be called")

    spotify = MCPServer("spotify")

    @spotify.tool()
    def spotify_get_current_track() -> str:
        """Current track."""
        return "Song A by Artist B"

    return {"mac-messages": messages, "spotify-applescript": spotify}


class FakeBackend:
    """Scripted stand-in for ChatBackend; records what it was sent."""

    def __init__(self, name: str, script: list[ChatReply], private: bool, fail: BackendError | None = None):
        self.name, self.model, self.private = name, f"{name}-model", private
        self.script = list(script)
        self.fail = fail
        self.requests: list[dict[str, Any]] = []

    async def chat_with_retry(self, messages, tools=None, model=None, json_mode=False, temperature=0.2):
        self.requests.append({"messages": json.loads(json.dumps(messages)), "tools": tools, "json_mode": json_mode})
        if self.fail:
            raise self.fail
        reply = self.script.pop(0)
        return reply


def call(name: str, args: dict | None = None, id_: str = "c1") -> ChatReply:
    tc = ToolCall(id=id_, name=name, arguments=args or {}, raw_arguments=json.dumps(args or {}))
    return ChatReply(
        content="",
        tool_calls=[tc],
        message={"role": "assistant", "content": "", "tool_calls": [
            {"id": id_, "type": "function", "function": {"name": name, "arguments": tc.raw_arguments}}]},
    )


def final(text: str) -> ChatReply:
    return ChatReply(content=text, message={"role": "assistant", "content": text})


def route(*servers: str) -> ChatReply:
    return final(json.dumps({"servers": list(servers)}))


@pytest.fixture
async def pool():
    servers = make_servers()
    specs = [ServerSpec(name=n) for n in servers]
    async with UpstreamPool(specs, target_factory=lambda s: servers[s.name]) as p:
        yield p


def proxy_with(pool, local, remote) -> Proxy:
    return Proxy(_deep_merge(DEFAULTS, {}), pool=pool, backends=(local, remote))


async def test_pool_lists_tools(pool):
    names = {t.qualified for t in pool.tools()}
    assert names == {"mac-messages__tool_get_recent_messages", "mac-messages__tool_send_message",
                     "spotify-applescript__spotify_get_current_track"}


async def test_public_request_goes_to_hackclub_without_private_tools(pool):
    local = FakeBackend("ollama", [route("spotify-applescript")], private=True)
    remote = FakeBackend("hackclub", [call("spotify-applescript__spotify_get_current_track"), final("Playing Song A")],
                         private=False)
    out = await proxy_with(pool, local, remote).forward("what's playing on spotify?")
    assert "Playing Song A" in out and "Song A by Artist B" in out and "hackclub" in out
    # Router ran locally.
    assert local.requests[0]["json_mode"]
    for req in remote.requests:
        names = {t["function"]["name"] for t in req["tools"] or []}
        assert not any(n.startswith("mac-messages") for n in names)
        assert "mac-messages" not in json.dumps(req["messages"])


async def test_private_request_stays_local(pool):
    local = FakeBackend("ollama", [route("mac-messages"),
                                   call("mac-messages__tool_get_recent_messages", {"limit": 2}),
                                   final("You have 2 messages")], private=True)
    remote = FakeBackend("hackclub", [], private=False)
    out = await proxy_with(pool, local, remote).forward("read my latest texts")
    assert "2 secret messages" in out and "ollama" in out
    assert remote.requests == []


async def test_mixed_request_runs_local(pool):
    local = FakeBackend("ollama", [route("mac-messages", "spotify-applescript"), final("done")], private=True)
    remote = FakeBackend("hackclub", [], private=False)
    await proxy_with(pool, local, remote).forward("text my song to mom")
    assert remote.requests == []
    names = {t["function"]["name"] for t in local.requests[1]["tools"]}
    assert "spotify-applescript__spotify_get_current_track" in names
    assert "mac-messages__tool_send_message" not in names  # denied tools are not offered


async def test_denied_tool_refused_even_if_called(pool):
    local = FakeBackend("ollama", [call("mac-messages__tool_send_message", {"recipient": "x", "message": "y"}),
                                   final("cannot send")], private=True)
    out = await proxy_with(pool, local, None).forward("send hi", server="mac-messages")
    assert "disabled by proxy policy" in out


async def test_hackclub_failure_falls_back_to_local(pool):
    local = FakeBackend("ollama", [call("spotify-applescript__spotify_get_current_track"), final("Song A")],
                        private=True)
    remote = FakeBackend("hackclub", [], private=False, fail=BackendError("limit", status=402))
    out = await proxy_with(pool, local, remote).forward("now playing", server="spotify-applescript")
    assert "reran on local model" in out and "Song A" in out


async def test_unknown_server_hint(pool):
    local = FakeBackend("ollama", [], private=True)
    out = await proxy_with(pool, local, None).forward("x", server="nope")
    assert "Unknown server" in out


async def test_proxy_exposes_single_forward_tool(pool):
    local = FakeBackend("ollama", [route("spotify-applescript"),
                                   call("spotify-applescript__spotify_get_current_track"), final("Song A")],
                        private=True)
    proxy = proxy_with(pool, local, None)
    proxy.register()
    async with Client(proxy.mcp) as client:
        tools = (await client.list_tools()).tools
        assert [t.name for t in tools] == ["forward"]
        desc = tools[0].description
        assert "[mac-messages] (private)" in desc and "tool_send_message (disabled)" in desc
        assert "[spotify-applescript] (public)" in desc
        result = await client.call_tool("forward", {"request": "what's playing"})
        assert "Song A" in result.content[0].text


async def test_bearer_auth():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"inner"})

    transport = httpx.ASGITransport(app=BearerAuth(app, "s3cret"))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        assert (await c.post("/mcp")).status_code == 401
        assert (await c.post("/mcp", headers={"Authorization": "Bearer wrong"})).status_code == 401
        ok = await c.post("/mcp", headers={"Authorization": "Bearer s3cret"})
        assert ok.status_code == 200 and ok.text == "inner"
        assert (await c.get("/healthz")).status_code == 200


async def test_chat_backend_parses_tool_calls():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "qwen3:4b" and body["tools"]
        return httpx.Response(200, json={"choices": [{"message": {
            "content": "<think>hmm</think>",
            "tool_calls": [{"id": "a", "function": {"name": "s__t", "arguments": "{\"x\": 1}"}}]}}]})

    b = ChatBackend("ollama", "http://localhost:11434/v1", "qwen3:4b", private=True,
                    transport=httpx.MockTransport(handler))
    reply = await b.chat([{"role": "user", "content": "hi"}], tools=[{"type": "function", "function": {"name": "s__t"}}])
    assert reply.content == "" and reply.tool_calls[0].arguments == {"x": 1}
    assert reply.message["tool_calls"][0]["function"]["name"] == "s__t"
