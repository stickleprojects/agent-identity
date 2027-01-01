#!/usr/bin/env bash
# Give a repo's GitHub Actions a token for your user-owned GitHub Project. Neither GITHUB_TOKEN,
# a GitHub App nor a fine-grained token can reach one, so this is a classic personal access token
# with the `project` scope. YOU run this, in your own terminal: Claude sessions never do, and
# nothing here prints the token. See docs/project-token.md, which says what that does not stop.
#
# Usage: project-token.sh set <owner/name>
#          Prompt for the token, make the environment `project-board` (only `main` can deploy to
#          it), set its secret PROJECT_TOKEN, and keep a copy in your keyring for `check`.
#          Run it again to rotate the token.
#        project-token.sh check <owner/name>
#          Is the environment still `main` only, the secret there, and the token still valid?
#
# Untested: whether `project` alone is enough for the workflow. GitHub's Actions guide asks for
# `project` and `repo`. Do not add `repo` (write access to every repo you have) without deciding to.
set +xva   # never trace or auto-export: a shell started with -x or -a would leak the token
set -euo pipefail

# Fixed, not overridable: the token is sent here.
api=https://api.github.com
environment=project-board
branch=main
secret=PROJECT_TOKEN
# Not the App keys' service (claude-sdlc): `agent-identity.sh key` prints any entry of that one
# which a config names.
service=agent-identity-owner
warn_days=14

die() { echo "project-token: $*" >&2; exit 1; }
usage() { sed -n '/^# Usage:/,/^# Untested/p' "$0" | sed '$d' >&2; exit 2; }

# Only the repo's owner, by hand. The session check stops mistakes, not a process that sets out
# to get round it (docs/project-token.md).
require_owner() {
  local var login
  for var in CLAUDECODE CLAUDE_CODE_SESSION_ID CLAUDE_CODE_ENTRYPOINT SDLC_AGENT_IDENTITY AGENT_ID_IDENTITY; do
    [[ -z "${!var:-}" ]] || die "this is a Claude session ($var is set); run it yourself, in your own terminal"
  done
  local tool
  for tool in gh curl jq secret-tool; do
    command -v "$tool" >/dev/null || die "$tool not found"
  done
  login="$(gh api user 2>/dev/null | jq -r '.login // empty' 2>/dev/null)" || login=""
  [[ "${login,,}" == "${owner,,}" && -n "$login" ]] \
    || die "gh must be signed in as $owner, the repo's owner (it is: ${login:-an App, or nobody}). Run: gh auth login"
}

# GET/PUT/... as the signed-in owner. Returns 4 when GitHub says not found.
owner_api() {
  local out err rc=0
  err="$(mktemp)"
  out="$(gh api "$@" 2>"$err")" || rc=$?
  if ((rc != 0)); then
    if grep -q 'HTTP 404' "$err"; then rm -f "$err"; return 4; fi
    echo "project-token: GitHub refused: $(tr '\n' ' ' <"$err")" >&2
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
  printf '%s\n' "$out"
}

# Ask GitHub about token $1. Sets $expires, or says why the token won't do and returns 1.
# The token goes to curl on stdin (-K -), never in its arguments; -q ignores ~/.curlrc.
inspect_token() {
  local headers status scopes
  headers="$(printf 'header = "Authorization: Bearer %s"\n' "$1" \
    | curl -q -sS --max-time 30 -D - -o /dev/null -K - "$api/user")" \
    || { echo "project-token: couldn't reach GitHub; try again" >&2; return 1; }
  headers="${headers//$'\r'/}"
  status="$(awk '/^HTTP\// {code = $2} END {print code}' <<<"$headers")"
  case "$status" in
    200) ;;
    401) echo "project-token: GitHub rejects the token: it is wrong, expired or deleted" >&2; return 1 ;;
    *) echo "project-token: GitHub answered ${status:-nothing} when checking the token; try again" >&2; return 1 ;;
  esac
  scopes="$(sed -n 's/^x-oauth-scopes: *//Ip' <<<"$headers")"
  [[ "$scopes" == project ]] \
    || { echo "project-token: the token's scopes are '${scopes:-none}'; it must have 'project' and nothing else" >&2; return 1; }
  expires="$(sed -n 's/^github-authentication-token-expiration: *//Ip' <<<"$headers")"
  [[ -n "$expires" ]] || { echo "project-token: the token has no expiry date; make one that does" >&2; return 1; }
}

# The environment's branch and tag rules that are not `main`, one per line.
other_policies() {
  jq -r --arg b "$branch" '.branch_policies[] | select(.name != $b or (.type // "branch") != "branch")
    | "\(.type // "branch") \(.name)"' <<<"$1"
}

ensure_environment() {
  local path="repos/$repo/environments/$environment" json rc=0 policies others
  json="$(owner_api "$path")" || rc=$?
  ((rc == 0 || rc == 4)) || exit 1
  if ((rc == 4)) || [[ "$(jq -r '.deployment_branch_policy.custom_branch_policies // false' <<<"$json")" != true ]]; then
    # Replacing an environment's settings would drop reviewers and wait timers: leave those alone.
    if ((rc == 0)) && jq -e '[.protection_rules[]? | select(.type != "branch_policy")] | length > 0' <<<"$json" >/dev/null; then
      die "the environment $environment already has reviewers or a wait timer. Set its deployment branches to '$branch' only at https://github.com/$repo/settings/environments, then run this again"
    fi
    owner_api --method PUT "$path" --input - >/dev/null \
      <<<'{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}' \
      || die "couldn't create the environment $environment (a private repo needs a paid GitHub plan)"
  fi
  policies="$(owner_api "$path/deployment-branch-policies")" || die "couldn't read $environment's branch rules"
  others="$(other_policies "$policies")"
  [[ -z "$others" ]] \
    || die "the environment $environment also lets these deploy: ${others//$'\n'/, }. Remove them at https://github.com/$repo/settings/environments, then run this again"
  if ! jq -e --arg b "$branch" 'any(.branch_policies[]; .name == $b)' <<<"$policies" >/dev/null; then
    owner_api --method POST "$path/deployment-branch-policies" -f name="$branch" -f type=branch >/dev/null \
      || die "couldn't limit $environment to $branch"
  fi
}

# "Only main can deploy" protects the token only if nothing reaches main without your approval:
# an agent that can push to main can add a workflow that reads the secret.
warn_unreviewed_main() {
  local json
  json="$(owner_api "repos/$repo/rules/branches/$branch" 2>/dev/null)" || json='[]'
  jq -e 'any(.[]?; .type == "pull_request" and ((.parameters.required_approving_review_count // 0) > 0
    or .parameters.require_code_owner_review == true))' <<<"$json" >/dev/null && return 0
  json="$(owner_api "repos/$repo/branches/$branch/protection" 2>/dev/null)" || json='{}'
  jq -e '.required_pull_request_reviews | . != null and ((.required_approving_review_count // 0) > 0
    or .require_code_owner_reviews == true)' <<<"$json" >/dev/null && return 0
  echo "WARNING: $branch on $repo doesn't require a review, so whoever can push to it (an agent's App"
  echo "         included) can read the token with a workflow. Require one: https://github.com/$repo/settings/branches"
}

secret_updated_at() {
  local json
  json="$(owner_api "repos/$repo/environments/$environment/secrets/$secret")" || return $?
  jq -r '.updated_at // empty' <<<"$json"
}

set_token() {
  [[ -t 0 ]] || die "set reads the token from a terminal; run it in one (nothing piped in)"
  require_owner
  owner_api "repos/$repo" >/dev/null || die "can't read $repo"
  cat <<EOT
Create the token at https://github.com/settings/tokens/new (a CLASSIC token, not fine-grained):
  1. Note: $repo $secret
  2. Expiration: pick a date (not "No expiration")
  3. Scopes: tick 'project' and nothing else
  4. Generate token, and copy it (it starts ghp_)
The token can read and change EVERY project you can, not just one.
Untested: whether 'project' alone is enough. Don't add 'repo' to find out.

EOT
  local token=""
  read -rsp "Paste the token for $repo (nothing shows), then Enter: " token
  echo
  [[ "$token" =~ ^ghp_[A-Za-z0-9]+$ ]] || die "that isn't a classic token (ghp_...); nothing changed"
  inspect_token "$token" || die "nothing changed"
  ensure_environment
  printf '%s' "$token" | gh secret set "$secret" --env "$environment" --repo "$repo" \
    || die "couldn't set the secret $secret"
  printf '%s' "$token" | secret-tool store --label "GitHub project token ($repo)" \
    service "$service" account "project-token:${repo,,}" \
    || die "the secret is set on GitHub, but the keyring copy failed, so check won't work; run set again"
  local updated
  updated="$(secret_updated_at)" || updated=""
  mkdir -p "${state%/*}"
  printf '%s\n' "$updated" > "$state"
  echo "ok: $repo has the secret $secret in the environment $environment ($branch only); the token expires $expires"
  echo "When you rotate it, delete the old token at https://github.com/settings/tokens"
  warn_unreviewed_main
}

check_token() {
  require_owner
  local path="repos/$repo/environments/$environment" json policies others updated rc=0 bad=0
  fail() { echo "FAIL: $*"; bad=1; }

  json="$(owner_api "$path")" || rc=$?
  ((rc != 4)) || die "no environment $environment on $repo; run: $0 set $repo"
  ((rc == 0)) || exit 1
  policies="$(owner_api "$path/deployment-branch-policies")" || policies='{"branch_policies":[]}'
  others="$(other_policies "$policies")"
  if [[ "$(jq -r '.deployment_branch_policy.custom_branch_policies // false' <<<"$json")" == true && -z "$others" ]] \
    && jq -e --arg b "$branch" 'any(.branch_policies[]; .name == $b)' <<<"$policies" >/dev/null; then
    echo "ok:   only $branch can deploy to $environment"
  else
    fail "$environment is not limited to $branch only: https://github.com/$repo/settings/environments"
  fi

  updated="$(secret_updated_at)" || rc=$?
  if ((rc == 0)); then echo "ok:   secret $secret is set (last changed $updated)"
  else fail "secret $secret is not set in $environment; run: $0 set $repo"; fi

  local token=""
  token="$(secret-tool lookup service "$service" account "project-token:${repo,,}")" || token=""
  if [[ -z "$token" ]]; then
    fail "no copy of the token in your keyring, so its validity can't be checked; run: $0 set $repo"
  else
    if ((rc == 0)) && [[ "$updated" != "$(cat "$state" 2>/dev/null)" ]]; then
      fail "the secret was changed by something else since set ran here, so the keyring copy may not be it; run: $0 set $repo"
    fi
    if inspect_token "$token"; then
      echo "ok:   the token is valid, scope 'project' only, expires $expires"
      local left=$(( ($(date -d "$expires" +%s) - $(date +%s)) / 86400 ))
      ((left >= warn_days)) || echo "note: it expires in $left day(s); rotate it with: $0 set $repo"
    else
      fail "the token no longer works; run: $0 set $repo"
    fi
  fi
  warn_unreviewed_main
  echo "note: this does not prove the workflow works; 'project' alone is untested"
  return "$bad"
}

[[ $# -eq 2 ]] || usage
command="$1" repo="$2" expires=""
[[ "$repo" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$ ]] || die "the repo must be owner/name, got: $repo"
owner="${repo%/*}"
# Same folder as the repo's App config (agent-identity.sh's repo_key). Holds no secret.
key="${repo,,}"
state="${XDG_CONFIG_HOME:-$HOME/.config}/sdlc/${key//\//_}/project-token.state"

case "$command" in
  set) set_token ;;
  check) check_token ;;
  *) usage ;;
esac
