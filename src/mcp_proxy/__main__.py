"""CLI: `python -m mcp_proxy serve|list|ask|token`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .config import load_config
from .discovery import discover


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,  # stdout belongs to the MCP stdio transport
    )
    for noisy in ("httpx", "httpcore", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def _list(cfg: dict) -> None:
    from .policy import Policy
    from .upstream import UpstreamPool

    policy = Policy(cfg)
    specs = discover(cfg)
    async with UpstreamPool(specs, connect_timeout=float(cfg["worker"]["connect_timeout"])) as pool:
        for spec in specs:
            up = pool.upstreams[spec.name]
            allowed = sum(policy.tool_allowed(spec.name, t.name) for t in up.tools)
            print(f"{spec.name:<22} {up.status:<6} {policy.privacy(spec.name):<8} "
                  f"tools {allowed}/{len(up.tools)} enabled   <- {spec.source}")
            if up.error:
                print(f"    error: {up.error}")


async def _ask(cfg: dict, request: str, server: str | None) -> None:
    from .server import Proxy

    proxy = Proxy(cfg)
    async with proxy.pool:
        print(await proxy.forward(request, server))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mcp-proxy")
    parser.add_argument("--config", type=Path, help="config file (default ~/.config/mcp-proxy/config.yaml)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="run the proxy MCP server")
    mode = serve.add_mutually_exclusive_group()
    mode.add_argument("--http", action="store_true", help="streamable HTTP (default)")
    mode.add_argument("--stdio", action="store_true", help="stdio, for local MCP clients")
    serve.add_argument("--no-auth", action="store_true", help="HTTP without bearer token (localhost only)")

    sub.add_parser("relay", help="run the always-on relay in front of the Mac proxy (e.g. on a Raspberry Pi)")
    sub.add_parser("list", help="show discovered servers, status and routing")
    sub.add_parser("token", help="print the HTTP bearer token (creates one if missing)")

    ask = sub.add_parser("ask", help="run one request through the worker and print the result")
    ask.add_argument("request")
    ask.add_argument("--server", help="skip routing; comma-separated server names")

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    cfg = load_config(args.config)

    if args.cmd == "relay":
        from .config import resolve_secret
        from .relay import Relay

        token = resolve_secret(cfg["auth"].get("token_env"), cfg["auth"].get("keychain_service"))
        if not token:
            parser.error(f"set {cfg['auth'].get('token_env')} (the Mac proxy's bearer token) first")
        if not cfg["relay"].get("upstream_url"):
            parser.error("set relay.upstream_url (the Mac proxy's tailnet URL) in the config file first")
        asyncio.run(Relay(cfg).serve_http(token))
    elif args.cmd == "list":
        asyncio.run(_list(cfg))
    elif args.cmd == "ask":
        asyncio.run(_ask(cfg, args.request, args.server))
    elif args.cmd == "token":
        from .server import ensure_token

        print(ensure_token(cfg))
    elif args.cmd == "serve":
        from .server import Proxy, ensure_token

        proxy = Proxy(cfg)
        if args.stdio:
            asyncio.run(proxy.serve_stdio())
        else:
            if args.no_auth and cfg["server"]["host"] not in ("127.0.0.1", "localhost", "::1"):
                parser.error("--no-auth is only allowed when binding to localhost")
            token = None if args.no_auth else ensure_token(cfg)
            asyncio.run(proxy.serve_http(token))


if __name__ == "__main__":
    main()
