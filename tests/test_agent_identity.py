import json
import re

import pytest

from conftest import REPO, identity, run

# --- agent identity -------------------------------------------------------------------------


def test_one_identity_and_no_personas():
    # One App serves every session; Claude never acts as the person. Personas were taken out
    # (claude-sdlc #61) and adding Apps back goes through the identity name.
    assert not (REPO / ".claude/personas.conf").exists()
    skill = (REPO / "skills/agent-identity/SKILL.md").read_text()
    assert "persona" not in skill.lower()
    assert "`— Claude`" in skill and "Requested-by:" in skill
    for script in ["agent-identity.sh", "session-hook.sh"]:
        assert "--persona" not in (REPO / "scripts" / script).read_text(), script


def test_token_is_minted_with_a_valid_jwt_and_cached(agent_env):
    tmp, env = agent_env
    first = identity(env, "token")
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip() == "ghs_test"
    header, payload, sig = (tmp / "jwt").read_text().strip().split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    import base64

    claims = json.loads(base64.urlsafe_b64decode(pad(payload)))
    assert claims["iss"] == "123" and claims["exp"] - claims["iat"] <= 600
    (tmp / "sig").write_bytes(base64.urlsafe_b64decode(pad(sig)))
    (tmp / "msg").write_text(f"{header}.{payload}")
    verify = run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-verify",
            str(tmp / "pub.pem"),
            "-signature",
            str(tmp / "sig"),
            str(tmp / "msg"),
        ]
    )
    assert verify.returncode == 0, verify.stdout + verify.stderr
    calls = (tmp / "curl").read_text().count("\n")
    assert identity(env, "token").stdout.strip() == "ghs_test"
    assert (tmp / "curl").read_text().count("\n") == calls, "second call uses the cache"


def test_token_fails_rather_than_printing_null(agent_env):
    tmp, env = agent_env
    (tmp / "body-token").write_text('{"expires_at": "2099-01-01T00:00:00Z"}')
    out = identity(env, "token")
    assert out.returncode != 0 and "null" not in out.stdout


def test_git_credential_answers_only_for_github(agent_env):
    _, env = agent_env
    gh = identity(env, "git-credential", "get", stdin="protocol=https\nhost=github.com\n\n")
    assert gh.stdout == "username=x-access-token\npassword=ghs_test\n"
    other = identity(env, "git-credential", "get", stdin="protocol=https\nhost=gitlab.com\n\n")
    assert other.stdout == ""


def test_env_makes_git_act_as_the_bot(agent_env):
    _, env = agent_env
    out = identity(env, "env")
    assert out.returncode == 0, out.stderr
    assert "GIT_AUTHOR_NAME='stickle-claude[bot]'" in out.stdout
    assert "999+stickle-claude[bot]@users.noreply.github.com" in out.stdout
    assert "SDLC_AGENT_PERSONA" not in out.stdout
    assert "insteadOf" in out.stdout


def test_env_rejects_options(agent_env):
    _, env = agent_env
    assert identity(env, "env", "--persona", "build").returncode == 1


def test_env_without_setup_falls_back_to_the_person(agent_env, tmp_path):
    _, env = agent_env
    out = identity({**env, "XDG_CONFIG_HOME": str(tmp_path / "empty")}, "env")
    assert out.returncode == 0 and out.stdout == ""
    assert "acts as you" in out.stderr


def test_session_hook_writes_the_identity_into_the_session(agent_env):
    # The SessionStart hook (hooks/hooks.json) appends the identity's environment to
    # $CLAUDE_ENV_FILE, so every Bash command in the session acts as the App.
    tmp, env = agent_env
    env_file = tmp / "claude.env"
    out = run(["bash", str(REPO / "scripts/session-hook.sh")], env={**env, "CLAUDE_ENV_FILE": str(env_file)})
    assert out.returncode == 0, out.stderr
    written = env_file.read_text()
    assert "GIT_COMMITTER_NAME='stickle-claude[bot]'" in written
    assert "AGENT_ID_IDENTITY='stickle-claude[bot]'" in written and "SDLC_AGENT_IDENTITY=" in written


def test_session_hook_never_blocks_a_session(agent_env, tmp_path):
    # Not configured, or no env file: the session starts as the person, and the hook exits 0.
    _, env = agent_env
    assert run(["bash", str(REPO / "scripts/session-hook.sh")], env=env).returncode == 0
    env_file = tmp_path / "claude.env"
    out = run(["bash", str(REPO / "scripts/session-hook.sh")],
              env={**env, "SDLC_AGENT_REPO": "o/none", "CLAUDE_ENV_FILE": str(env_file)})
    assert out.returncode == 0 and (not env_file.exists() or env_file.read_text() == "")


def test_agent_id_names_are_aliases_for_sdlc_ones(agent_env):
    # AGENT_ID_* (this module) and SDLC_* (claude-sdlc) both work; SDLC_* wins when both are set.
    _, env = agent_env
    plain = {k: v for k, v in env.items() if k != "SDLC_AGENT_REPO"}
    assert identity({**plain, "AGENT_ID_REPO": "o/r"}, "show").stdout.strip() == "123 stickle-claude"
    both = identity({**plain, "AGENT_ID_REPO": "o/none", "SDLC_AGENT_REPO": "o/r"}, "show")
    assert both.stdout.strip() == "123 stickle-claude"


def test_not_configured_points_at_this_module_or_the_given_docs(agent_env):
    _, env = agent_env
    other = {**env, "SDLC_AGENT_REPO": "o/none"}
    assert "stickleprojects/agent-identity" in identity(other, "env").stderr
    assert ".sdlc/docs/agent-identity.md" in identity({**other, "AGENT_ID_DOCS": ".sdlc/docs/agent-identity.md"}, "env").stderr


def test_each_repo_has_its_own_apps(agent_env):
    # An App made for o/r doesn't leak into another repo on the same machine.
    _, env = agent_env
    assert identity(env, "show").stdout.strip() == "123 stickle-claude"
    other = identity({**env, "SDLC_AGENT_REPO": "o/jobhunt-app"}, "show")
    assert other.returncode == 1
    assert identity({**env, "SDLC_AGENT_REPO": "o/jobhunt-app"}, "env").stdout == ""


def test_check_points_at_the_docs_setting_too(agent_env):
    # agent-identity#1 review: `check` said .sdlc/docs/... after the move; it follows AGENT_ID_DOCS like `env`.
    _, env = agent_env
    other = {**env, "SDLC_AGENT_REPO": "o/none"}
    out = identity(other, "check")
    assert out.returncode == 1 and "stickleprojects/agent-identity" in out.stdout and ".sdlc/" not in out.stdout


def test_session_hook_is_silent_in_a_repo_without_an_app(agent_env, tmp_path):
    # agent-identity#1 review: at user scope the hook runs in every repo; where there's no App it says nothing.
    _, env = agent_env
    env_file = tmp_path / "claude.env"
    out = run(["bash", str(REPO / "scripts/session-hook.sh")],
              env={**env, "SDLC_AGENT_REPO": "o/none", "CLAUDE_ENV_FILE": str(env_file)})
    assert out.returncode == 0 and out.stderr == "" and out.stdout == ""
    assert not env_file.exists() or env_file.read_text() == ""



def wrapper(tmp, env):
    """The gh wrapper `env` writes, over a fake gh that prints the token it was given."""
    fake = tmp / "bin" / "gh"
    fake.write_text('#!/usr/bin/env bash\necho "token=${GH_TOKEN:-none} args=$*"\n')
    fake.chmod(0o755)
    out = identity(env, "env")
    assert out.returncode == 0, out.stderr
    gh = re.search(r"export PATH='([^']+)'", out.stdout)[1] + "/gh"
    helper = re.search(r"GIT_CONFIG_VALUE_1='!([^']+)'", out.stdout)[1]
    return gh, helper


def test_the_gh_wrapper_keeps_its_identity_when_xdg_config_home_moves(agent_env, tmp_path):
    # claude-sdlc#235: spellbound3d's smoke tests sandbox XDG_CONFIG_HOME, and the wrapper said "not
    # configured". It pins the config it was written with.
    tmp, env = agent_env
    gh, _ = wrapper(tmp, env)
    moved = {**env, "XDG_CONFIG_HOME": str(tmp_path / "sandbox")}
    out = run([gh, "pr", "view"], env=moved)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "token=ghs_test args=pr view"


def test_the_gh_wrapper_keeps_its_repo_in_another_checkout(agent_env, tmp_path):
    # From another directory with no SDLC_AGENT_REPO, the repo it was written for still holds.
    tmp, env = agent_env
    gh, _ = wrapper(tmp, env)
    elsewhere = {k: v for k, v in env.items() if k != "SDLC_AGENT_REPO"}
    (tmp_path / "other").mkdir()
    out = run([gh, "api", "user"], env=elsewhere, cwd=tmp_path / "other")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "token=ghs_test args=api user"


def test_git_credential_keeps_its_identity_when_xdg_config_home_moves(agent_env, tmp_path):
    tmp, env = agent_env
    _, helper = wrapper(tmp, env)
    moved = {**env, "XDG_CONFIG_HOME": str(tmp_path / "sandbox")}
    moved.pop("SDLC_AGENT_REPO")
    out = run(["bash", "-c", helper + " get"], env=moved, input="host=github.com\n\n")
    assert out.stdout == "username=x-access-token\npassword=ghs_test\n", out.stderr


@pytest.mark.parametrize("args", [[], ["--version"], ["--help"]], ids=["none", "version", "help"])
def test_the_gh_wrapper_mints_no_token_for_calls_that_make_no_api_call(agent_env, args):
    tmp, env = agent_env
    gh, _ = wrapper(tmp, env)
    before = (tmp / "curl").read_text() if (tmp / "curl").exists() else ""
    out = run([gh, *args], env={**env, "XDG_CONFIG_HOME": "/nonexistent"})
    assert out.returncode == 0 and out.stdout.startswith("token=none"), out.stderr
    after = (tmp / "curl").read_text() if (tmp / "curl").exists() else ""
    assert after == before, "no token request"


def test_sessions_in_two_repos_keep_their_own_gh_wrapper(agent_env, tmp_path):
    # claude-sdlc#358: one wrapper per user, pinned to one repo, gave every session on the machine the
    # identity of the last one to start. Each repo now has its own.
    tmp, env = agent_env
    other = tmp / "config" / "sdlc" / "o_other"
    other.mkdir(parents=True)
    (other / "agent.env").write_text(
        "SDLC_AGENT_APP_ID=456\nSDLC_AGENT_APP_SLUG=other-claude\nSDLC_AGENT_BOT_ID=7\n"
    )
    gh_r, _ = wrapper(tmp, env)
    gh_other, _ = wrapper(tmp, {**env, "SDLC_AGENT_REPO": "o/other"})
    assert gh_r != gh_other
    assert "/o_r/bin/gh" in gh_r and "/o_other/bin/gh" in gh_other
    assert "SDLC_AGENT_REPO='o/r'" in open(gh_r).read()
    assert "SDLC_AGENT_REPO='o/other'" in open(gh_other).read()


def test_the_wrapper_never_wraps_another_repos_wrapper(agent_env):
    # A session started from one that already has a wrapper on PATH finds the real gh behind it.
    tmp, env = agent_env
    gh_r, _ = wrapper(tmp, env)
    wrapped = {**env, "PATH": f"{gh_r.rsplit('/', 1)[0]}:{env['PATH']}", "SDLC_AGENT_REPO": "o/r"}
    out = identity(wrapped, "env")
    assert out.returncode == 0, out.stderr
    text = open(gh_r).read()
    assert f"exec '{tmp / 'bin' / 'gh'}'" in text, text


def test_doctor_shows_what_the_app_may_do_and_warns_when_it_covers_every_repo(agent_env):
    tmp, env = agent_env
    body = {"id": 77, "repository_selection": "selected", "permissions": {"contents": "read"},
            "html_url": "https://github.test/installations/77"}
    (tmp / "body-installation").write_text(json.dumps(body))
    out = identity(env, "doctor")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "permissions: contents read" in out.stdout and "ALL" not in out.stdout
    (tmp / "body-installation").write_text(json.dumps({**body, "repository_selection": "all"}))
    out = identity(env, "doctor")
    assert out.returncode == 0 and "installed on ALL" in out.stdout
    assert "https://github.test/installations/77" in out.stdout
