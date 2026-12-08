"""agent-identity.sh bump-pins, against a fake GitHub API, and the session hook's update notice."""
import base64
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pytest

from conftest import REPO, identity, run

OLD = "a" * 40
NEW = "b" * 40


def b64(text):
    return base64.b64encode(text.encode()).decode()


def pinned_settings(ref):
    return json.dumps({
        "permissions": {"allow": ["Bash(ls:*)"]},
        "extraKnownMarketplaces": {"stickleprojects-agent-identity": {
            "source": {"source": "github", "repo": "stickleprojects/agent-identity", "ref": ref}}},
        "enabledPlugins": {"agent-identity@stickleprojects-agent-identity": True},
    }, indent=2) + "\n"


class FakeGitHub:
    """Just enough of GitHub's REST API for bump-pins. Records every write."""

    def __init__(self):
        self.settings = {}  # repo -> settings.json text on its default branch
        self.open_prs = {}  # repo -> [head branch]
        self.writes = []
        self.tokens = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                fake.tokens.append(self.headers.get("Authorization"))
                code, body = fake.get(urlparse(self.path))
                self.reply(code, body)

            def do_POST(self):
                self.write()

            def do_PUT(self):
                self.write()

            def write(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.tokens.append(self.headers.get("Authorization"))
                fake.writes.append((self.command, self.path, body))
                url = "https://github.test/pr/1" if self.path.endswith("/pulls") else ""
                self.reply(201, {"html_url": url})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def get(self, url):
        path, query = url.path, url.query
        if path == "/repos/stickleprojects/agent-identity/commits/main":
            return 200, {"sha": NEW}
        if path == "/repos/stickleprojects/agent-identity/contents/.claude-plugin/plugin.json":
            version = {OLD: "0.1.2", NEW: "0.1.3"}.get(query.removeprefix("ref="))
            return (200, {"content": b64(json.dumps({"version": version}))}) if version else (404, {})
        parts = path.strip("/").split("/")
        repo = "/".join(parts[1:3])
        rest = "/".join(parts[3:])
        if rest == "":
            return 200, {"default_branch": "trunk"}
        if rest == "contents/.claude/settings.json":
            if repo not in self.settings:
                return 404, {"message": "Not Found"}
            assert query == "ref=trunk"
            return 200, {"content": b64(self.settings[repo]), "sha": "filesha"}
        if rest == "pulls":
            head = query.split("head=")[1].split("&")[0].split(":")[1]
            return 200, [{"html_url": "https://github.test/pr/old"}] if head in self.open_prs.get(repo, []) else []
        if rest == "git/ref/heads/trunk":
            return 200, {"object": {"sha": "headsha"}}
        return 404, {"message": f"unexpected {path}"}


@pytest.fixture
def github(agent_env):
    tmp, env = agent_env
    fake = FakeGitHub()
    yield fake, tmp, {**env, "SDLC_GITHUB_API": fake.url}
    fake.server.shutdown()


def add_app(tmp, key):
    d = tmp / "config" / "sdlc" / key
    d.mkdir(parents=True)
    shutil.copy(tmp / "config" / "sdlc" / "o_r" / "agent.env", d / "agent.env")


def bump(env, *args):
    plain = {k: v for k, v in env.items() if k != "SDLC_AGENT_REPO"}
    return identity(plain, "bump-pins", *args)


def test_opens_one_pr_per_pinned_repo_as_that_repos_app(github):
    fake, tmp, env = github
    add_app(tmp, "o_plain")
    add_app(tmp, "o_none")
    fake.settings["o/r"] = pinned_settings(OLD)
    fake.settings["o/plain"] = '{"permissions": {}}\n'
    out = bump(env)
    assert out.returncode == 0, out.stderr
    assert "o/r: pr: https://github.test/pr/1" in out.stdout
    assert "o/plain: skip: doesn't pin this plugin" in out.stdout
    assert "o/none: skip: no .claude/settings.json on trunk" in out.stdout
    assert "Waiting for a person's review" in out.stdout
    # Every call to the repo used its App's installation token.
    assert set(t for t in fake.tokens if t) == {"Bearer ghs_test"}
    ref, put, pr = fake.writes
    assert ref[1] == "/repos/o/r/git/refs"
    assert ref[2] == {"ref": "refs/heads/agent-identity-0.1.3", "sha": "headsha"}
    new_text = base64.b64decode(put[2]["content"]).decode()
    assert new_text == pinned_settings(NEW), "only the ref changes; the rest of the file is kept as it was"
    assert put[2]["branch"] == "agent-identity-0.1.3" and put[2]["sha"] == "filesha"
    assert pr[2]["base"] == "trunk" and pr[2]["title"].endswith("0.1.2 -> 0.1.3")
    assert "one more new session" in pr[2]["body"] and "@" not in pr[2]["body"]


def test_dry_run_writes_nothing(github):
    fake, _, env = github
    fake.settings["o/r"] = pinned_settings(OLD)
    out = bump(env, "--dry-run")
    assert out.returncode == 0, out.stderr
    assert "o/r: would: 0.1.2 -> 0.1.3 on trunk" in out.stdout
    assert fake.writes == []


def test_current_pins_and_open_prs_are_left_alone(github):
    fake, tmp, env = github
    add_app(tmp, "o_busy")
    fake.settings["o/r"] = pinned_settings(NEW)
    fake.settings["o/busy"] = pinned_settings(OLD)
    fake.open_prs["o/busy"] = ["agent-identity-0.1.3"]
    out = bump(env)
    assert "o/r: current: already at 0.1.3" in out.stdout
    assert "o/busy: open: https://github.test/pr/old" in out.stdout
    assert fake.writes == []


def test_named_repos_and_a_given_ref(github):
    fake, _, env = github
    fake.settings["o/r"] = pinned_settings(NEW)
    out = bump(env, "--ref", OLD, "o/r")
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith(f"agent-identity 0.1.2 ({OLD})")
    assert "o/r: pr:" in out.stdout
    assert bump(env, "--ref", "abc123").returncode != 0, "a short sha is refused"


def test_a_repo_without_an_app_is_skipped(github):
    fake, _, env = github
    out = bump(env, "o/elsewhere")
    assert "o/elsewhere: skip: no token from its App" in out.stdout and fake.writes == []


# --- the session hook's update notice -------------------------------------------------------


def hook(env, tmp, latest, pinned=True, **extra):
    project = tmp / "project"
    (project / ".claude").mkdir(parents=True, exist_ok=True)
    (project / ".claude" / "settings.json").write_text(pinned_settings(OLD) if pinned else "{}\n")
    cache = tmp / "cache" / "agent-identity"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "latest-version").write_text(latest + "\n")
    return run(["bash", str(REPO / "scripts/session-hook.sh")], env={
        **env, "CLAUDE_ENV_FILE": str(tmp / "claude.env"), "CLAUDE_PROJECT_DIR": str(project),
        "XDG_CACHE_HOME": str(tmp / "cache"), **extra})


def running_version():
    return json.loads((REPO / ".claude-plugin/plugin.json").read_text())["version"]


def test_the_hook_says_when_a_newer_version_is_on_main(agent_env):
    tmp, env = agent_env
    out = hook(env, tmp, "99.0.0")
    assert out.returncode == 0, out.stderr
    assert f"runs plugin {running_version()}, and 99.0.0 is on main" in out.stdout
    assert "bump-pins" in out.stdout
    assert "SDLC_AGENT_IDENTITY=" in (tmp / "claude.env").read_text(), "the identity is still written"


@pytest.mark.parametrize("latest,pinned,extra", [
    (None, True, {}),  # up to date
    ("0.0.1", True, {}),  # main is older (a pin to a branch)
    ("99.0.0", False, {}),  # this repo doesn't pin the plugin
    ("99.0.0", True, {"AGENT_ID_UPDATE_CHECK": "0"}),
])
def test_the_hook_is_quiet_otherwise(agent_env, latest, pinned, extra):
    tmp, env = agent_env
    out = hook(env, tmp, latest or running_version(), pinned, **extra)
    assert out.returncode == 0 and out.stdout == "", out.stdout


def test_the_hook_checks_main_at_most_once_a_day(agent_env):
    tmp, env = agent_env
    calls = tmp / "curl"
    hook(env, tmp, "99.0.0")
    assert not calls.exists() or "raw.githubusercontent" not in calls.read_text(), "a fresh cache isn't refetched"
    old = tmp / "cache" / "agent-identity" / "latest-version"
    os.utime(old, (0, 0))
    (tmp / "body-other").write_text('{"version": "98.0.0"}')
    hook_out = run(["bash", str(REPO / "scripts/session-hook.sh")], env={
        **env, "CLAUDE_ENV_FILE": str(tmp / "claude.env"), "CLAUDE_PROJECT_DIR": str(tmp / "project"),
        "XDG_CACHE_HOME": str(tmp / "cache")})
    assert "raw.githubusercontent" in calls.read_text()
    assert "98.0.0 is on main" in hook_out.stdout
