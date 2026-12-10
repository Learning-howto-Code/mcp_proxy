"""Snapshot the library into git and push it to a private remote (run nightly by launchd)."""

from __future__ import annotations

import logging
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .sensitive import scrub
from .store import Library

log = logging.getLogger(__name__)


class SyncError(RuntimeError):
    pass


def git(root: Path, *args: str, check: bool = True, author: tuple[str, str] | None = None) -> subprocess.CompletedProcess:
    cmd = ["git"]
    if author:
        cmd += ["-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}"]
    cmd += ["-C", str(root), *args]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if check and out.returncode != 0:
        raise SyncError(f"git {' '.join(args)} failed: {(out.stderr or out.stdout).strip()}")
    return out


def _git_settings(cfg: dict[str, Any]) -> dict[str, str]:
    g = (cfg.get("memory") or {}).get("git") or {}
    return {
        "remote": g.get("remote") or "origin",
        "branch": g.get("branch") or "main",
        "author_name": g.get("author_name") or "Librarian",
        "author_email": g.get("author_email") or "librarian@mcp-proxy.local",
    }


def _commit_all(library: Library, s: dict[str, str], message: str) -> tuple[bool, dict[str, str]]:
    """Scrub, stage and commit everything. Every commit goes through here, so nothing sensitive enters history.

    Caller holds the library lock. Returns (committed, {path: what was removed}).
    """
    root = library.root
    # Last line of defence before anything leaves the Mac: strip sensitive data from every file, including ones
    # edited by hand since the last snapshot.
    scrubbed = library.scrub_files(scrub)
    for path, what in scrubbed.items():
        log.warning("removed sensitive data from %s before commit: %s", path, what)
    git(root, "add", "-A")
    if git(root, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False, scrubbed
    stat = git(root, "diff", "--cached", "--shortstat").stdout.strip()
    git(root, "commit", "-m", f"{message}\n\n{stat}", author=(s["author_name"], s["author_email"]))
    return True, scrubbed


def init_repo(library: Library, cfg: dict[str, Any], remote_url: str | None = None) -> str:
    """Create the library folder and its git repo, and point the remote at `remote_url` if given."""
    s = _git_settings(cfg)
    library.ensure()
    root = library.root
    notes = []
    if not (root / ".git").exists():
        git(root, "init", "-b", s["branch"])
        notes.append(f"created git repo in {root}")
    if remote_url:
        remotes = git(root, "remote").stdout.split()
        if s["remote"] in remotes:
            git(root, "remote", "set-url", s["remote"], remote_url)
        else:
            git(root, "remote", "add", s["remote"], remote_url)
        notes.append(f"remote {s['remote']} -> {remote_url}")
    with library.lock():
        committed, scrubbed = _commit_all(library, s, "Set up memory library")
        if committed:
            notes.append("made the first commit")
        if scrubbed:
            notes.append(f"removed sensitive data from {', '.join(sorted(scrubbed))}")
    return "; ".join(notes) or f"{root} is already set up"


def sync(library: Library, cfg: dict[str, Any], push: bool = True, attempts: int = 4) -> str:
    """Commit any changes as a dated snapshot, then push. Pushes even with nothing new, to retry a failed push."""
    s = _git_settings(cfg)
    root = library.root
    if not (root / ".git").exists():
        raise SyncError(f"{root} is not a git repo yet; run: mcp-proxy memory init --remote <url>")
    with library.lock():
        changed, scrubbed = _commit_all(library, s, f"Library snapshot {datetime.now():%Y-%m-%d %H:%M}")
    result = "committed a new snapshot" if changed else "no changes since the last snapshot"
    if scrubbed:
        result += f" (removed sensitive data from {', '.join(sorted(scrubbed))})"
    if not push:
        return result
    if s["remote"] not in git(root, "remote").stdout.split():
        return result + f"; not pushed (no remote {s['remote']!r}; set one with memory init --remote <url>)"
    for attempt in range(attempts):
        out = git(root, "push", "-u", s["remote"], f"HEAD:{s['branch']}", check=False)
        if out.returncode == 0:
            return result + f"; pushed to {s['remote']}/{s['branch']}"
        err = (out.stderr or out.stdout).strip()
        log.warning("push failed (attempt %d/%d): %s", attempt + 1, attempts, err)
        if attempt + 1 < attempts:
            time.sleep(2 ** (attempt + 1))
    raise SyncError(f"{result}, but the push failed: {err}")
