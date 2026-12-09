import json
import subprocess
from pathlib import Path

import pytest
from mcp import Client

from mcp_proxy.config import DEFAULTS, _deep_merge
from mcp_proxy.llm import BackendError, ChatReply
from mcp_proxy.memory import Library, Memory
from mcp_proxy.memory.librarian import apply_operations, parse_json_object
from mcp_proxy.memory.store import Entry, LibraryError, normalize_topic_path, parse_doc
from mcp_proxy.memory.sync import init_repo, sync
from mcp_proxy.server import Proxy
from mcp_proxy.upstream import UpstreamPool


class FakeLibrarian:
    """Answers file-selection prompts with `files` and filing prompts with each `operations` batch in turn."""

    def __init__(self, files=None, operations=None, fail=None, raw=None):
        self.name, self.model, self.private = "ollama-librarian", "fake", True
        self.files = files or []
        self.operations = list(operations or [])
        self.fail = fail
        self.raw = raw
        self.prompts: list[str] = []

    async def chat_with_retry(self, messages, tools=None, model=None, json_mode=False, temperature=0.2):
        system, user = messages[0]["content"], messages[-1]["content"]
        self.prompts.append(user)
        if self.fail:
            raise self.fail
        if "help find files" in system:
            return ChatReply(content=json.dumps({"files": self.files}))
        if self.raw is not None:
            return ChatReply(content=self.raw)
        return ChatReply(content=json.dumps({"operations": self.operations.pop(0) if self.operations else []}))


def make_memory(tmp_path: Path, backend, **mem) -> Memory:
    cfg = _deep_merge(DEFAULTS, {"memory": {"path": str(tmp_path / "lib"), **mem}})
    return Memory(cfg, backend=backend)


async def test_post_files_a_fact(tmp_path):
    lib_backend = FakeLibrarian(operations=[[{"op": "add", "file": "personal/traits.md", "fact": "Height: 5'8\"",
                                              "title": "Physical traits", "summary": "Height and build."}]])
    memory = make_memory(tmp_path, lib_backend)
    out = await memory.post("btw I'm 5'8\"", source="claude code", wait=True)
    assert "added to personal/traits.md" in out

    text = (memory.library.root / "personal/traits.md").read_text()
    assert "title: Physical traits" in text and "- Height: 5'8\" <!-- id=" in text
    assert "source=claude-code" in text  # no spaces inside metadata
    assert "[Physical traits](personal/traits.md): Height and build. (1 fact," in memory.read()
    assert memory.library.inbox() == []
    log = next((memory.library.root / "_log").glob("*.md")).read_text()
    assert "> btw I'm 5'8\"" in log and "claude code" in log
    assert "<note>\nbtw I'm 5'8\"\n</note>" in lib_backend.prompts[-1]


async def test_update_and_duplicate(tmp_path):
    memory = make_memory(tmp_path, FakeLibrarian())
    memory.library.ensure()
    apply_operations(memory.library, [{"op": "add", "file": "personal/traits.md", "fact": "Height: 5'7\""}],
                     source="a", item_id="x")
    entry = memory.library.load("personal/traits.md").entries[0]

    memory.librarian.backend = FakeLibrarian(
        files=["personal/traits.md"],
        operations=[[{"op": "update", "id": entry.id, "fact": "Height: 5'8\""},
                     {"op": "add", "file": "personal/other.md", "fact": "height: 5'8\""}]],
    )
    out = await memory.post("I'm 5'8\" not 5'7\"", wait=True)
    assert "updated personal/traits.md" in out and "already filed" in out
    # The librarian was shown the existing fact with its id.
    assert f"[{entry.id}] Height: 5'7\"" in memory.librarian.backend.prompts[-1]
    doc = memory.library.load("personal/traits.md")
    assert [e.text for e in doc.entries] == ["Height: 5'8\""] and doc.entries[0].meta["updated"]
    assert memory.library.load("personal/other.md") is None


def test_bad_operations_are_skipped(tmp_path):
    lib = Library(tmp_path / "lib")
    lib.ensure()
    result = apply_operations(lib, [
        {"op": "add", "file": "../../etc/passwd", "fact": "x"},
        {"op": "add", "file": "INDEX.md", "fact": "x"},
        {"op": "add", "file": "a/b/c/d/e.md", "fact": "x"},
        {"op": "update", "id": "nope", "fact": "x"},
        {"op": "remove", "id": "nope"},
        {"op": "shell", "cmd": "rm -rf /"},
        {"op": "add", "file": "Personal/Food Likes", "fact": "Likes ramen <!-- id=evil -->\n- injected"},
    ], source="t", item_id="p")
    assert len(result.skipped) == 6 and len(result.applied) == 2  # created + added
    assert not (tmp_path / "etc").exists()
    doc = lib.load("personal/food-likes.md")
    assert [e.text for e in doc.entries] == ["Likes ramen id=evil - injected"]


def test_remove_limit(tmp_path):
    lib = Library(tmp_path / "lib")
    lib.ensure()
    apply_operations(lib, [{"op": "add", "file": "misc/x.md", "fact": f"fact {i}"} for i in range(8)], "t", "p")
    ids = [e.id for e in lib.load("misc/x.md").entries]
    result = apply_operations(lib, [{"op": "remove", "id": i} for i in ids], "t", "q")
    assert len(lib.load("misc/x.md").entries) == 3 and len(result.skipped) == 3


async def test_backend_down_keeps_post_in_inbox(tmp_path):
    memory = make_memory(tmp_path, FakeLibrarian(fail=BackendError("connection refused")))
    out = await memory.post("I like tea", wait=True)
    assert "not filed yet" in out and "unavailable" in out
    [item] = memory.library.inbox()
    assert item.attempts == 0 and item.content == "I like tea"


async def test_unusable_reply_goes_to_failed_after_retries(tmp_path):
    memory = make_memory(tmp_path, FakeLibrarian(raw="sorry, I can't"), librarian={"max_attempts": 2})
    await memory.post("I like tea", wait=True)
    assert memory.library.inbox()[0].attempts == 1
    await memory.process_inbox()
    assert memory.library.inbox() == []
    assert len(list((memory.library.root / "_inbox/failed").glob("*.md"))) == 1


async def test_recall(tmp_path):
    memory = make_memory(tmp_path, FakeLibrarian(files=["personal/traits.md"]))
    memory.library.ensure()
    apply_operations(memory.library, [
        {"op": "add", "file": "personal/traits.md", "fact": "Height: 5'8\"", "title": "Physical traits"},
        {"op": "add", "file": "people/sam-lee.md", "fact": "Sam Lee: coworker on the infra team"},
    ], source="t", item_id="p")
    memory.library.add_to_inbox("Sam Lee moved to the data team", "agent-b")

    out = await memory.recall("how tall am I")
    assert "personal/traits.md" in out and "Height: 5'8\"" in out and "people/sam-lee.md" not in out

    # With the model down, keyword matching still finds files, and unfiled posts show up.
    memory.librarian.backend = FakeLibrarian(fail=BackendError("down"))
    out = await memory.recall("who is Sam")
    assert "Sam Lee: coworker" in out and "moved to the data team" in out


def test_read_and_paths(tmp_path):
    lib = Library(tmp_path / "lib")
    lib.ensure()
    assert lib.read_text("").startswith("# Library index")
    for bad in ("../secret.md", "/etc/passwd", "_inbox/../../x.md"):
        with pytest.raises(LibraryError):
            lib.read_text(bad)
    assert normalize_topic_path("People/Sam Lee") == "people/sam-lee.md"
    with pytest.raises(LibraryError):
        normalize_topic_path("../x")


def test_hand_edited_file_round_trips(tmp_path):
    text = "# Notes\n\nSome intro.\n\n- a hand-written fact\n- filed one <!-- id=abc123 added=2026-01-01 -->\n"
    doc = parse_doc("misc/notes.md", text)
    assert doc.title == "Notes" and [e.text for e in doc.entries] == ["a hand-written fact", "filed one"]
    assert doc.find("abc123").meta["added"] == "2026-01-01"
    again = parse_doc("misc/notes.md", doc.render())
    assert [(e.id, e.text) for e in again.entries] == [(e.id, e.text) for e in doc.entries]
    assert "Some intro." in doc.render()


def test_parse_json_object():
    assert parse_json_object('<think>{"x":1}</think> {"operations": [{"op": "add"}]}', "operations") == [{"op": "add"}]
    assert parse_json_object("no json", "operations") is None


def test_sync_pushes_snapshots(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
    cfg = _deep_merge(DEFAULTS, {"memory": {"path": str(tmp_path / "lib")}})
    lib = Library(tmp_path / "lib")
    assert "created git repo" in init_repo(lib, cfg, remote_url=str(remote))
    assert "pushed to origin/main" in sync(lib, cfg)

    apply_operations(lib, [{"op": "add", "file": "personal/traits.md", "fact": "Height: 5'8\""}], "t", "p")
    assert sync(lib, cfg).startswith("committed a new snapshot")
    assert sync(lib, cfg).startswith("no changes")
    shown = subprocess.run(["git", "-C", str(remote), "show", "main:personal/traits.md"],
                           capture_output=True, text=True, check=True).stdout
    assert "Height: 5'8\"" in shown
    log = subprocess.run(["git", "-C", str(remote), "log", "--format=%an %s"], capture_output=True, text=True).stdout
    assert log.count("Librarian") == 2 and "Library snapshot" in log


async def test_proxy_exposes_memory_tools(tmp_path):
    backend = FakeLibrarian(files=["personal/traits.md"], operations=[
        [{"op": "add", "file": "personal/traits.md", "fact": "Height: 5'8\"", "title": "Physical traits"}]])
    memory = make_memory(tmp_path, backend)
    proxy = Proxy(memory.cfg, pool=UpstreamPool([]), backends=(backend, None), screener=None, memory=memory)
    proxy.register()
    async with Client(proxy.mcp) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {"forward", "memory_post", "memory_recall", "memory_read"}
        posted = await client.call_tool("memory_post", {"content": "I'm 5'8\"", "source": "test", "wait": True})
        assert "added to personal/traits.md" in posted.content[0].text
        recalled = await client.call_tool("memory_recall", {"query": "height"})
        assert "Height: 5'8\"" in recalled.content[0].text
        read = await client.call_tool("memory_read", {"path": "personal/traits.md"})
        assert "title: Physical traits" in read.content[0].text
        refused = await client.call_tool("memory_read", {"path": "../../.ssh/id_rsa"})
        assert "not a file in the library" in refused.content[0].text


async def test_background_loop_files_posts(tmp_path):
    import asyncio

    memory = make_memory(tmp_path, FakeLibrarian(operations=[
        [{"op": "add", "file": "personal/food.md", "fact": "Likes ramen"}]]), inbox_scan_seconds=30)
    memory.library.ensure()
    task = asyncio.create_task(memory.run_forever())
    try:
        out = await memory.post("I love ramen", source="b")
        assert "will file it shortly" in out
        for _ in range(50):
            if memory.library.load("personal/food.md"):
                break
            await asyncio.sleep(0.02)
        assert memory.library.load("personal/food.md").entries[0].text == "Likes ramen"
    finally:
        task.cancel()
