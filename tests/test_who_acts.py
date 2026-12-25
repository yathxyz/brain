"""Who acts: BRAIN_AGENT alone decides between the owner and an agent, and a
harness whose profile forgot it is refused."""

import json
import os
import subprocess
import sys
import time

import pytest

import brain_cli
from conftest import SRC, secret

CLI = f"import sys; sys.path.insert(0, {str(SRC)!r}); import brain_cli; brain_cli.main()"
LOGIN = "run `brain login` once on this computer"
# What the commands of each harness see, as its programs set it.
HARNESSES = {
    "Claude Code": {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "74a0", "AI_AGENT": "claude-code_2-1_agent"},
    "omp": {"OMPCODE": "1", "CLAUDECODE": "1"},
    "Codex": {"CODEX_THREAD_ID": "0199", "CODEX_SESSION_ID": "0199", "CODEX_CI": "1"},
    "Antigravity": {"ANTIGRAVITY_AGENT": "1"},
}
# docs/API.md names the same.
MARKS = {"CLAUDECODE": "Claude Code", "CLAUDE_CODE_SESSION_ID": "Claude Code", "OMPCODE": "omp", "OMP_BRAIN": "omp",
         "CODEX_THREAD_ID": "Codex", "CODEX_SESSION_ID": "Codex", "CODEX_CI": "Codex", "CODEX_SANDBOX": "Codex",
         "CODEX_SANDBOX_NETWORK_DISABLED": "Codex", "ANTIGRAVITY_AGENT": "Antigravity",
         "AI_AGENT": "the agent harness some-name"}


@pytest.fixture
def brain(service, cluster, tmp_path):
    """brain(*args, agents=, owner=, signed_in=, **env): a command where these credentials are, each its own token."""
    login = {"publicBaseUrl": service, "clientId": "terminal", "scopes": ["brain"], "revocationUrl": None,
             "authorizationUrl": "http://127.0.0.1:9/authorize", "tokenUrl": "http://127.0.0.1:9/token"}
    (tmp_path / "login-settings.json").write_text(json.dumps(login))

    def run(*args, agents=True, owner=False, signed_in=False, input="", **env):
        here = {k: v for k, v in os.environ.items() if not k.startswith("BRAIN_")}
        here |= {"BRAIN_URL": service, "BRAIN_LOGIN_CONFIG": str(tmp_path / "login-settings.json"),
                 "XDG_STATE_HOME": str(tmp_path / f"state-{signed_in}")}
        if agents:
            here["BRAIN_TOKEN_FILE"] = str(cluster["root"] / "agents.token")
        if owner:
            here["BRAIN_OWNER_TOKEN_FILE"] = str(cluster["root"] / "owner.token")
        if signed_in:  # whoami tells the sign-in from the owner's token: it is another owner's
            store = tmp_path / "state-True" / "brain" / "login.json"
            store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            store.touch(mode=0o600)
            store.write_text(json.dumps({"binding": login, "access_token": secret("laptop"), "refresh_token": "r",
                                         "expires_at": time.time() + 900, "expires_in": 900}))
        return subprocess.run([sys.executable, "-I", "-c", CLI, *args], capture_output=True, text=True, input=input,
                              env=here | env, cwd=tmp_path, timeout=60)
    return run


@pytest.mark.parametrize("agent", [None, "", "0", "1", "yes"])
@pytest.mark.parametrize("owner", [False, True])
@pytest.mark.parametrize("signed_in", [False, True])
def test_the_variable_alone_decides(brain, agent, owner, signed_in):
    env = {} if agent is None else {"BRAIN_AGENT": agent}
    done = brain("whoami", owner=owner, signed_in=signed_in, **env)
    if agent in ("1", "yes"):
        first, token = "an agent, because BRAIN_AGENT is set (credential: BRAIN_TOKEN_FILE)", "agents@test (token agents)"
    elif owner:
        first, token = "the owner, because BRAIN_AGENT is not set (credential: BRAIN_OWNER_TOKEN_FILE)", "(token owner)"
    elif signed_in:
        first, token = "the owner, because BRAIN_AGENT is not set (credential: the stored sign-in)", "(token laptop)"
    else:
        # The agents' token is there, and is not used without a word.
        assert done.returncode == 1 and not done.stdout and done.stderr.startswith(f"brain: {LOGIN}")
        assert done.stderr.count("\n") == 1
        return
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0] == first and token in lines[1], done.stdout


def test_an_agent_without_its_token_does_not_become_the_owner(brain):
    done = brain("whoami", agents=False, owner=True, signed_in=True, BRAIN_AGENT="1")
    assert done.returncode == 1 and not done.stdout and "BRAIN_TOKEN_FILE, the agents' token, is not set" in done.stderr


@pytest.mark.parametrize("args", [["--owner", "whoami"], ["whoami", "--owner"], ["--own", "whoami"]])
def test_there_is_no_flag(brain, args):
    done = brain(*args, owner=True, BRAIN_AGENT="1")
    assert done.returncode == 2 and not done.stdout and "unrecognized arguments" in done.stderr
    assert "--owner" not in brain("--help").stdout


@pytest.mark.parametrize("name", HARNESSES)
@pytest.mark.parametrize("agent", [None, "", "0"])
def test_a_harness_whose_profile_forgot_the_variable_is_refused(brain, api, name, agent):
    env = HARNESSES[name] | ({} if agent is None else {"BRAIN_AGENT": agent})
    for args in (["whoami"], ["add", "note", "By a forgotten profile"], ["login"]):
        done = brain(*args, owner=True, signed_in=True, **env)
        assert done.returncode == 1 and not done.stdout, done.stdout
        assert f"this runs under {name} (" in done.stderr, done.stderr
        assert f"the profile that starts {name} must set BRAIN_AGENT=1" in done.stderr
    assert not api.ok("GET", "/v1/search?q=forgotten")["results"]
    # What tells nothing and asks nothing of the service still works.
    assert brain("--version", **env).returncode == 0


@pytest.mark.parametrize("name", HARNESSES)
def test_a_harness_whose_profile_sets_it_acts_as_an_agent(brain, name):
    done = brain("whoami", owner=True, signed_in=True, BRAIN_AGENT="1", **HARNESSES[name])
    assert done.returncode == 0 and done.stdout.startswith("an agent, because"), done.stderr


@pytest.mark.parametrize("mark", MARKS)
def test_each_mark_is_enough(brain, mark):
    done = brain("whoami", owner=True, **{mark: "some-name"})
    assert done.returncode == 1 and not done.stdout
    assert f"this runs under {MARKS[mark]} ({mark} is set)" in done.stderr, done.stderr


def test_the_tests_know_every_mark():
    assert MARKS.keys() == brain_cli.HARNESS_MARKS.keys()


def test_an_agent_does_not_sign_in(brain, tmp_path):
    done = brain("login", BRAIN_AGENT="1")
    assert done.returncode == 1 and not done.stdout and "only the owner signs in" in done.stderr, done.stderr
    assert not (tmp_path / "state-False" / "brain" / "login.json").exists()


def test_without_the_settings_for_a_sign_in_it_says_so(brain):
    done = brain("whoami", BRAIN_LOGIN_CONFIG="")
    assert done.returncode == 1 and "BRAIN_LOGIN_CONFIG, which `brain login` needs, is not set" in done.stderr
    assert done.stderr.count("\n") == 1


@pytest.mark.parametrize("env,file,token,holds", [
    ({"BRAIN_AGENT": "1"}, "BRAIN_TOKEN_FILE", "owner", "an agent's token, but brain gives it the trust owner"),
    ({}, "BRAIN_OWNER_TOKEN_FILE", "agents", "the owner's token, but brain gives it the trust agent"),
])
def test_whoami_says_first_that_a_token_is_in_the_wrong_place(brain, cluster, env, file, token, holds):
    done = brain("whoami", **env, **{file: str(cluster["root"] / f"{token}.token")})
    assert done.returncode == 0 and done.stdout.startswith(f"WRONG TOKEN: {file} should hold {holds}\n"), done.stdout


def test_a_plain_terminal_in_workbench_is_the_owners(brain):
    assert brain("whoami", owner=True, WB_SESSION="t_1").stdout.startswith("the owner")


def test_the_gate_says_why_it_cannot_tell(brain):
    call = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": "x.py"}})
    done = brain("task", "gate", owner=True, input=call, BRAIN_TASK="project:none", CLAUDECODE="1")
    assert done.returncode == 0 and "BRAIN_AGENT is not set" in json.loads(done.stdout)["systemMessage"]
