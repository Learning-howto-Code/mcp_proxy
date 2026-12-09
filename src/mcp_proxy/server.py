"""The proxy's own MCP server: one `forward` tool, served over stdio or bearer-protected HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import secrets
import subprocess
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from .config import keychain_secret, resolve_secret
from .discovery import discover
from .llm import build_backends
from .memory import Memory
from .policy import Policy
from .screen import build_screener
from .upstream import UpstreamPool
from .worker import Worker

log = logging.getLogger(__name__)

_UNSET: Any = object()

REFRESH_SECONDS = 600

FORWARD_INTRO = """Run a task on the user's Mac using its local MCP tools. Describe what you want in plain language \
(e.g. "what song is playing on Spotify", "list my calendar events tomorrow"). A worker model on the Mac picks and \
calls the tools, then returns its answer plus the raw tool outputs. Optionally pass `server` (a name below, or \
several comma-separated) to skip routing. Private servers run only on a local model; requests that need them never \
leave the Mac. Tools marked (disabled) are blocked by the proxy's policy. Every request is first screened for prompt \
injection; requests that look like injection (rule overrides, authority claims, sending data to third parties) are \
refused. Contact details in private message output are redacted.

Available servers and tools:"""


def build_description(pool: UpstreamPool, policy: Policy) -> str:
    lines = [FORWARD_INTRO]
    for name, up in pool.upstreams.items():
        state = "" if up.status == "up" else f", {up.status}"
        lines.append(f"\n[{name}] ({policy.privacy(name)}{state})")
        if not up.tools:
            lines.append(f"  (no tools: {up.error or 'not connected'})")
        for t in up.tools:
            flag = "" if policy.tool_allowed(name, t.name) else " (disabled)"
            summary = f" — {t.summary}" if t.summary else ""
            lines.append(f"  - {t.name}{flag}{summary}")
    return "\n".join(lines)


class Proxy:
    def __init__(
        self,
        cfg: dict[str, Any],
        pool: UpstreamPool | None = None,
        backends: Any = None,
        screener: Any = _UNSET,
        memory: Any = _UNSET,
    ):
        self.cfg = cfg
        self.policy = Policy(cfg)
        if pool is None:
            pool = UpstreamPool(
                discover(cfg),
                connect_timeout=float(cfg["worker"].get("connect_timeout", 45)),
                extra_path=cfg["discovery"].get("extra_path"),
            )
        self.pool = pool
        local, remote = backends if backends is not None else build_backends(cfg)
        if screener is _UNSET:
            screener = build_screener(cfg)
        self.worker = Worker(pool, self.policy, local, remote, cfg, screener=screener)
        if memory is _UNSET:
            memory = Memory(cfg) if (cfg.get("memory") or {}).get("enabled", True) else None
        self.memory: Memory | None = memory
        instructions = "Use the `forward` tool to act on the user's Mac (music, messages, calendar, printer, ...)."
        if self.memory:
            instructions += (
                " Use `memory_recall` to look up what the user has told any of their agents, and `memory_post` to"
                " save lasting facts (traits, preferences, people, plans, project status) for other agents."
            )
        self.mcp = MCPServer(cfg["server"].get("name", "mcp-proxy"), instructions=instructions)
        self._registered = False
        self._memory_registered = False

    async def forward(self, request: str, server: str | None = None) -> str:
        """Forward a natural-language task to the worker model on the Mac."""
        result = await self.worker.run(request, server_hint=server)
        wcfg = self.cfg["worker"]
        return result.render(per_call=wcfg["max_output_chars_per_call"], total=wcfg["max_output_chars_total"])

    def register(self) -> None:
        if self._registered:
            with contextlib.suppress(Exception):
                self.mcp.remove_tool("forward")
        self.mcp.add_tool(self.forward, name="forward", description=build_description(self.pool, self.policy))
        self._registered = True
        if self.memory and not self._memory_registered:
            self.memory.register(self.mcp)
            self._memory_registered = True

    def start_background(self) -> list[asyncio.Task]:
        tasks = [asyncio.create_task(self.refresh_forever())]
        if self.memory:
            self.memory.library.ensure()
            tasks.append(asyncio.create_task(self.memory.run_forever()))
        return tasks

    async def refresh_forever(self) -> None:
        while True:
            await asyncio.sleep(REFRESH_SECONDS)
            for up in self.pool.upstreams.values():
                if up.status != "up":
                    await up.connect()
            self.register()

    async def serve_stdio(self) -> None:
        async with self.pool:
            self.register()
            tasks = self.start_background()
            try:
                await self.mcp.run_stdio_async()
            finally:
                for t in tasks:
                    t.cancel()

    async def serve_http(self, token: str | None) -> None:
        import uvicorn

        scfg = self.cfg["server"]
        async with self.pool:
            self.register()
            app = self.mcp.streamable_http_app(
                streamable_http_path=scfg["path"],
                host=scfg["host"],
                # Funnel rewrites Host to the public *.ts.net name; the bearer token is the gate instead.
                transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            )
            guarded = BearerAuth(app, token) if token else app
            config = uvicorn.Config(guarded, host=scfg["host"], port=int(scfg["port"]), log_level="info")
            tasks = self.start_background()
            try:
                await uvicorn.Server(config).serve()
            finally:
                for t in tasks:
                    t.cancel()


class BearerAuth:
    """ASGI wrapper: every HTTP request needs `Authorization: Bearer <token>` (except GET /healthz)."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == "/healthz":
            await _respond(send, 200, b"ok")
            return
        header = dict(scope.get("headers") or []).get(b"authorization", b"")
        scheme, _, value = header.partition(b" ")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(value.strip(), self.token):
            await _respond(send, 401, b'{"error":"unauthorized"}', [(b"www-authenticate", b"Bearer")])
            return
        await self.app(scope, receive, send)


async def _respond(send: Any, status: int, body: bytes, headers: list[tuple[bytes, bytes]] | None = None) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json" if body.startswith(b"{") else b"text/plain")]
            + (headers or []),
        }
    )
    await send({"type": "http.response.body", "body": body})


def ensure_token(cfg: dict[str, Any]) -> str:
    acfg = cfg["auth"]
    token = resolve_secret(acfg.get("token_env"), acfg.get("keychain_service"))
    if token:
        return token
    service = acfg.get("keychain_service") or "mcp-proxy-token"
    token = secrets.token_urlsafe(32)
    subprocess.run(
        ["security", "add-generic-password", "-U", "-s", service, "-a", "mcp-proxy", "-w", token],
        check=True,
        capture_output=True,
    )
    if keychain_secret(service) != token:
        raise RuntimeError("could not store proxy token in the keychain")
    log.warning(
        "generated a new bearer token and stored it in the keychain (service %r). "
        "Read it with: security find-generic-password -s %s -w",
        service,
        service,
    )
    return token
