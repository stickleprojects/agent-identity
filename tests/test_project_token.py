"""scripts/project-token.sh, against stub gh, curl and secret-tool. The script is run on a real
pseudo-terminal, as the owner would, so what it echoes is checked too."""
import json
import os
import pty
import select
import subprocess
import time

import pytest

from conftest import REPO, run

SCRIPT = str(REPO / "scripts/project-token.sh")
TOKEN = "ghp_SECRETsecret0123456789"
ENV_PATH = "repos/o/r/environments/project-board"
EXPIRY = "2099-01-31 00:00:00 UTC"

# State lives in $STUB: env.json and policies.json (the environment), secret (what gh was given),
# keyring (secret-tool's entry), argv (every call's arguments), environ (every call's environment).
GH = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
d, a = Path(os.environ["STUB"]), sys.argv[1:]
with open(d / "argv", "a") as f: f.write("gh " + " ".join(a) + "\n")
with open(d / "environ", "a") as f: f.write(json.dumps(dict(os.environ)) + "\n")
def out(x): print(json.dumps(x)); sys.exit(0)
def missing(): sys.stderr.write("gh: Not Found (HTTP 404)\n"); sys.exit(1)
def load(n): return json.loads((d / n).read_text()) if (d / n).exists() else None
if a[:2] == ["secret", "set"]:
    (d / "secret").write_text(sys.stdin.read()); (d / "updated").write_text("2027-01-02T10:00:00Z"); sys.exit(0)
method = a[a.index("--method") + 1] if "--method" in a else "GET"
path = next(x for x in a[1:] if x == "user" or x.startswith("repos/"))
if path == "user": out({"login": (d / "login").read_text()})
if path == "repos/o/r": out({})
if path == "repos/o/r/rules/branches/main": out(load("rules.json") or [])
if path == "repos/o/r/branches/main/protection":
    out(load("protection.json")) if load("protection.json") else missing()
if path.endswith("/secrets/PROJECT_TOKEN"):
    out({"updated_at": (d / "updated").read_text()}) if (d / "updated").exists() else missing()
if path.endswith("/deployment-branch-policies"):
    policies = load("policies.json") or []
    if method == "POST":
        fields = dict(a[i + 1].split("=", 1) for i, x in enumerate(a) if x == "-f")
        (d / "policies.json").write_text(json.dumps(policies + [fields])); out(fields)
    out({"branch_policies": policies})
if method == "PUT":
    env = dict(json.loads(sys.stdin.read()), protection_rules=[])
    (d / "env.json").write_text(json.dumps(env)); out(env)
out(load("env.json")) if load("env.json") else missing()
"""

CURL = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
d = Path(os.environ["STUB"])
config = sys.stdin.read()
with open(d / "argv", "a") as f: f.write("curl " + " ".join(sys.argv[1:]) + "\n")
with open(d / "environ", "a") as f: f.write(json.dumps(dict(os.environ)) + "\n")
(d / "curl-config").write_text(config)
reply = json.loads((d / "reply.json").read_text())
print(f"HTTP/2 {reply['status']} \r")
for name, value in reply["headers"].items(): print(f"{name}: {value}\r")
"""

SECRET_TOOL = r"""#!/usr/bin/env bash
echo "secret-tool $*" >> "$STUB/argv"
env -0 | grep -qz ghp_ && echo leaked >> "$STUB/leak"
case "$1" in
  store) cat > "$STUB/keyring" ;;
  lookup) [[ -f "$STUB/keyring" ]] && cat "$STUB/keyring" ;;
esac
"""


def reply(tmp, status=200, scopes="project", expiry=EXPIRY):
    headers = {"x-oauth-scopes": scopes}
    if expiry:
        headers["github-authentication-token-expiration"] = expiry
    (tmp / "reply.json").write_text(json.dumps({"status": status, "headers": headers}))


@pytest.fixture
def owner(tmp_path):
    """The owner's terminal: a clean environment with no Claude or identity variables."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in [("gh", GH), ("curl", CURL), ("secret-tool", SECRET_TOOL)]:
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    (tmp_path / "login").write_text("o")
    reply(tmp_path)
    env = {
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "STUB": str(tmp_path),
    }
    return tmp_path, env


def terminal(env, *args, paste=None, bash=()):
    """Run the script on a pseudo-terminal, pasting `paste` at the prompt. Returns (code, screen)."""
    main, side = pty.openpty()
    proc = subprocess.Popen(["bash", *bash, SCRIPT, *args], env=env, stdin=side, stdout=side, stderr=side)
    os.close(side)
    screen, deadline = b"", time.time() + 30
    while time.time() < deadline:
        if select.select([main], [], [], 0.1)[0]:
            try:
                chunk = os.read(main, 4096)
            except OSError:
                break
            if not chunk:
                break
            screen += chunk
            if paste is not None and b"then Enter: " in screen:
                time.sleep(0.2)  # let `read -s` turn echo off
                os.write(main, paste.encode() + b"\n")
                paste = None
        elif proc.poll() is not None:
            break
    code = proc.wait(timeout=5)
    os.close(main)
    return code, screen.decode(errors="replace")


def set_token(env, paste=TOKEN, **kwargs):
    return terminal(env, "set", "o/r", paste=paste, **kwargs)


def text(tmp, name):
    return (tmp / name).read_text() if (tmp / name).exists() else ""


def untouched(tmp):
    return not any((tmp / n).exists() for n in ["secret", "keyring", "env.json"])


def test_set_creates_a_main_only_environment_and_stores_the_token(owner):
    tmp, env = owner
    code, screen = set_token(env)
    assert code == 0, screen
    assert text(tmp, "secret") == TOKEN and text(tmp, "keyring") == TOKEN
    assert json.loads(text(tmp, "env.json"))["deployment_branch_policy"] == {
        "protected_branches": False, "custom_branch_policies": True}
    assert json.loads(text(tmp, "policies.json")) == [{"name": "main", "type": "branch"}]
    assert "gh secret set PROJECT_TOKEN --env project-board --repo o/r" in text(tmp, "argv")
    assert "service agent-identity-owner account project-token:o/r" in text(tmp, "argv")
    assert "tick 'project' and nothing else" in screen and "Untested" in screen


@pytest.mark.parametrize("bash", [(), ("-x",), ("-a",)])
def test_the_token_is_never_shown_passed_as_an_argument_or_exported(owner, bash):
    tmp, env = owner
    code, screen = set_token(env, bash=bash)
    assert code == 0, screen
    code, checked = terminal(env, "check", "o/r", bash=bash)
    assert code == 0, checked
    assert TOKEN not in screen + checked + text(tmp, "argv") + text(tmp, "environ")
    assert not (tmp / "leak").exists()
    assert TOKEN in text(tmp, "curl-config"), "curl gets it on stdin"
    for path in (tmp / "config").rglob("*"):
        assert path.is_dir() or TOKEN not in path.read_text()


def test_rotating_replaces_the_token_and_adds_no_second_rule(owner):
    tmp, env = owner
    assert set_token(env)[0] == 0
    assert set_token(env, paste="ghp_newone")[0] == 0
    assert text(tmp, "secret") == text(tmp, "keyring") == "ghp_newone"
    assert len(json.loads(text(tmp, "policies.json"))) == 1
    assert text(tmp, "argv").count("--method PUT") == 1


@pytest.mark.parametrize("variable", [
    "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "SDLC_AGENT_IDENTITY", "AGENT_ID_IDENTITY"])
@pytest.mark.parametrize("command", ["set", "check"])
def test_refuses_inside_a_claude_session(owner, variable, command):
    tmp, env = owner
    code, screen = terminal({**env, variable: "1"}, command, "o/r")
    assert code == 1 and "Claude session" in screen
    assert text(tmp, "argv") == "", "nothing was called, the keyring included"


@pytest.mark.parametrize("login", ["someone-else", ""])
@pytest.mark.parametrize("command", ["set", "check"])
def test_refuses_anyone_but_the_repos_owner(owner, login, command):
    tmp, env = owner
    (tmp / "login").write_text(login)
    (tmp / "keyring").write_text(TOKEN)
    code, screen = terminal(env, command, "o/r")
    assert code == 1 and "signed in as o" in screen
    assert "secret-tool" not in text(tmp, "argv") and not (tmp / "secret").exists()


def test_set_takes_nothing_from_a_pipe(owner):
    tmp, env = owner
    out = subprocess.run(["bash", SCRIPT, "set", "o/r"], env=env, input=TOKEN + "\n", text=True, capture_output=True)
    assert out.returncode == 1 and "terminal" in out.stderr
    assert untouched(tmp)


@pytest.mark.parametrize("paste,answer,says", [
    ("github_pat_abc", {}, "classic token"),
    ('ghp_a"b', {}, "classic token"),
    (TOKEN, {"status": 401}, "rejects"),
    (TOKEN, {"status": 500}, "answered 500"),
    (TOKEN, {"scopes": "project, repo"}, "nothing else"),
    (TOKEN, {"scopes": "read:project"}, "nothing else"),
    (TOKEN, {"scopes": ""}, "nothing else"),
    (TOKEN, {"expiry": ""}, "no expiry"),
])
def test_set_refuses_a_token_that_will_not_do_and_changes_nothing(owner, paste, answer, says):
    tmp, env = owner
    reply(tmp, **answer)
    code, screen = set_token(env, paste=paste)
    assert code == 1 and says in screen, screen
    assert untouched(tmp)


@pytest.mark.parametrize("rule", [{"name": "release/*", "type": "branch"}, {"name": "main", "type": "tag"}])
def test_set_refuses_an_environment_others_can_deploy_to(owner, rule):
    tmp, env = owner
    (tmp / "env.json").write_text(json.dumps(
        {"deployment_branch_policy": {"custom_branch_policies": True}, "protection_rules": []}))
    (tmp / "policies.json").write_text(json.dumps([rule]))
    code, screen = set_token(env)
    assert code == 1 and rule["name"] in screen
    assert not (tmp / "secret").exists()


def test_set_keeps_an_environments_reviewers(owner):
    tmp, env = owner
    (tmp / "env.json").write_text(json.dumps(
        {"deployment_branch_policy": None, "protection_rules": [{"type": "required_reviewers"}]}))
    code, screen = set_token(env)
    assert code == 1 and "reviewers" in screen
    assert "--method PUT" not in text(tmp, "argv") and not (tmp / "secret").exists()


def test_check_passes_after_set_and_warns_near_expiry(owner):
    tmp, env = owner
    assert set_token(env)[0] == 0
    code, screen = terminal(env, "check", "o/r")
    assert code == 0, screen
    assert "valid" in screen and "FAIL" not in screen and "rotate" not in screen
    soon = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(time.time() + 3 * 86400))
    reply(tmp, expiry=soon)
    code, screen = terminal(env, "check", "o/r")
    assert code == 0 and "rotate it" in screen


@pytest.mark.parametrize("breakage,says", [
    ("expired", "no longer works"),
    ("no-secret", "is not set"),
    ("no-copy", "no copy of the token"),
    ("changed", "changed by something else"),
    ("opened", "not limited to main"),
])
def test_check_fails_on_each_broken_link(owner, breakage, says):
    tmp, env = owner
    assert set_token(env)[0] == 0
    if breakage == "expired":
        reply(tmp, status=401)
    elif breakage == "no-secret":
        (tmp / "updated").unlink()
    elif breakage == "no-copy":
        (tmp / "keyring").unlink()
    elif breakage == "changed":
        (tmp / "updated").write_text("2027-03-03T00:00:00Z")
    else:
        (tmp / "policies.json").write_text(json.dumps([{"name": "*", "type": "branch"}]))
    code, screen = terminal(env, "check", "o/r")
    assert code == 1 and says in screen, screen


@pytest.mark.parametrize("file,body,warns", [
    (None, None, True),
    ("protection.json", {"required_pull_request_reviews": {"require_code_owner_reviews": True}}, False),
    ("protection.json", {"required_pull_request_reviews": {"required_approving_review_count": 0}}, True),
    ("protection.json", {"required_status_checks": {}}, True),
    ("rules.json", [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}], False),
    ("rules.json", [{"type": "deletion"}], True),
])
def test_warns_when_main_takes_unreviewed_changes(owner, file, body, warns):
    tmp, env = owner
    if file:
        (tmp / file).write_text(json.dumps(body))
    for code, screen in [set_token(env), terminal(env, "check", "o/r")]:
        assert code == 0 and ("WARNING" in screen) == warns, screen


def test_check_without_any_setup(owner):
    _, env = owner
    code, screen = terminal(env, "check", "o/r")
    assert code == 1 and "no environment" in screen


@pytest.mark.parametrize("args", [[], ["set"], ["show", "o/r"], ["key", "o/r"], ["set", "not-a-repo"]])
def test_there_is_no_command_that_prints_the_token(owner, args):
    tmp, env = owner
    (tmp / "keyring").write_text(TOKEN)
    code, screen = terminal(env, *args)
    assert code != 0 and TOKEN not in screen


def test_the_app_key_command_cannot_reach_the_projects_keyring_entry(owner):
    # A session can write an App config, and `agent-identity.sh key` prints the entry it names.
    tmp, env = owner
    assert set_token(env)[0] == 0
    (tmp / "config/sdlc/o_r/agent.env").write_text(
        "SDLC_AGENT_APP_ID=1\nSDLC_AGENT_APP_SLUG=x\nSDLC_AGENT_KEY=keyring:project-token:o/r\n")
    (tmp / "argv").write_text("")
    run(["bash", str(REPO / "scripts/agent-identity.sh"), "key"], env={**env, "SDLC_AGENT_REPO": "o/r"})
    assert "service claude-sdlc account project-token:o/r" in text(tmp, "argv")
    assert "agent-identity-owner" not in text(tmp, "argv")


def test_nothing_else_in_the_plugin_reads_the_token(owner):
    for path in [*(REPO / "scripts").iterdir(), REPO / "hooks/hooks.json"]:
        if path.is_file() and path.name != "project-token.sh":
            body = path.read_text()
            assert "agent-identity-owner" not in body and "project-token.sh" not in body, path.name
