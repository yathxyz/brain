"""Access tokens are opaque to brain: only the loopback provider decides their claims."""

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

import brain_server
from conftest import HIDING, request, serving

EPOCH = 2_000_000_000
CLIENT = {"scope": "brain", "users": ["alice@example.test"], "actor": {"kind": "person", "name": "Phone user"},
          "clearance": ["prv"], "trust": "agent"}


def fake_jwt(label):
    parts = (b'{"alg":"RS256"}', json.dumps({"jti": label}).encode(), b"not a real signature")
    return ".".join(base64.urlsafe_b64encode(part).decode().rstrip("=") for part in parts)


ACCESS = fake_jwt("access")
STATIC = fake_jwt("static")  # Even a JWT-shaped static credential must not be sent to the provider.


class Introspection(BaseHTTPRequestHandler):
    def do_POST(self):
        fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if (self.path != "/introspect" or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or self.headers.get("Authorization") or len(fields.get("token", [])) != 1):
            return self.send_error(400)
        self.server.calls.extend(fields["token"])
        reply = self.server.reply
        if callable(reply):
            reply = reply()
        data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def provider():
    # Reserve the port without listening, so a connection refusal and subsequent
    # recovery can be exercised at the same endpoint without a port-allocation race.
    with ThreadingHTTPServer(("127.0.0.1", 0), Introspection, bind_and_activate=False) as server:
        server.server_bind()
        server.calls = []
        server.status = 200
        server.reply = {"active": True, "client_id": "phone", "scope": "openid brain profile",
                        "username": "alice@example.test", "exp": EPOCH + 900}
        yield server


@pytest.fixture
def online(provider):
    provider.server_activate()
    with serving(provider):
        yield provider


@pytest.fixture
def config(service_config, provider, tmp_path):
    file = tmp_path / "jwt-shaped.token"
    file.write_text(STATIC)
    static = {**service_config["tokens"]["owner"], "file": str(file)}
    return {**service_config, "tokens": {"static": static}, "oidc": {
        "introspectionUrl": f"http://127.0.0.1:{provider.server_port}/introspect",
        "clients": {"phone": CLIENT.copy()}, "edgeHeader": "X-Brain-Edge"}}


@pytest.fixture
def clock():
    return SimpleNamespace(elapsed=0)


@pytest.fixture
def oidc(config, clock):
    with brain_server.make_server(config) as server:
        server.oidc.clock = lambda: clock.elapsed
        server.oidc.wall_clock = lambda: EPOCH + clock.elapsed
        with serving(server) as url:
            yield url


def whoami(url, token=ACCESS, *, basic=False, edge=False):
    auth = "Basic " + base64.b64encode(f"anyone:{token}".encode()).decode() if basic else "Bearer " + token
    headers = {"Authorization": auth}
    if edge:
        headers["X-Brain-Edge"] = ""  # Presence alone marks the edge.
    return request(url, "GET", "/v1/whoami", token=None, headers=headers)


def unknown(reply):
    assert (reply.status, reply.json()) == (401, {"error": "unknown token"})


def test_provider_maps_a_client_to_its_configured_actor(oidc, online):
    # Startup created the actor; it isn't derived from the first sign-in's claims.
    actor = request(oidc, "GET", "/v1/resolve?scheme=brain-actor&value=Phone+user", token=None,
                    headers={"Authorization": f"Bearer {STATIC}"})
    assert actor.status == 200
    for edge in (True, False):
        reply = whoami(oidc, edge=edge)
        assert reply.status == 200, reply.body
        assert reply.json() == {"token": "oidc:phone", "actor": actor.json()["id"], "actor_name": "Phone user",
                                "clearance": ["prv"], "trust": "agent", "hiding": {"prv": HIDING["prv"]}}
    assert online.calls == [ACCESS]


@pytest.mark.parametrize("field,value", [
    ("active", False), ("active", 1), ("client_id", "phone-other"), ("scope", "openid brain-extra"),
    ("username", "mallory@example.test"), ("username", None), ("exp", EPOCH), ("exp", None),
])
def test_provider_claims_fail_closed(oidc, online, field, value):
    if value is None:
        del online.reply[field]
    else:
        online.reply[field] = value
    unknown(whoami(oidc))
    assert online.calls == [ACCESS]


@pytest.mark.parametrize("kind,status", [("Access_Token", 200), ("bEARER", 200), ("refresh_token", 401),
                                         ("id_token", 401), ("", 401), (None, 401), ([], 401)])
def test_optional_token_type(oidc, online, kind, status):
    online.reply["token_type"] = kind
    assert whoami(oidc).status == status


def test_introspection_ignores_environment_proxy(online, monkeypatch):
    endpoint = f"http://127.0.0.1:{online.server_port}"
    # The provider itself rejects proxy requests (an absolute request target).
    monkeypatch.setenv("http_proxy", endpoint)
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.delenv("NO_PROXY", raising=False)
    policy = brain_server.Oidc({"introspectionUrl": endpoint + "/introspect"},
                               {"phone": ("brain", CLIENT["users"], "accepted")})
    policy.wall_clock = lambda: EPOCH
    assert policy.authenticate(ACCESS, b"digest") == "accepted"
    assert online.calls == [ACCESS]


def test_revocation_and_negative_decisions_are_rechecked(oidc, online, clock):
    for seconds, active, status, calls in [(0, True, 200, 1), (59, False, 200, 1), (60, False, 401, 2),
                                           (119, True, 401, 2), (120, True, 200, 3)]:
        clock.elapsed = seconds
        online.reply["active"] = active
        assert whoami(oidc).status == status, seconds
        assert online.calls == [ACCESS] * calls


def test_exp_shortens_a_positive_cache_entry(oidc, online, clock):
    online.reply["exp"] = EPOCH + 7
    assert whoami(oidc).status == 200
    clock.elapsed = 6
    assert whoami(oidc).status == 200 and online.calls == [ACCESS]
    clock.elapsed = 7
    unknown(whoami(oidc))


@pytest.mark.parametrize("active,status", [(True, 200), (False, 401)])
def test_late_answer_cannot_replace_newer_decision(oidc, online, clock, active, status):
    first, release = Event(), Event()
    valid = online.reply

    def overlap():
        if first.is_set():
            return {**valid, "active": active}
        first.set()
        assert release.wait(timeout=5)
        return {**valid, "active": not active}

    online.reply = overlap
    with ThreadPoolExecutor(max_workers=1) as threads:
        slow = threads.submit(whoami, oidc)
        try:
            assert first.wait(timeout=5)
            clock.elapsed += 1
            assert whoami(oidc).status == status
        finally:
            release.set()
        assert slow.result(timeout=5).status == status
    assert whoami(oidc).status == status
    assert online.calls == [ACCESS, ACCESS]


def test_accepted_answer_arriving_too_late_is_uncached_503(oidc, online, clock):
    valid = online.reply

    def late():
        clock.elapsed += 61
        return valid

    online.reply = late
    assert whoami(oidc).status == 503
    online.reply = valid
    assert whoami(oidc).status == 200 and online.calls == [ACCESS, ACCESS]


def test_introspection_response_size_limit(oidc, online):
    exact = json.dumps(online.reply).encode().ljust(64 * 1024, b" ")
    online.reply = exact + b" "
    assert whoami(oidc).status == 503
    online.reply = exact
    assert whoami(oidc).status == 200 and online.calls == [ACCESS, ACCESS]


def test_offline_provider_returns_uncached_503(oidc, provider):
    assert whoami(oidc).status == 503
    provider.server_activate()
    with serving(provider):
        assert whoami(oidc).status == 200
    assert provider.calls == [ACCESS]


def test_upstream_errors_are_not_negative_decisions(oidc, online):
    valid = online.reply
    # Also a provider that refuses brain itself (401, 403): that says nothing of the caller's token.
    for status in (401, 403, 500, 503):
        online.status = status
        assert whoami(oidc).status == 503
    online.status, online.reply = 200, b"not JSON"
    assert whoami(oidc).status == 503
    online.reply = valid
    assert whoami(oidc).status == 200
    assert online.calls == [ACCESS] * 6


def test_only_jwt_shaped_bearers_can_use_introspection(oidc, online):
    for token in ("opaque", "x.y.", "x.y.z.extra", "x.y.!", "x.y.z="):
        unknown(whoami(oidc, token))
    unknown(whoami(oidc, basic=True))
    assert online.calls == []
    assert whoami(oidc).status == 200
    unknown(whoami(oidc, basic=True))  # Not even a positive cache entry admits Basic.
    assert online.calls == [ACCESS]


def test_static_tokens_stay_private(oidc, online):
    for basic in (False, True):
        assert whoami(oidc, STATIC, basic=basic).json()["token"] == "static"
        unknown(whoami(oidc, STATIC, basic=basic, edge=True))
    assert online.calls == []


def test_absent_oidc_preserves_static_auth(service):
    for basic in (False, True):
        reply = request(service, "GET", "/v1/whoami", headers={"X-Brain-Edge": "public"}, basic=basic)
        assert reply.json()["token"] == "owner"
        unknown(whoami(service, basic=basic))


@pytest.mark.parametrize("field,value", [("introspectionUrl", "http://localhost.example.test/introspect"),
                                         ("users", []), ("users", None)])
def test_bad_oidc_config_fails_at_startup(config, field, value):
    if field == "introspectionUrl":
        config["oidc"][field] = value
    elif value is None:
        del config["oidc"]["clients"]["phone"][field]
    else:
        config["oidc"]["clients"]["phone"][field] = value
    with pytest.raises(SystemExit), brain_server.make_server(config):
        pytest.fail("accepted invalid OIDC configuration")
