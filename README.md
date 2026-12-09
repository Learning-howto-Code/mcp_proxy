# mcp_proxy

Lets cloud agents and other LLM harnesses use the MCP servers installed on this Mac.

The proxy finds the MCP servers configured for Claude Code and Claude Desktop and connects to all of them.
It exposes **one** MCP tool, `forward`. The host LLM sends a plain-language request. A worker LLM on the Mac
picks the tools, calls them, and returns its answer along with the raw tool outputs.

```
cloud agent ──HTTPS + bearer──▶ Tailscale Funnel ──▶ relay on the Pi (127.0.0.1:8766/mcp)
                                                         │  Mac online?  yes → pass through
                                                         │               no  → "offline", queue job, get_result later
                                                         ▼  (tailnet only, tailscale serve)
                                                     mcp_proxy on the Mac (127.0.0.1:8765/mcp)
                                                         │  forward(request)
                                                         ├─ injection screen (Hack Club, gpt-oss-safeguard-20b)
                                                         ├─ router (local Ollama) picks servers
                                                         ├─ private servers → Ollama worker (qwen3.5:4b, on-device)
                                                         └─ public servers  → Hack Club AI worker
                                                                 │
                              mac-messages · apple-calendar · spotify · music-vibes · bambu-printer
```

## When the Mac is offline

The Mac can't answer when it is asleep, off or off the network, so agents connect to a small relay on a
Raspberry Pi instead (`python -m mcp_proxy relay`, see `src/mcp_proxy/relay.py`). The relay exposes the same
`forward` tool plus `get_result`.

- **Mac online:** requests pass straight through to the Mac.
- **Mac offline:** `forward` answers within seconds: the Mac is offline (with when it was last seen), and the
  request is queued as a job. Nothing hangs.
- **Mac back:** the relay checks the Mac's `/healthz` every 15 s. When it answers, queued jobs run oldest first,
  **read-only**: only tools that clearly just look things up are offered (`get`, `list`, `search`, `find`, `read`,
  ... and never `send`, `delete`, `play`, `set`, `create`, ...). A request that needs an action has to be sent
  again. The agent collects answers with `get_result(job_id)`.
- Jobs expire after 24 h unrun; results are kept 7 days. A job is retried at most 3 times.
- If the Mac drops mid-request, the agent is told the outcome is unknown and a read-only rerun is queued.
- While a request runs, the relay keeps checking the Mac. If it stops answering twice in a row (lid closed,
  asleep), the relay gives up on the call at once instead of waiting out the timeout. A queued job cut off
  this way goes back in the queue without using up one of its 3 attempts.
- A replayed job is told when it was first sent, so "today" or "tomorrow" keep their original meaning.
  The Mac's worker is always given the current date and time.

On the Mac itself:

- Every `forward` call answers within `worker.request_timeout` (240 s), even if a model or tool hangs.
- While a request runs, the proxy holds a `caffeinate -i` assertion so idle sleep can't cut it off. Closing
  the lid on battery still puts the Mac to sleep; the relay handles that case.
- After the Mac wakes from sleep, the proxy checks every server connection and rebuilds the stale ones before
  the next request, instead of waiting for the 10-minute retry.

Relay setup on the Pi (Python 3.11+):

```bash
git clone <this repo> ~/mcp_proxy && cd ~/mcp_proxy
```

```bash
mkdir -p ~/.config/mcp-proxy && (umask 077; echo "MCP_PROXY_TOKEN=<the Mac's token>" > ~/.config/mcp-proxy/.env)
```

```bash
./deploy/install-relay.sh
```

```bash
tailscale funnel --bg 8766
```

The Pi must reach the Mac over the tailnet. If the Pi doesn't use MagicDNS (`tailscale set --accept-dns=true`),
pin the Mac's name to its tailnet addresses (`tailscale ip <mac-name>`) in `/etc/hosts`:

```bash
echo "$(tailscale ip -4 <mac-name>) <mac-name>.<tailnet>.ts.net" | sudo tee -a /etc/hosts
```

On the Mac, serve the proxy to the tailnet only (no Funnel):

```bash
tailscale funnel --https=443 off
```

```bash
tailscale serve --bg 8765
```

Agents then use `https://<pi-name>.<tailnet>.ts.net/mcp` with the same bearer token. Relay settings are under
`relay:` in the Pi's `~/.config/mcp-proxy/config.yaml`; `upstream_url` (the Mac's tailnet URL) is required:

```yaml
relay:
  upstream_url: https://<mac-name>.<tailnet>.ts.net/mcp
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

Expose it to your tailnet, and put the relay on a Pi in front of it (see "When the Mac is offline"):

```bash
tailscale serve --bg 8765
```

Then point the cloud agent at the relay, `https://<pi-name>.<tailnet>.ts.net/mcp`, with the header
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
- With Funnel on (on the Pi), the endpoint is reachable from the public internet. The bearer token is the only thing
  protecting it. Keep the token secret, and rotate it by deleting the keychain item and restarting.
- `qwen3.5:4b` is small. Requests with many steps, or servers with many tools (bambu has 75), may go wrong.
  Pass `server` to `forward` to narrow the choice, or set a bigger local model.
- Images in tool results (for example printer camera snapshots) are replaced with a placeholder.

## Logs

- Proxy log: `~/Library/Logs/mcp-proxy/proxy.log`
- Each stdio server's stderr: `~/Library/Logs/mcp-proxy/<server>.stderr.log`

## Tests

```bash
venv/bin/python -m pytest
```
