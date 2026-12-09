"""The proxy's own MCP server: one `forward` tool, served over stdio or bearer-protected HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from .config import keychain_secret, resolve_secret
from .discovery import discover
from .llm import build_backends
from .policy import Policy
from .screen import build_screener
from .upstream import UpstreamPool
from .worker import ForwardResult, Worker

log = logging.getLogger(__name__)

_UNSET: Any = object()

REFRESH_SECONDS = 600
TICK_SECONDS = 15
WAKE_GAP_SECONDS = 30  # wall clock moved this much more than the monotonic clock: the Mac slept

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
        self, cfg: dict[str, Any], pool: UpstreamPool | None = None, backends: Any = None, screener: Any = _UNSET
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
        self.keep_awake = KeepAwake()
        self.mcp = MCPServer(
            cfg["server"].get("name", "mcp-proxy"),
            instructions="Use the `forward` tool to act on the user's Mac (music, messages, calendar, printer, ...).",
        )
        self._registered = False

    async def forward(self, request: str, server: str | None = None, read_only: bool = False) -> str:
        """Forward a natural-language task to the worker model on the Mac."""
        wcfg = self.cfg["worker"]
        limit = float(wcfg.get("request_timeout", 240))
        with self.keep_awake:
            try:
                result = await asyncio.wait_for(
                    self.worker.run(request, server_hint=server, read_only=read_only), timeout=limit
                )
            except asyncio.TimeoutError:
                log.warning("forward timed out after %.0fs", limit)
                result = ForwardResult(
                    answer=f"The request did not finish within {limit:.0f}s and was stopped. "
                    "Some tool calls may have run. Try a smaller request or pass `server`.",
                    backend="none", model="-", servers=[],
                )
        return result.render(per_call=wcfg["max_output_chars_per_call"], total=wcfg["max_output_chars_total"])

    def register(self) -> None:
        if self._registered:
            with contextlib.suppress(Exception):
                self.mcp.remove_tool("forward")
        self.mcp.add_tool(self.forward, name="forward", description=build_description(self.pool, self.policy))
        self._registered = True

    async def reconnect_down(self, force: bool = False) -> None:
        await asyncio.gather(
            *(up.connect(force=force) for up in self.pool.upstreams.values() if up.status != "up"),
            return_exceptions=True,
        )
        self.register()

    async def refresh_forever(self) -> None:
        """Retry down servers every REFRESH_SECONDS, and right away after the Mac wakes from sleep."""
        last_wall, last_mono, last_refresh = time.time(), time.monotonic(), time.monotonic()
        while True:
            await asyncio.sleep(TICK_SECONDS)
            wall, mono = time.time(), time.monotonic()
            slept = (wall - last_wall) - (mono - last_mono)
            last_wall, last_mono = wall, mono
            if slept > WAKE_GAP_SECONDS:
                log.info("woke after ~%.0fs asleep; checking servers", slept)
                await asyncio.gather(*(up.ping() for up in self.pool.upstreams.values()), return_exceptions=True)
                await self.reconnect_down(force=True)
                last_refresh = mono
            elif mono - last_refresh >= REFRESH_SECONDS:
                await self.reconnect_down()
                last_refresh = mono

    async def serve_stdio(self) -> None:
        async with self.pool:
            self.register()
            refresher = asyncio.create_task(self.refresh_forever())
            try:
                await self.mcp.run_stdio_async()
            finally:
                refresher.cancel()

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
            refresher = asyncio.create_task(self.refresh_forever())
            try:
                await uvicorn.Server(config).serve()
            finally:
                refresher.cancel()


class KeepAwake:
    """Hold a `caffeinate -i` assertion while any request runs, so idle sleep can't cut one off."""

    def __init__(self) -> None:
        self.active = 0
        self.proc: subprocess.Popen[bytes] | None = None
        self.enabled = sys.platform == "darwin" and shutil.which("caffeinate") is not None

    def __enter__(self) -> "KeepAwake":
        self.active += 1
        if self.enabled and self.proc is None:
            try:
                self.proc = subprocess.Popen(["caffeinate", "-i"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as exc:
                log.warning("caffeinate failed: %s", exc)
                self.enabled = False
        return self

    def __exit__(self, *exc: Any) -> None:
        self.active -= 1
        if self.active == 0 and self.proc is not None:
            self.proc.terminate()
            with contextlib.suppress(Exception):
                self.proc.wait(timeout=2)
            self.proc = None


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
