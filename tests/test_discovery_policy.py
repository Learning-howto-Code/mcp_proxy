import json
from pathlib import Path

import pytest

from mcp_proxy.config import DEFAULTS, _deep_merge
from mcp_proxy.discovery import discover, from_desktop_extensions
from mcp_proxy.llm import UnsafeBackendError, assert_local
from mcp_proxy.policy import Policy


def write(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


@pytest.fixture
def sources(tmp_path: Path) -> dict[str, Path]:
    code = write(tmp_path / "claude.json", {
        "mcpServers": {
            "mac-messages": {"type": "stdio", "command": "/bin/mac-messages-mcp", "args": []},
            "remote": {"type": "http", "url": "https://example.test/mcp", "headers": {"X": "1"}},
            "mcp-proxy": {"command": "python", "args": ["-m", "mcp_proxy"]},
        }
    })
    settings = write(tmp_path / "settings.json", {"model": "x"})
    desktop = write(tmp_path / "desktop.json", {
        "mcpServers": {
            "mac-messages": {"command": "uvx", "args": ["mac-messages-mcp"]},
            "apple-calendar": {"command": "python", "args": ["cal.py"], "env": {"SECRET": "s"}},
        }
    })
    ext_root = tmp_path / "Claude Extensions"
    write(ext_root / "ant.spotify" / "manifest.json", {
        "name": "Spotify (AppleScript)",
        "server": {"mcp_config": {"command": "node", "args": ["${__dirname}/server/index.js", "${user_config.k}"]}},
        "user_config": {"k": {"default": "dflt"}},
    })
    write(ext_root / "ant.off" / "manifest.json", {"name": "Off", "server": {"mcp_config": {"command": "node"}}})
    write(tmp_path / "Claude Extensions Settings" / "ant.off.json", {"isEnabled": False})
    return {"claude_code": code, "claude_code_settings": settings, "claude_desktop": desktop,
            "desktop_extensions": ext_root}


def test_discover_merges_sources_with_precedence(sources):
    cfg = _deep_merge(DEFAULTS, {})
    specs = {s.name: s for s in discover(cfg, paths=sources)}
    assert set(specs) == {"mac-messages", "remote", "apple-calendar", "spotify-applescript"}
    assert specs["mac-messages"].command == "/bin/mac-messages-mcp"  # ~/.claude.json wins
    assert specs["remote"].transport == "http" and specs["remote"].headers == {"X": "1"}
    assert specs["apple-calendar"].env == {"SECRET": "s"}
    spotify = specs["spotify-applescript"]
    ext_dir = str(sources["desktop_extensions"] / "ant.spotify")
    assert spotify.args == [f"{ext_dir}/server/index.js", "dflt"]
    assert "SECRET" not in specs["apple-calendar"].describe() and "s" not in specs["apple-calendar"].describe().split()


def test_discover_exclude_and_extra(sources):
    cfg = _deep_merge(DEFAULTS, {"discovery": {
        "exclude": ["apple-calendar"],
        "extra_servers": {"mac-messages": {"command": "custom"}},
    }})
    specs = {s.name: s for s in discover(cfg, paths=sources)}
    assert "apple-calendar" not in specs
    assert specs["mac-messages"].command == "custom"


def test_disabled_extension_skipped(sources):
    names = [s.name for s in from_desktop_extensions(sources["desktop_extensions"])]
    assert names == ["spotify-applescript"]


def test_routing_and_tool_policy():
    p = Policy(_deep_merge(DEFAULTS, {}))
    assert p.privacy("mac-messages") == "private"
    assert p.privacy("spotify-applescript") == "public"
    assert p.privacy("bambu-printer") == "public"
    assert p.privacy("some-new-server") == "private"  # unknown defaults private
    assert not p.tool_allowed("mac-messages", "tool_send_message")
    assert p.tool_allowed("mac-messages", "tool_get_recent_messages")
    assert not p.tool_allowed("bambu-printer", "start_print_job")
    assert not p.tool_allowed("bambu-printer", "set_temperature")
    assert p.tool_allowed("bambu-printer", "get_printer_status")
    assert not p.tool_allowed("apple-calendar", "delete_event")
    assert p.tool_allowed("spotify-applescript", "spotify_play")

    p2 = Policy(_deep_merge(DEFAULTS, {"tools": {"allow": ["mac-messages__tool_send_message"]}}))
    assert p2.tool_allowed("mac-messages", "tool_send_message")


def test_private_backend_must_be_local():
    assert_local("http://localhost:11434/v1", "qwen3:4b")
    with pytest.raises(UnsafeBackendError):
        assert_local("http://localhost:11434/v1", "gpt-oss:120b-cloud")
    with pytest.raises(UnsafeBackendError):
        assert_local("https://ai.hackclub.com/proxy/v1", "qwen3:4b")


def test_load_env_files_does_not_override(tmp_path, monkeypatch):
    from mcp_proxy.config import load_env_files

    env = tmp_path / ".env"
    env.write_text('# comment\nexport A_KEY="quoted"\nB_KEY=plain # trailing\nC_KEY=keep\n')
    monkeypatch.delenv("A_KEY", raising=False)
    monkeypatch.delenv("B_KEY", raising=False)
    monkeypatch.setenv("C_KEY", "already")
    loaded = load_env_files([env, tmp_path / "missing.env"])
    import os

    assert sorted(loaded) == ["A_KEY", "B_KEY"]
    assert os.environ["A_KEY"] == "quoted" and os.environ["B_KEY"] == "plain"
    assert os.environ["C_KEY"] == "already"
