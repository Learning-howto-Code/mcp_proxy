"""Which backend may see a server, and which tools the worker may call."""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any, Literal

Privacy = Literal["private", "public"]


def _match(name: str, patterns: list[str]) -> bool:
    lowered = name.lower()
    return any(fnmatchcase(lowered, p.lower()) for p in patterns or [])


class Policy:
    def __init__(self, cfg: dict[str, Any]):
        routing = cfg.get("routing", {})
        self.private = list(routing.get("private") or [])
        self.public = list(routing.get("public") or [])
        default = routing.get("default", "private")
        self.default: Privacy = "public" if default == "public" else "private"
        tools = cfg.get("tools", {})
        self.deny = list(tools.get("deny") or [])
        self.allow = list(tools.get("allow") or [])

    def privacy(self, server: str) -> Privacy:
        # Private wins if a server matches both lists.
        if _match(server, self.private):
            return "private"
        if _match(server, self.public):
            return "public"
        return self.default

    def tool_allowed(self, server: str, tool: str) -> bool:
        qualified = f"{server}__{tool}"
        if _match(qualified, self.allow):
            return True
        return not _match(qualified, self.deny)
