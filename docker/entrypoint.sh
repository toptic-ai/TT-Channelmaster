#!/bin/bash
set -euo pipefail

VERSION="$(cat /app/VERSION)"

echo ""
sed "s/{VERSION}/${VERSION}/" /app/BRANDING
echo ""

# ── Root setup (runs once, before dropping to claude user) ───────────────

# SSH keys (if mounted)
if [ -d /tmp/.ssh-keys ]; then
    mkdir -p /home/claude/.ssh
    for f in /tmp/.ssh-keys/*; do
        fname=$(basename "$f")
        [[ "$fname" == ..* ]] && continue
        cp -L "$f" "/home/claude/.ssh/$fname" 2>/dev/null && echo "[entrypoint] SSH: $fname"
    done
    chmod 700 /home/claude/.ssh
    chmod 600 /home/claude/.ssh/id_* 2>/dev/null || true
    chmod 644 /home/claude/.ssh/known_hosts 2>/dev/null || true
    if [ -e /home/claude/.ssh/ssh_config ]; then
        mv /home/claude/.ssh/ssh_config /home/claude/.ssh/config
    fi
    chown -R claude:claude /home/claude/.ssh
fi

# Extension files. On k3s the skills, plugins and MCP scripts the roles list
# arrive as an archive in an optional ConfigMap and are unpacked into the
# config folder, where docker's bind mount already has them.
EXTENSIONS_MOUNT=/tmp/.config-extensions
CONFIG_ROOT=/app/config
source "$(dirname "${BASH_SOURCE[0]}")/extensions.sh"
unpack_config_extensions "$EXTENSIONS_MOUNT" "$CONFIG_ROOT"

# Git identity for the agents' commits. Set CHANNELMASTER_GIT_USER_NAME /
# CHANNELMASTER_GIT_USER_EMAIL in the deploying shell (deploy/docker.sh and
# deploy/k8s.sh pass them into the container) to commit under your own name.
DEFAULT_GIT_USER_NAME='channelmaster'
DEFAULT_GIT_USER_EMAIL='agent@toptic.ai'
gosu claude git config --global user.name "${CHANNELMASTER_GIT_USER_NAME:-${DEFAULT_GIT_USER_NAME}}"
gosu claude git config --global user.email "${CHANNELMASTER_GIT_USER_EMAIL:-${DEFAULT_GIT_USER_EMAIL}}"

# Claude config dir
mkdir -p /home/claude/.claude
chown -R claude:claude /home/claude/.claude

# Channel bus socket dirs
for d in /run/channelmaster "/tmp/channelmaster-$(id -u claude)"; do
    mkdir -p "$d" 2>/dev/null || true
    chmod 700 "$d" 2>/dev/null || true
    chown claude:claude "$d" 2>/dev/null || true
done

# ── Check Claude Code auth ────────────────────────────────────────────────
#
# Each agent has its own CLAUDE_CONFIG_DIR under /home/claude/.claude/agents/
# (set by channelmaster at spawn time) so concurrent Claude Code sessions
# don't collide on shared credentials. We don't know here which roles the
# running config has — that's channelmaster's job at startup — so we only
# check for three pre-launch conditions that let channelmaster usefully run:
#
#   1. At least one per-agent cred file exists, OR
#   2. ANTHROPIC_API_KEY is set (works for any role), OR
#   3. The shared ~/.claude/.credentials.json exists (dev-mode fallback).
#
# If none are present, block startup with a clear message pointing at
# `ttcm login <role>`. channelmaster itself still surfaces per-role auth
# errors for any role whose credentials are missing — this block just
# catches the common "deployed but no one logged in yet" case.

G='\033[0;32m'; C='\033[0;36m'; R='\033[0;31m'
B='\033[1m'; DIM='\033[2m'; D='\033[0m'

CLAUDE_CONFIG_ROOT=/home/claude/.claude

has_any_agent_creds() {
    [ -d "${CLAUDE_CONFIG_ROOT}/agents" ] || return 1
    for d in "${CLAUDE_CONFIG_ROOT}/agents"/*/; do
        [ -f "${d}.credentials.json" ] && return 0
    done
    return 1
}

echo "[entrypoint] Checking Claude Code auth..."
AUTH_SOURCES=()
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
    AUTH_SOURCES+=("ANTHROPIC_API_KEY env")
fi
if has_any_agent_creds; then
    AGENT_COUNT=$(find "${CLAUDE_CONFIG_ROOT}/agents" -maxdepth 2 -name .credentials.json 2>/dev/null | wc -l)
    AUTH_SOURCES+=("${AGENT_COUNT} per-agent login(s)")
fi
if [ -f "${CLAUDE_CONFIG_ROOT}/.credentials.json" ]; then
    AUTH_SOURCES+=("shared ~/.claude/.credentials.json")
fi

if [ "${#AUTH_SOURCES[@]}" -gt 0 ]; then
    AUTH_DETAIL=$(IFS=' · '; echo "${AUTH_SOURCES[*]}")
    echo ""
    echo -e "  ${DIM}┌─── auth ──────────────────────────────────────────────────────────────────────────────┐${D}"
    echo -e "  ${DIM}│${D}  ${G}✓${D} ${B}${AUTH_DETAIL}${D}"
    echo -e "  ${DIM}└───────────────────────────────────────────────────────────────────────────────────────┘${D}"
    echo ""
else
    echo ""
    echo -e "  ${DIM}┌─── auth ──────────────────────────────────────────────────────────────────────────────┐${D}"
    echo -e "  ${DIM}│${D}  ${R}✗${D} No Claude Code credentials found"
    echo -e "  ${DIM}│${D}"
    echo -e "  ${DIM}│${D}  Log in each agent:   ${C}ttcm login <role>${D}"
    echo -e "  ${DIM}│${D}  Or set an API key:   ${C}kubectl set env ... ANTHROPIC_API_KEY=...${D}"
    echo -e "  ${DIM}│${D}  Then restart:        ${C}kubectl rollout restart ...${D} (k8s) or ${C}ttcm docker${D}"
    echo -e "  ${DIM}│${D}"
    echo -e "  ${DIM}│${D}  ${DIM}Container stays up so you can exec into it.${D}"
    echo -e "  ${DIM}└───────────────────────────────────────────────────────────────────────────────────────┘${D}"
    echo ""
    # Keep container alive for the user to exec into and run `ttcm login`.
    trap 'exit 0' TERM INT
    while true; do
        sleep 3600 &
        wait $!
    done
fi

# ── Drop to claude user and run ──────────────────────────────────────────
#
# gosu execs directly as the claude user without creating a login shell.
# All Docker env vars (TT_TOKEN_*, ANTHROPIC_API_KEY, WORKDIR_BASE, etc.)
# pass through unchanged. HOME is set correctly to /home/claude by gosu.

echo "[entrypoint] Launching channelmaster as user claude"
cd /app
export HOME=/home/claude

if [ $# -gt 0 ]; then
    exec gosu claude "$@"
else
    exec gosu claude python -m channelmaster.main --config "${CONFIG_ROOT}/channelmaster.yaml"
fi
