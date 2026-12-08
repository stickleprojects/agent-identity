#!/usr/bin/env python3
"""Open one PR per repo that moves its agent-identity pin to a new commit.

Usage: agent-identity.sh bump-pins [--ref <sha>] [--dry-run] [owner/name ...]

Repos default to every repo with an App on this machine (~/.config/sdlc/<owner>_<repo>/agent.env);
the ones whose .claude/settings.json doesn't pin this plugin are skipped. Each PR is committed and
opened by that repo's own App, so branch protection still waits for a person's review. Nothing is
checked out: it all goes through the GitHub API. --ref defaults to the latest commit on main.
"""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

PLUGIN_REPO = "stickleprojects/agent-identity"
MARKETPLACE = "stickleprojects-agent-identity"
SCRIPTS = Path(__file__).resolve().parent
API = (os.environ.get("SDLC_GITHUB_API") or os.environ.get("AGENT_ID_GITHUB_API") or "https://api.github.com").rstrip("/")


class GitHubError(Exception):
    def __init__(self, status, message):
        super().__init__(f"GitHub answered {status}: {message}")
        self.status = status


def api(method, path, token=None, body=None):
    req = urllib.request.Request(API + path, method=method, data=None if body is None else json.dumps(body).encode())
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "agent-identity-bump-pins")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("message", "")
        except ValueError:
            msg = ""
        raise GitHubError(e.code, msg) from None
    return json.loads(raw) if raw else {}


def plugin_version(sha, token=None):
    try:
        got = api("GET", f"/repos/{PLUGIN_REPO}/contents/.claude-plugin/plugin.json?ref={sha}", token)
        return json.loads(base64.b64decode(got["content"]))["version"]
    except (GitHubError, KeyError, ValueError):
        return sha[:7]


def configured_repos():
    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "sdlc"
    repos = []
    for env in sorted(root.glob("*/agent.env")):
        owner, sep, name = env.parent.name.partition("_")  # GitHub owners can't contain "_"
        if sep and owner and name:
            repos.append(f"{owner}/{name}")
    return repos


def repo_token(repo):
    env = {k: v for k, v in os.environ.items() if k not in ("SDLC_AGENT_CONFIG", "AGENT_ID_CONFIG")}
    env["SDLC_AGENT_REPO"] = repo
    out = subprocess.run(["bash", str(SCRIPTS / "agent-identity.sh"), "token"], env=env, text=True, capture_output=True)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError((out.stderr.strip().splitlines() or ["no token"])[-1])
    return out.stdout.strip()


def requester():
    out = subprocess.run(["git", "config", "user.name"], text=True, capture_output=True)
    return out.stdout.strip()


def bump(repo, sha, version, dry_run):
    """Returns (status, detail): status is one of pr, open, current, skip, would."""
    try:
        token = repo_token(repo)
    except RuntimeError as e:
        return "skip", f"no token from its App ({e})"
    info = api("GET", f"/repos/{repo}", token)
    base = info["default_branch"]
    try:
        got = api("GET", f"/repos/{repo}/contents/.claude/settings.json?ref={base}", token)
    except GitHubError as e:
        if e.status == 404:
            return "skip", f"no .claude/settings.json on {base}"
        raise
    text = base64.b64decode(got["content"]).decode()
    try:
        old = json.loads(text)["extraKnownMarketplaces"][MARKETPLACE]["source"]["ref"]
    except (ValueError, KeyError, TypeError):
        return "skip", "doesn't pin this plugin"
    if old == sha:
        return "current", f"already at {version}"
    branch = f"agent-identity-{version}" if re.fullmatch(r"[0-9.]+", version) else f"agent-identity-{sha[:7]}"
    owner = repo.split("/")[0]
    existing = api("GET", f"/repos/{repo}/pulls?state=open&head={owner}:{branch}", token)
    if existing:
        return "open", existing[0]["html_url"]
    if text.count(old) != 1:
        return "skip", f"the old ref appears {text.count(old)} times in .claude/settings.json; change it by hand"
    old_version = plugin_version(old, token)
    if dry_run:
        return "would", f"{old_version} -> {version} on {base}"
    head = api("GET", f"/repos/{repo}/git/ref/heads/{base}", token)["object"]["sha"]
    api("POST", f"/repos/{repo}/git/refs", token, {"ref": f"refs/heads/{branch}", "sha": head})
    who = requester()
    message = f"Claude: agent-identity plugin {old_version} -> {version}\n\nPins {PLUGIN_REPO} at {sha}."
    if who:
        message += f"\n\nRequested-by: {who}"
    new_text = text.replace(old, sha)
    api("PUT", f"/repos/{repo}/contents/.claude/settings.json", token, {
        "message": message, "branch": branch, "sha": got["sha"],
        "content": base64.b64encode(new_text.encode()).decode(),
    })
    body = (
        f"Moves this repo's pin of the agent-identity plugin from {old_version} (`{old[:7]}`) to {version} "
        f"(`{sha[:7]}`): https://github.com/{PLUGIN_REPO}/compare/{old}...{sha}\n\n"
        "After it merges:\n"
        "- A session that is running when the plugin updates loses `gh` and `git push` until it is restarted.\n"
        "- The first new session installs the new version during startup and doesn't get the identity. "
        "Start one more new session, and check `echo $SDLC_AGENT_IDENTITY`.\n\n"
        "Opened by `agent-identity.sh bump-pins`.\n\n— Claude"
    )
    pr = api("POST", f"/repos/{repo}/pulls", token, {
        "title": f"Claude: agent-identity plugin {old_version} -> {version}", "head": branch, "base": base, "body": body,
    })
    return "pr", pr["html_url"]


def main(argv=None):
    p = argparse.ArgumentParser(prog="agent-identity.sh bump-pins", description=__doc__.split("\n\n")[0])
    p.add_argument("--ref", help="full commit sha to pin (default: latest on main)")
    p.add_argument("--dry-run", action="store_true", help="say what would change; open nothing")
    p.add_argument("repos", nargs="*", metavar="owner/name")
    args = p.parse_args(argv)

    sha = args.ref or api("GET", f"/repos/{PLUGIN_REPO}/commits/main")["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        p.error("--ref must be a full 40-character commit sha")
    version = plugin_version(sha)
    repos = args.repos or configured_repos()
    print(f"agent-identity {version} ({sha})")
    prs, failed = [], False
    for repo in repos:
        try:
            status, detail = bump(repo, sha, version, args.dry_run)
        except GitHubError as e:
            status, detail, failed = "fail", str(e), True
        print(f"  {repo}: {status}: {detail}")
        if status in ("pr", "open"):
            prs.append(detail)
    if prs:
        print("Waiting for a person's review:\n" + "\n".join(f"  {u}" for u in prs))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
