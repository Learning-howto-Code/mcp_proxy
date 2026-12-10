"""Shared memory library: agents post facts, a librarian model files them into Markdown, git keeps every version."""

from .service import Memory
from .store import Library

__all__ = ["Library", "Memory"]
