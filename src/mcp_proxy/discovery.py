"""Find the MCP servers configured for Claude Code and Claude Desktop on this Mac."""

from __future__ import annotations

import glob
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

HOME = Path.home()
CLAUDE_DESKTOP_DIR = HOME / "Library" / "Application Support" / "Claude"

SOURCE_PATHS: dict[str, Path] = {
    "claude_code": HOME / ".claude.json",
    "claude_code_settings": HOME / ".claude" / "settings.json",
    "claude_desktop": CLAUDE_DESKTOP_DIR / "claude_desktop_config.json",
    "desktop_extensions": CLAUDE_DESKTOP_DIR / "Claude Extensions",
}

SELF_NAMES = {"mcp-proxy", "mcp_proxy"}


@dataclass
class ServerSpec:
    name: str
    transport: str = "stdio"  # stdio | http | sse
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    source: str = ""

    def describe(self) -> str:
        """Human summary that never includes env values or headers (they hold secrets)."""
        if self.transport == "stdio":
            target = " ".join([self.command or "?", *self.args])
        else:
            target = self.url or "?"
        return f"{self.name} [{self.transport}] {target} (from {self.source})"


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "server"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("could not read %s: %s", path, exc)
        return {}


def spec_from_entry(name: str, entry: dict[str, Any], source: str) -> ServerSpec | None:
    """Turn one `mcpServers` entry (Claude Code / Desktop format) into a ServerSpec."""
    if not isinstance(entry, dict) or entry.get("disabled"):
        return None
    kind = (entry.get("type") or entry.get("transport") or "").lower()
    if entry.get("url"):
        transport = "sse" if kind == "sse" else "http"
        return ServerSpec(
            name=name,
            transport=transport,
            url=entry["url"],
            headers={str(k): str(v) for k, v in (entry.get("headers") or {}).items()},
            source=source,
        )
    if not entry.get("command"):
        log.warning("skipping %s from %s: no command or url", name, source)
        return None
    return ServerSpec(
        name=name,
        transport="stdio",
        command=str(entry["command"]),
        args=[str(a) for a in entry.get("args") or []],
        env={str(k): str(v) for k, v in (entry.get("env") or {}).items()},
        cwd=entry.get("cwd"),
        source=source,
    )


def from_mcp_servers_file(path: Path, source: str) -> list[ServerSpec]:
    data = _read_json(path)
    specs = []
    for name, entry in (data.get("mcpServers") or {}).items():
        spec = spec_from_entry(name, entry, source)
        if spec:
            specs.append(spec)
    return specs


_PLACEHOLDER = re.compile(r"\$\{([^}]+)\}")


def _substitute(value: str, dirname: str, user_config: dict[str, Any]) -> str:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key == "__dirname":
            return dirname
        if key == "HOME":
            return str(HOME)
        if key.startswith("user_config."):
            v = user_config.get(key.split(".", 1)[1])
            return "" if v is None else str(v)
        return match.group(0)

    return _PLACEHOLDER.sub(repl, value)


def from_desktop_extensions(ext_dir: Path, settings_dir: Path | None = None) -> list[ServerSpec]:
    """Claude Desktop extensions (.dxt / .mcpb): one folder with manifest.json per extension."""
    settings_dir = settings_dir or ext_dir.parent / "Claude Extensions Settings"
    specs = []
    if not ext_dir.is_dir():
        return specs
    for manifest_path in sorted(ext_dir.glob("*/manifest.json")):
        ext_id = manifest_path.parent.name
        settings = _read_json(settings_dir / f"{ext_id}.json")
        if settings and settings.get("isEnabled") is False:
            log.info("skipping disabled extension %s", ext_id)
            continue
        manifest = _read_json(manifest_path)
        mcp_config = (manifest.get("server") or {}).get("mcp_config") or {}
        if not mcp_config.get("command"):
            continue
        dirname = str(manifest_path.parent)
        user_config = dict(settings.get("userConfig") or {})
        for key, spec in (manifest.get("user_config") or {}).items():
            if key not in user_config and isinstance(spec, dict) and "default" in spec:
                user_config[key] = spec["default"]
        sub = lambda s: _substitute(str(s), dirname, user_config)  # noqa: E731
        name = slugify(manifest.get("name") or ext_id)
        specs.append(
            ServerSpec(
                name=name,
                transport="stdio",
                command=sub(mcp_config["command"]),
                args=[sub(a) for a in mcp_config.get("args") or []],
                env={k: sub(v) for k, v in (mcp_config.get("env") or {}).items()},
                cwd=dirname,
                source=f"desktop_extension:{ext_id}",
            )
        )
    return specs


def discover(cfg: dict[str, Any], paths: dict[str, Path] | None = None) -> list[ServerSpec]:
    """All servers, first source wins on a name clash: extra_servers, then `sources` in order."""
    dcfg = cfg.get("discovery", {})
    paths = {**SOURCE_PATHS, **(paths or {})}
    exclude = set(dcfg.get("exclude") or []) | SELF_NAMES
    found: dict[str, ServerSpec] = {}

    def add(specs: list[ServerSpec]) -> None:
        for spec in specs:
            if spec.name in exclude:
                continue
            if spec.name in found:
                log.debug("%s from %s shadowed by %s", spec.name, spec.source, found[spec.name].source)
                continue
            found[spec.name] = spec

    add([s for n, e in (dcfg.get("extra_servers") or {}).items() if (s := spec_from_entry(n, e, "config"))])
    for source in dcfg.get("sources") or []:
        path = paths.get(source)
        if path is None:
            log.warning("unknown discovery source %s", source)
        elif source == "desktop_extensions":
            add(from_desktop_extensions(path))
        else:
            add(from_mcp_servers_file(path, source))
    return list(found.values())


def augmented_path(extra: list[str] | None = None) -> str:
    """PATH that finds npx/uvx/node even under launchd, whose PATH is minimal."""
    parts: list[str] = [os.path.expanduser(p) for p in extra or []]
    parts += [str(HOME / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", str(HOME / ".bun" / "bin")]
    nvm = sorted(glob.glob(str(HOME / ".nvm" / "versions" / "node" / "*" / "bin")), reverse=True)
    parts += nvm[:1]
    parts += (os.environ.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin").split(":")
    seen: list[str] = []
    for p in parts:
        if p and p not in seen:
            seen.append(p)
    return ":".join(seen)
