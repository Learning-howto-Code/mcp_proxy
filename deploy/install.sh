#!/usr/bin/env bash
# Install (or reinstall) the proxy as a launchd user agent.
set -euo pipefail
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="$HOME/Library/LaunchAgents/com.mcp-proxy.plist"
mkdir -p "$HOME/Library/Logs/mcp-proxy" "$HOME/Library/LaunchAgents"
sed -e "s#__PROJECT__#$PROJECT#g" -e "s#__HOME__#$HOME#g" "$PROJECT/deploy/com.mcp-proxy.plist" > "$TARGET"
launchctl bootout "gui/$(id -u)" "$TARGET" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$TARGET"
echo "Loaded $TARGET; logs in ~/Library/Logs/mcp-proxy/proxy.log"
