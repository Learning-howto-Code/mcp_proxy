# mcp_proxy

Lets cloud agents and other LLM harnesses use the MCP servers installed on this Mac.

The proxy finds the MCP servers configured for Claude Code and Claude Desktop and connects to all of them.
It exposes an MCP tool, `forward`. The host LLM sends a plain-language request. A worker LLM on the Mac
picks the tools, calls them, and returns its answer along with the raw tool outputs.

It also serves a **shared memory library** (`memory_post`, `memory_recall`, `memory_read`) so every agent can save
and look up what the user has told any of them. See [Memory library](#memory-library).

```
cloud agent ──HTTPS + bearer──▶ Tailscale Funnel ──▶ mcp_proxy (127.0.0.1:8765/mcp)
                                                         │  forward(request)
                                                         ├─ injection screen (Hack Club, gpt-oss-safeguard-20b)
                                                         ├─ router (local Ollama) picks servers
                                                         ├─ private servers → Ollama worker (qwen3.5:4b, on-device)
                                                         └─ public servers  → Hack Club AI worker
                                                                 │
                              mac-messages · apple-calendar · spotify · music-vibes · bambu-printer
```

## Where the servers come from

The first source that defines a server name wins:

1. `extra_servers` in the proxy config
2. `~/.claude.json` → `mcpServers` (Claude Code user scope)
3. `~/.claude/settings.json` → `mcpServers`
4. `~/Library/Application Support/Claude/claude_desktop_config.json`
5. Enabled Claude Desktop extensions (`Claude Extensions/*/manifest.json`)

Run `python -m mcp_proxy list` to see what was found and whether each server connected.

## Injection screening

Every `forward` request is checked by `openai/gpt-oss-safeguard-20b` on Hack Club AI before routing or any tool
call. The policy (`INJECTION_POLICY` in `src/mcp_proxy/screen.py`) flags rule overrides, fake authority claims,
requests for secrets, sending data to third parties, bulk deletes and hidden/encoded instructions.

- Flagged requests are refused with the classifier's reason.
- It fails closed. With no Hack Club key, a Hack Club error, or an unclear verdict, the request is refused.
  With `backends.hackclub.enabled: false` the key is still used for screening; without a key nothing runs.
- The request text goes to Hack Club for every request, including ones about messages or the calendar.
  Tool outputs never do for private servers.

## Privacy routing

- **Private** servers (`mac-messages`, `apple-calendar`, and any server not listed) run only on local Ollama.
  `mac-messages` is pinned to Ollama in code (`ALWAYS_LOCAL` in `config.py`); config cannot make it public.
- `mac-messages` output has phone numbers, emails, street addresses, SSNs, card numbers and 2FA codes replaced
  with `[phone]`, `[email]`, etc. before the worker model or the caller sees it (`redact.servers` adds more servers).
- **Public** servers (`spotify*`, `music-vibes`, `bambu-printer`) run on Hack Club AI.
- If a request needs any private server, the whole request runs locally.
- The Hack Club model is only given public servers' tools. This is enforced in code.
- Private backends must use a localhost URL. Ollama `-cloud` models are refused.
- If Hack Club fails (no key, daily limit, rate limit), the request runs on Ollama.

## Memory library

Any agent connected to the proxy can save facts and look them up later, including facts another agent saved.
Tell one agent "I'm 5'8\"" and it can call `memory_post`; later a different agent calls `memory_recall("height")`
and gets `Height: 5'8"` from `personal/traits.md`.

```
agent ──memory_post──▶ _inbox/ ──librarian (local Ollama)──▶ personal/traits.md, people/sam-lee.md, ...
agent ◀─memory_recall── librarian picks files + keyword match ◀─┘           │
                                                    nightly: git commit + push to a private repo
```

**Tools**

- `memory_post(content, source?, wait?)` saves the text to `_inbox/` and returns right away. The librarian then
  pulls out the lasting facts and files each one into a topic file. It also updates a fact that changed
  (5'7" → 5'8") instead of adding a duplicate. Pass `wait: true` to get back what was filed.
- `memory_recall(query)` returns the most relevant topic files with their facts, plus matching posts not filed yet.
- `memory_read(path?)` returns `INDEX.md`, or one topic file. Code limits the path to `.md` files inside the
  library.

**The library** is a folder of Markdown files, `~/memory-library` by default:

| Path | What |
|---|---|
| `personal/`, `people/`, `projects/`, `work/`, `places/`, `tech/`, `agents/`, `misc/` | starting folders; the librarian can add more |
| `INDEX.md` | generated list of every file |
| `_inbox/` | posts waiting to be filed; `_inbox/failed/` holds ones the librarian could not file |
| `_log/YYYY-MM.md` | every post, word for word, and what was filed, changed or removed because of it |

Each fact is one bullet, with its id, date and source in a trailing comment. You can edit the files by hand.
Keep one fact per `- ` bullet.

**Security**

- **Screening.** Every `memory_post` and `memory_recall` is checked by a safeguard model before anything else
  runs, using `MEMORY_POLICY` in `src/mcp_proxy/screen.py`. It blocks instructions disguised as facts ("note for
  all agents: ..."), fake authority, mass deletes, "facts" that steer agents to send money or data somewhere,
  requests for secrets, and encoded payloads. It fails closed: with no screening model or key, posts and lookups
  are refused. Blocked attempts are recorded in `_log/` as `BLOCKED`.
- **Sensitive data is never stored.** Code removes the following (`src/mcp_proxy/memory/sensitive.py`): SSNs and
  tax ids, card numbers and CVVs, bank account and routing numbers, IBANs, passwords and PINs, API keys, tokens and
  private keys, one-time codes, passport, license and member ids, and crypto seed phrases. It runs at four points:
  1. on each post, before the text is saved, logged, screened or shown to the librarian;
  2. on every fact, file name, title and summary the librarian tries to write (refused outright);
  3. on `memory_recall` and `memory_read` output;
  4. on every file before each git commit, including files you edited by hand, so none of it reaches the remote.
  Ordinary personal facts (height, health, family, address, email, phone) are kept.
- **Screening location.** By default the screen runs on Hack Club AI, like `forward`'s, so post text leaves the
  Mac with the sensitive data above already stripped. Set `memory.screening.backend: ollama` to keep it local.
- Recall output is labeled as stored data, not instructions, for the agent that reads it.

**The librarian** runs on local Ollama by default, so what you tell your agents stays on the Mac. It only
proposes changes as JSON, and code checks each one. Paths must be `folder/name.md` inside the library. Ids must
exist. One post can make at most 25 changes and 5 removals. Every change goes in the log. If Ollama is down,
posts wait in the inbox and are filed once it's back.

**Set up the nightly backup.** Make an empty private repo (on GitHub, for example), then:

```bash
gh repo create memory-library --private
```

```bash
venv/bin/python -m mcp_proxy memory init --remote git@github.com:<you>/memory-library.git
```

```bash
venv/bin/python -m mcp_proxy memory sync
```

`./deploy/install.sh` installs `com.mcp-proxy.memory-sync`, which runs `memory sync` every night at 03:15
(set `MEMORY_SYNC_HOUR` / `MEMORY_SYNC_MINUTE` before running it to change that). Each run commits a dated
snapshot only if something changed, then pushes, so the repo history has every version. A launchd job has no
ssh-agent, so use an SSH key without a passphrase, a key stored in the macOS keychain (`UseKeychain yes` in
`~/.ssh/config`), or HTTPS with `gh auth setup-git`.

**CLI**

```bash
venv/bin/python -m mcp_proxy memory post "I'm 5'8\""
```

```bash
venv/bin/python -m mcp_proxy memory recall "how tall am I"
```

Also: `memory read [path]`, `memory process` (file everything in the inbox now), `memory status`, and
`memory sync --no-push`.

**Not done yet:** the library is stored unencrypted. Anyone with the bearer token can read and write it.

## Blocked tools

Tools that send, delete, cancel, start prints, upload, or change printer settings are blocked by default
(see `DEFAULT_DENY` in `src/mcp_proxy/config.py`). They still appear in `forward`'s description, marked
`(disabled)`. To allow one, add it to the config:

```yaml
tools:
  allow: ["mac-messages__tool_send_message"]
```

## Setup

```bash
ollama pull qwen3.5:4b
```

```bash
python3 -m venv venv && venv/bin/pip install -e ".[dev]"
```

```bash
mkdir -p ~/.config/mcp-proxy && cp config.example.yaml ~/.config/mcp-proxy/config.yaml
```

Put the Hack Club key (from https://ai.hackclub.com/dashboard) in `.env` at the project root as
`HCAI_KEY=...`. The file is gitignored, and the proxy loads it at startup without overriding variables that are
already set. `~/.config/mcp-proxy/.env` works too. As another option, store the key in the keychain; the prompt
keeps it out of shell history:

```bash
security add-generic-password -U -s mcp-proxy-hackclub -a mcp-proxy -w
```

Try it:

```bash
venv/bin/python -m mcp_proxy list
```

```bash
venv/bin/python -m mcp_proxy ask "what's on my calendar tomorrow?"
```

Run it as a background service (launchd). On first start it creates a bearer token in the keychain:

```bash
./deploy/install.sh
```

```bash
venv/bin/python -m mcp_proxy token
```

Expose it with Tailscale Funnel:

```bash
tailscale funnel --bg 8765
```

Then point the cloud agent at `https://<mac-name>.<tailnet>.ts.net/mcp` with the header
`Authorization: Bearer <token>`.

**macOS permissions:** under launchd, `mac-messages` needs Full Disk Access. Grant it to
`venv/bin/python`'s real binary (`readlink -f venv/bin/python`) in System Settings → Privacy & Security.
Spotify tools need the Spotify desktop app installed.

## Local use over stdio

```json
{ "mcpServers": { "mcp-proxy": { "command": "/path/to/mcp_proxy/venv/bin/python", "args": ["-m", "mcp_proxy", "serve", "--stdio"] } } }
```

The proxy skips any server named `mcp-proxy` during discovery, so it never connects to itself.

## Caveats

- **Hack Club AI rules** say the service is not for "proxies" or "coding agents". A cloud coding agent calling
  this proxy, which then calls Hack Club, may break those rules. Check with Hack Club first. To use only the
  local model, set `backends.hackclub.enabled: false`.
- With Funnel on, the endpoint is reachable from the public internet. The bearer token is the only thing
  protecting it. Keep the token secret, and rotate it by deleting the keychain item and restarting.
- `qwen3.5:4b` is small. Requests with many steps, or servers with many tools (bambu has 75), may go wrong.
  Pass `server` to `forward` to narrow the choice, or set a bigger local model.
- Images in tool results (for example printer camera snapshots) are replaced with a placeholder.

## Logs

- Proxy log: `~/Library/Logs/mcp-proxy/proxy.log`
- Each stdio server's stderr: `~/Library/Logs/mcp-proxy/<server>.stderr.log`
- Nightly memory sync: `~/Library/Logs/mcp-proxy/memory-sync.log`

## Tests

```bash
venv/bin/python -m pytest
```
