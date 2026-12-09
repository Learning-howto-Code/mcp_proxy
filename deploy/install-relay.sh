#!/usr/bin/env bash
# Install (or reinstall) the relay as a systemd user service on a Linux box (e.g. a Raspberry Pi).
# Needs MCP_PROXY_TOKEN (the Mac proxy's bearer token) in ~/.config/mcp-proxy/.env.
set -euo pipefail
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT"
[ -x venv/bin/python ] || python3 -m venv venv
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q -e .
if ! grep -q '^MCP_PROXY_TOKEN=' "$HOME/.config/mcp-proxy/.env" 2>/dev/null; then
  echo "Put MCP_PROXY_TOKEN=<token> in ~/.config/mcp-proxy/.env first" >&2
  exit 1
fi
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
sed -e "s#__PROJECT__#$PROJECT#g" deploy/mcp-proxy-relay.service > "$UNIT_DIR/mcp-proxy-relay.service"
systemctl --user daemon-reload
systemctl --user enable --now mcp-proxy-relay.service
systemctl --user restart mcp-proxy-relay.service
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
  echo "To keep the relay running after logout and across reboots, run: sudo loginctl enable-linger $USER"
fi
echo "Relay running on 127.0.0.1:8766. Expose it with: tailscale funnel --bg 8766"
