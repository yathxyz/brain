"""An SSH terminal, a separate browser, the real relay and a loopback public-client provider."""

import base64
import hashlib
import json
import os
import re
import select
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import urlopen

import pytest

import brain_login
import brain_server
from conftest import SRC, serving

CLIENT_ID = "terminal-test"
SCOPES = ["openid", "brain", "offline_access"]
AUTHORIZE = "/public-client/authorize"
TOKEN = "/public-client/exchange"
CODE = """opaque <&"' +/=%>"""
WAIT = 15
CLI = f"import sys; sys.path.insert(0, {str(SRC)!r}); import brain_cli\n"


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, status=200):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != AUTHORIZE:
            return self.send_error(404)
        fields = parse_qs(url.query, keep_blank_values=True)
        if (fields.get("client_id") != [CLIENT_ID] or fields.get("response_type") != ["code"]
                or fields.get("redirect_uri") != [self.server.callback] or fields.get("code_challenge_method") != ["S256"]
                or len(fields.get("scope", [])) != 1 or set(fields["scope"][0].split()) != set(SCOPES)
                or len(fields.get("code_challenge", [])) != 1 or len(fields.get("state", [])) != 1
                or "code_verifier" in fields or "client_secret" in fields):
            return self.send_error(400, "Bad public-client authorization request")
        self.server.challenge = fields["code_challenge"][0]
        self.send_response(302)
        self.send_header("Location", self.server.callback + "?" + urlencode({
            "code": CODE, "state": fields["state"][0], "iss": "https://issuer.example"}))
        self.end_headers()

    def do_POST(self):
        p = self.server
        if self.headers.get_content_type() != "application/x-www-form-urlencoded" or "Authorization" in self.headers:
            return self.send_error(400, "Expected a form with no client authentication")
        query = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode(), keep_blank_values=True)
        if any(len(values) != 1 for values in query.values()) or "client_secret" in query:
            return self.send_error(400)
        fields = {key: values[0] for key, values in query.items()}
        if self.path == "/introspect":
            p.inspected.append(fields.get("token"))
            return self.reply({"active": fields.get("token") == p.access and time.time() < p.exp,
                               "client_id": CLIENT_ID, "scope": " ".join(SCOPES), "username": p.username, "exp": p.exp})
        if fields.get("client_id") != CLIENT_ID:
            return self.send_error(400, "Wrong client")
        if self.path == "/revoke":
            p.revoked.append(fields.get("token"))
            if fields.get("token") != p.refresh:
                return self.send_error(400, "Not the live refresh token")
            p.access = p.refresh = None
            return self.reply({})
        if self.path != TOKEN:
            return self.send_error(404)
        if fields.get("grant_type") == "authorization_code":
            verifier = fields.get("code_verifier", "")
            if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
                return self.send_error(400, "Not a PKCE verifier")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            if (challenge != p.challenge or fields.get("code") != CODE or fields.get("redirect_uri") != p.callback):
                return self.send_error(400, "Wrong code, verifier or redirect URI")
            p.verifier = verifier
            p.challenge = None  # The code cannot be exchanged twice.
        elif fields.get("grant_type") == "refresh_token":
            p.refreshes.append(fields.get("refresh_token"))
            p.refresh_started.set()
            if not p.allow_refresh.wait(WAIT):
                return self.send_error(503, "Test did not release the refresh")
            if fields.get("refresh_token") != p.refresh or p.reject_refresh:
                p.refresh = p.access = None  # Reuse of a rotated token destroys the session.
                return self.reply({"error": "invalid_grant", "error_description": fields.get("refresh_token")}, 400)
        else:
            return self.send_error(400, "Unsupported grant")
        p.issued += 1
        p.access, p.refresh = f"test.access.generation{p.issued}", f"test-refresh-generation{p.issued}"
        p.exp = time.time() + 900
        self.reply({"access_token": p.access, "refresh_token": p.refresh, "expires_in": 900, "token_type": "Bearer"})


@pytest.fixture
def flow(tmp_path, service, service_config):
    with HTTPServer(("127.0.0.1", 0), Provider) as provider, serving(provider) as endpoint:
        provider.issued, provider.username = 0, "alice"
        provider.access = provider.refresh = provider.verifier = provider.challenge = None
        provider.exp = 0
        provider.reject_refresh = False
        provider.inspected, provider.refreshes, provider.revoked = [], [], []
        provider.refresh_started, provider.allow_refresh = threading.Event(), threading.Event()
        provider.allow_refresh.set()
        policy = {"scope": "brain", "users": ["alice"], "actor": {"name": "Terminal user", "kind": "person"},
                  "clearance": [], "trust": "external"}
        public = {**service_config, "tokens": {}, "oidc": {"introspectionUrl": endpoint + "/introspect",
                                                         "clients": {CLIENT_ID: policy}}}
        with brain_server.make_server(public) as server, serving(server) as url:
            provider.callback = url + "/signin/callback"
            config = {"publicBaseUrl": url, "authorizationUrl": endpoint + AUTHORIZE, "tokenUrl": endpoint + TOKEN,
                      "clientId": CLIENT_ID, "scopes": SCOPES, "revocationUrl": endpoint + "/revoke"}
            config_file = tmp_path / "settings.json"
            config_file.write_text(json.dumps(config))
            env = {k: v for k, v in os.environ.items() if not k.startswith("BRAIN_")}
            env.update(HOME=str(tmp_path), XDG_STATE_HOME=str(tmp_path / "state"), BRAIN_LOGIN_CONFIG=str(config_file),
                       BRAIN_URL=service, no_proxy="127.0.0.1", NO_PROXY="127.0.0.1")
            yield SimpleNamespace(env=env, config=config, config_file=config_file, provider=provider,
                                  store=tmp_path / "state" / "brain" / "login.json")


@contextmanager
def command(env, *args, prelude=""):
    with subprocess.Popen([sys.executable, "-I", "-u", "-c", CLI + prelude + "\nbrain_cli.main()", *args],
                          env=env, cwd=env["HOME"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, umask=0o022) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=WAIT)


def run(env, *args, success=True):
    with command(env, *args) as process:
        text = process.communicate(timeout=WAIT)[0].decode()
        assert (process.returncode == 0) == success, text
        return text


def read_until(process, predicate):
    """Read unbuffered chunks: even a child with no output or no newline has a deadline."""
    deadline = time.monotonic() + WAIT
    data = bytearray()
    while True:
        text = data.decode(errors="replace")
        if predicate(text):
            return text
        assert select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))[0], text
        chunk = os.read(process.stdout.fileno(), 8192)
        assert chunk, text
        data.extend(chunk)


class ConfirmationPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.form, self.inputs, self.text = {}, {}, []
        self.in_form = False
        self.can_submit = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            assert not self.form, "Ambiguous confirmation form"
            self.form = attrs
            self.in_form = True
        if not self.in_form or tag not in ("button", "input") or "disabled" in attrs:
            return
        kind = attrs.get("type", "submit" if tag == "button" else "text")
        if kind == "submit":
            self.can_submit = True
        if kind in ("submit", "hidden", "text") and "name" in attrs:
            self.inputs[attrs["name"]] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False

    def handle_data(self, text):
        self.text.append(text)


def sign_in(flow, *, accepted=True):
    issued = flow.provider.issued
    url = flow.config["publicBaseUrl"]
    link = re.compile(re.escape(flow.config["authorizationUrl"]) + r"\?\S+(?=\s)")
    short = re.compile(r"\b[A-Z2-7]{3}-[A-Z2-7]{3}\b")
    with command(flow.env, "login") as terminal:
        prompt = read_until(terminal, lambda text: link.search(text) and short.search(link.sub("", text)))
        authorization = link.search(prompt).group()
        state, = parse_qs(urlsplit(authorization).query)["state"]
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", state)
        raw = base64.urlsafe_b64decode(state + "=")
        assert len(raw) == 32 and base64.urlsafe_b64encode(raw).decode().rstrip("=") == state
        code = base64.b32encode(hashlib.sha256(state.encode()).digest()).decode()[:6]
        confirmation = code[:3] + "-" + code[3:]
        assert confirmation in link.sub("", prompt)

        # Open the printed link as a separate user agent; follow the provider's HTTP redirect.
        with urlopen(authorization, timeout=WAIT) as response:
            assert response.headers.get_content_type() == "text/html"
            target = response.geturl()
            page = ConfirmationPage()
            page.feed(response.read().decode())
            page.close()
        assert confirmation in "".join(page.text)
        assert page.form["method"].upper() == "POST"
        assert page.can_submit
        confirm = urljoin(target, page.form["action"])
        assert confirm == url + "/signin/confirm"
        poll = urlencode({"state": state}).encode()
        with urlopen(url + "/signin/poll", poll, timeout=WAIT) as response:
            assert json.load(response) == {"status": "pending"}
        assert flow.provider.issued == issued
        if not issued:
            assert not flow.store.exists()
        # Submit the controls from that page, not parameters reconstructed from the redirect.
        with urlopen(confirm, urlencode(page.inputs).encode(), timeout=WAIT) as response:
            assert "terminal" in response.read().decode().lower()
        transcript = prompt + terminal.communicate(timeout=WAIT)[0].decode()
        assert (terminal.returncode == 0) == accepted, transcript
    with urlopen(url + "/signin/poll", poll, timeout=WAIT) as response:
        assert json.load(response) == {"status": "pending"}
    for private in (CODE, flow.provider.verifier, flow.provider.access, flow.provider.refresh):
        assert private and private not in transcript
    assert stat.S_IMODE(flow.store.stat().st_mode) == 0o600
    return transcript


def test_refused_account_does_not_replace_previous_login(flow):
    sign_in(flow)
    previous = flow.store.read_bytes()
    flow.provider.username = "not-allowed"
    output = sign_in(flow, accepted=False)
    assert flow.provider.inspected[-1] == flow.provider.access
    assert "brain did not accept" in output.lower() and "Signed in." not in output
    assert flow.store.read_bytes() == previous


def test_login_whoami_and_static_precedence(flow, service_config):
    del flow.config["revocationUrl"]  # A provider need not offer revocation.
    flow.config_file.write_text(json.dumps(flow.config))
    sign_in(flow)
    env, provider = flow.env, flow.provider
    assert "provider sign-in" in run(env, "whoami")
    assert json.loads(run(env, "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    assert provider.inspected == [provider.access] and not provider.refreshes

    files = service_config["tokens"]
    static = {**env, "BRAIN_TOKEN_FILE": files["agents"]["file"], "BRAIN_OWNER_TOKEN_FILE": files["owner"]["file"]}
    assert json.loads(run(static, "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    as_agent = {**static, "BRAIN_AGENT": "1"}
    assert run(as_agent, "whoami") == (
        "agents@test (token agents): trust agent\n"
        "tags that hide a record (what carries none is open to every client of brain):\n"
        "  log      from all but the owner and the agents\n"
        "  prv      from all but the owner and the agents\n")
    assert json.loads(run(as_agent, "--json", "whoami"))["token"] == "agents"
    assert json.loads(run(as_agent, "--owner", "--json", "whoami"))["token"] == "owner"
    assert json.loads(run(static, "--owner", "--json", "whoami"))["token"] == "owner"
    # --owner without an owner token file is the stored sign-in, also beside a default token.
    assert json.loads(run(env, "--owner", "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    beside = {**env, "BRAIN_TOKEN_FILE": files["agents"]["file"]}
    assert json.loads(run(beside, "--owner", "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    assert json.loads(run({**beside, "BRAIN_AGENT": "1"}, "--owner", "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    # Signed in, the person at the terminal acts as themselves, also beside a static token.
    assert json.loads(run(beside, "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    missing = str(Path(env["HOME"]) / "missing.token")
    assert json.loads(run({**env, "BRAIN_TOKEN_FILE": missing}, "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    # Agents don't fall back to the sign-in when their static token is missing
    # or unreadable. Unset, 0, and the empty string aren't agent mode.
    agent = {**beside, "BRAIN_AGENT": "1"}
    assert json.loads(run(agent, "--json", "whoami"))["token"] == "agents"
    assert json.loads(run({**beside, "BRAIN_AGENT": "0"}, "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    assert json.loads(run({**beside, "BRAIN_AGENT": ""}, "--json", "whoami"))["token"] == "oidc:" + CLIENT_ID
    assert missing in run({**env, "BRAIN_AGENT": "1", "BRAIN_TOKEN_FILE": missing}, "whoami", success=False)
    assert "BRAIN_AGENT" in run({**env, "BRAIN_AGENT": "1"}, "whoami", success=False)

    # A configured sign-in remains preferred even when its binding is wrong.
    # Agent calls never inspect the sign-in settings or stored credentials.
    flow.config_file.write_text(json.dumps({**flow.config, "scopes": SCOPES + ["extra"]}))
    assert "configuration has changed" in run(beside, "whoami", success=False)
    flow.config_file.write_text("invalid JSON")
    assert json.loads(run(agent, "--json", "whoami"))["token"] == "agents"
    flow.config_file.write_text(json.dumps(flow.config))

    run(env, "logout")
    assert not flow.store.exists() and not provider.revoked
    assert "brain login" in run(env, "whoami", success=False)
    # Signed out, the static token is used again.
    assert json.loads(run(beside, "--json", "whoami"))["token"] == "agents"


# Only observe the follower; the CLI still opens its real files, locks and sends real HTTP.
# Holding the provider response until this event forces contention even on a single-core builder.
FOLLOWER = """
import os
notified = False
def observe(event, args):
    global notified
    if not notified and event in ('fcntl.flock', 'fcntl.lockf', 'urllib.Request'):
        notified = True
        os.write(1, b'entering credential operation\\n')
sys.addaudithook(observe)
print('ready', flush=True)
sys.stdin.buffer.read(1)
"""


def expire_access(flow):
    saved = json.loads(flow.store.read_bytes())
    saved["expires_at"] = 0
    flow.store.write_text(json.dumps(saved))


def test_cross_process_refresh_rotates_once_and_logout_revokes_new_token(flow):
    p = flow.provider
    # This provider is not a proxy. All CLI operations must reach the configured
    # endpoints directly even when the process inherits an HTTP proxy.
    proxy = flow.config["tokenUrl"].removesuffix(TOKEN)
    flow.env.update(http_proxy=proxy, HTTP_PROXY=proxy, no_proxy="", NO_PROXY="")
    sign_in(flow)
    expire_access(flow)
    old_access, old_refresh = p.access, p.refresh
    with command(flow.env, "--json", "whoami", prelude=FOLLOWER) as follower:
        read_until(follower, lambda text: "ready\n" in text)
        p.allow_refresh.clear()
        with command(flow.env, "--json", "whoami") as leader:
            try:
                assert p.refresh_started.wait(WAIT), "Leader did not try to refresh"
                follower.stdin.write(b"1")
                follower.stdin.flush()
                read_until(follower, lambda text: "entering credential operation\n" in text)
            finally:
                p.allow_refresh.set()
            for process in (leader, follower):
                output = process.communicate(timeout=WAIT)[0].decode()
                assert process.returncode == 0, output
                assert json.loads(output)["token"] == "oidc:" + CLIENT_ID
    assert p.refreshes == [old_refresh] and p.refresh != old_refresh and p.access != old_access
    assert p.inspected[0] == old_access and set(p.inspected[1:]) == {p.access}
    stored = flow.store.read_text()
    assert p.refresh in stored and p.access in stored and old_refresh not in stored and old_access not in stored
    assert stat.S_IMODE(flow.store.stat().st_mode) == 0o600
    rotated = p.refresh
    assert rotated not in run(flow.env, "logout")
    assert not flow.store.exists() and p.revoked == [rotated]


def test_refresh_failure_requires_new_login_and_never_uses_stale_token(flow):
    p = flow.provider
    p.reject_refresh = True
    sign_in(flow)
    expire_access(flow)
    refresh, old_access = p.refresh, p.access
    error = run(flow.env, "whoami", success=False)
    assert "brain login" in error and refresh not in error
    assert p.refreshes == [refresh] and p.inspected == [old_access]
    assert "brain login" in run(flow.env, "whoami", success=False)
    assert p.refreshes == [refresh] and p.inspected == [old_access]


def test_logout_removes_session_even_without_the_original_configuration(flow):
    sign_in(flow)
    env = flow.env.copy()
    del env["BRAIN_LOGIN_CONFIG"]
    run(env, "logout")
    assert not flow.store.exists()


def test_login_poll_deadline(monkeypatch, tmp_path):
    # Advance virtual time for both the poll itself and the interval between polls.
    # A client that counts iterations or only counts sleeps gets the deadline wrong.
    elapsed = 0
    polls = []
    base = "http://127.0.0.1"
    config = {"publicBaseUrl": base, "authorizationUrl": base + AUTHORIZE, "tokenUrl": base + TOKEN,
              "clientId": CLIENT_ID, "scopes": SCOPES}

    def advance(seconds):
        nonlocal elapsed
        assert 0 < seconds <= 300 - elapsed
        elapsed += seconds

    def pending(url, fields, *, timeout):
        assert url == base + "/signin/poll" and set(fields) == {"state"}
        assert 0 < timeout <= 300 - elapsed
        polls.append(fields["state"])
        advance(min(4.5, timeout))
        return {"status": "pending"}

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(brain_login, "time", SimpleNamespace(monotonic=lambda: 173 + elapsed, sleep=advance))
    monkeypatch.setattr(brain_login, "_post", pending)
    with pytest.raises(brain_login.LoginError, match="timed out"):
        brain_login.login(config)
    assert elapsed == 300 and len(polls) > 1 and len(set(polls)) == 1
    assert not (tmp_path / "brain" / "login.json").exists()
