#!/usr/bin/env bash
# SessionStart hook (hooks/hooks.json): every Bash command in the session commits, pushes and
# comments as the agent's GitHub App, by appending agent-identity.sh's environment to
# $CLAUDE_ENV_FILE. When the identity isn't configured it adds nothing, and the session acts as the
# person. It never blocks a session from starting.
#
# This is the --hook half of claude-sdlc's .sdlc/scripts/agent-session.sh. Its launcher half (start
# `claude` with the identity, and claude-sdlc's tests-locked note) stays in claude-sdlc.
set -euo pipefail

[[ -n "${CLAUDE_ENV_FILE:-}" ]] || exit 0
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${CLAUDE_PROJECT_DIR:-.}" 2>/dev/null || true
# Quiet in a repo with no App: installed at user scope, this runs in every repo (agent-identity#1).
"$here/agent-identity.sh" show >/dev/null 2>&1 || exit 0
"$here/agent-identity.sh" env >> "$CLAUDE_ENV_FILE" || true

# Say so when a newer version of this plugin is on main and this repo pins it, so the session can
# offer `agent-identity.sh bump-pins`. Checked at most once a day; quiet offline, and never blocks.
# AGENT_ID_UPDATE_CHECK=0 turns it off.
update_notice() {
  [[ "${AGENT_ID_UPDATE_CHECK:-1}" != 0 ]] || return 0
  grep -qs '"stickleprojects-agent-identity"' .claude/settings.json || return 0
  local running latest cache="${XDG_CACHE_HOME:-$HOME/.cache}/agent-identity/latest-version"
  running="$(grep -o '"version": *"[^"]*"' "$here/../.claude-plugin/plugin.json" | grep -o '[0-9][^"]*')" || return 0
  if [[ -z "$(find "$cache" -mmin -1440 2>/dev/null)" ]]; then
    mkdir -p "${cache%/*}"
    curl -fsS -m 5 "${AGENT_ID_LATEST_URL:-https://raw.githubusercontent.com/stickleprojects/agent-identity/main/.claude-plugin/plugin.json}" 2>/dev/null \
      | grep -o '"version": *"[^"]*"' | grep -o '[0-9][^"]*' > "$cache.tmp" && [[ -s "$cache.tmp" ]] && mv "$cache.tmp" "$cache"
    rm -f "$cache.tmp"
  fi
  latest="$(cat "$cache" 2>/dev/null)" || return 0
  [[ -n "$latest" && "$latest" != "$running" ]] || return 0
  [[ "$(printf '%s\n%s\n' "$running" "$latest" | sort -V | tail -n 1)" == "$latest" ]] || return 0
  echo "agent-identity: this repo runs plugin $running, and $latest is on main. To move every repo's pin, run: $here/agent-identity.sh bump-pins (one PR per repo, each needing the person's review; --dry-run first shows what it would do)."
}
update_notice || true
