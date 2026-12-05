"""The HTTP sign-in handoff does not need a database, provider or bearer token."""

import base64
import hashlib
import html
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Barrier
from urllib.parse import urlencode, urlsplit

import pytest

import brain_server
from conftest import request, serving


def state(n):
    return base64.urlsafe_b64encode(bytes([n]) * 32).decode().rstrip("=")


STATE = state(81)
CODE = """ opaque'+"/<code>&amp;=+? """
PENDING = {"status": "pending"}
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture
def start(monkeypatch):
    # Only normal server startup reads the DB to load the caller map. Once
    # started, none of these requests may open a connection (or check a token).
    def callers(cfg):
        return {}, brain_server.Oidc(cfg["oidc"], {}) if "oidc" in cfg else None

    monkeypatch.setattr(brain_server, "load_callers", callers)
    monkeypatch.setattr(brain_server, "connect", lambda *_: pytest.fail("relay opened DB connection"))
    monkeypatch.setattr(brain_server.Handler, "caller", lambda *_: pytest.fail("relay checked authorization"))
    monkeypatch.setattr(brain_server, "LISTEN_DATABASE", {})

    @contextmanager
    def run(oidc=True):
        config = {"listen": {"address": "127.0.0.1", "port": 0}, "database": "unused", "hiding": {}}
        if oidc:
            config["oidc"] = {"introspectionUrl": "http://127.0.0.1:1/introspect"}
        with brain_server.make_server(config) as server, serving(server) as url:
            yield server.signin, url

    return run


@pytest.fixture
def online(start):
    with start() as result:
        yield result


def callback(url, **fields):
    return request(url, "GET", "/signin/callback?" + urlencode(fields), token=None)


def post(url, route, **fields):
    return request(url, "POST", f"/signin/{route}", token=None, raw=urlencode(fields).encode(), headers=FORM)


def protected(response):
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    directives = {s.strip() for s in response.headers["Content-Security-Policy"].split(";")}
    assert directives == {"default-src 'none'", "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'"}


def test_callback_is_only_a_comparison_until_confirmed(online, capfd):
    relay, url = online
    page = callback(url, code=CODE, state=STATE)
    protected(page)
    assert page.status == 200 and page.headers.get_content_type() == "text/html"
    short = base64.b32encode(hashlib.sha256(STATE.encode()).digest()).decode()[:6]
    assert (short[:3] + "-" + short[3:]).encode() in page.body
    assert b"your own terminal" in page.body and b"Confirm" in page.body
    assert b'<form method="post" action="confirm">' in page.body  # preserves a public URL prefix
    assert f'name="code" value="{html.escape(CODE, quote=True)}"'.encode() in page.body
    assert b"script" not in page.body and b"src=" not in page.body
    assert post(url, "poll", state=STATE).json() == PENDING
    assert not relay.entries

    confirmed = post(url, "confirm", code=CODE, state=STATE)
    protected(confirmed)
    assert confirmed.status == 200 and b"return to the terminal" in confirmed.body
    assert list(relay.entries) == [hashlib.sha256(STATE.encode()).digest()]
    assert post(url, "poll", state=state(82)).json() == PENDING
    received = post(url, "poll", state=STATE)
    protected(received)
    assert received.status == 200 and received.json() == {"code": CODE}
    assert post(url, "confirm", code=CODE, state=STATE).status == 400  # browser reload after collection
    assert post(url, "poll", state=STATE).json() == PENDING
    out, err = capfd.readouterr()
    assert all(value not in out + err for value in (CODE, STATE, state(82)))


def test_ttl_starts_at_confirm_and_duplicate_never_renews_it(online):
    relay, url = online
    now = 0
    relay.clock = lambda: now
    assert callback(url, code=CODE, state=STATE).status == 200
    now = 700
    assert post(url, "confirm", state=STATE, code=CODE).status == 200
    now += 299
    assert post(url, "confirm", state=STATE, code="replacement").status == 400
    assert post(url, "confirm", state=state(1), code="later").status == 200
    now += 1
    assert post(url, "poll", state=STATE).json() == PENDING
    assert post(url, "poll", state=state(1)).json() == {"code": "later"}


def test_capacity_protects_uncollected_codes_and_tombstones(online):
    relay, url = online
    relay.limit = 2
    now = 0
    relay.clock = lambda: now
    assert post(url, "confirm", state=state(1), code="first").status == 200
    assert post(url, "confirm", state=state(2), code="second").status == 200
    assert post(url, "poll", state=state(1)).json() == {"code": "first"}
    assert post(url, "confirm", state=state(3), code="third").status == 503
    assert post(url, "confirm", state=state(1), code="replay").status == 400
    assert post(url, "poll", state=state(1)).json() == PENDING
    assert post(url, "poll", state=state(2)).json() == {"code": "second"}
    now = 300
    assert post(url, "confirm", state=state(3), code="third").status == 200


def test_racing_confirms_and_polls_release_only_the_first_confirmation(online):
    _, url = online
    start = Barrier(4)

    def confirm(n):
        start.wait(timeout=3)
        return post(url, "confirm", state=STATE, code=str(n)).status

    def poll(_):
        start.wait(timeout=3)
        return post(url, "poll", state=STATE).json()

    with ThreadPoolExecutor(max_workers=4) as threads:
        statuses = list(threads.map(confirm, range(4)))
        assert sorted(statuses) == [200, 400, 400, 400]
        results = list(threads.map(poll, range(4)))
    assert results.count({"code": str(statuses.index(200))}) == 1 and results.count(PENDING) == 3


def test_absent_without_oidc_even_for_malformed_input(start):
    with start(oidc=False) as (_, url):
        for response in (callback(url, code=CODE), post(url, "confirm", garbage=""), post(url, "poll", garbage="")):
            assert response.status == 404
            protected(response)


def test_provider_error_is_not_an_authorization_or_an_echo(online, capfd):
    relay, url = online
    description = "private provider message"
    for fields in ({"error": "access_denied"}, {"error": "access_denied", "state": STATE,
                                               "error_description": description, "error_uri": "https://example.test/why"}):
        failed = callback(url, **fields)
        protected(failed)
        assert failed.status == 400 and b"Sign-in failed" in failed.body
        assert b"form" not in failed.body and b"href" not in failed.body
        assert all(value.encode() not in failed.body for value in (description, STATE, "access_denied"))
    assert not relay.entries
    out, err = capfd.readouterr()
    assert all(value not in out + err for value in (description, STATE, "access_denied"))


def test_bad_states_codes_and_fields_are_never_stored(online, capfd):
    relay, url = online
    for bad_state in ("", STATE[:-1], STATE + "=", "%" + STATE[1:], STATE[:-1] + "B"):
        assert callback(url, state=bad_state, code=CODE).status == 400
        assert post(url, "confirm", state=bad_state, code=CODE).status == 400
        assert post(url, "poll", state=bad_state).status == 400
    for bad_code in ("", "bad-input\n", "a\x00", "a\x1f", "a\x7f", "é", "a" * 2049):
        assert callback(url, state=STATE, code=bad_code).status == 400
        assert post(url, "confirm", state=STATE, code=bad_code).status == 400
    for fields in ({"state": STATE}, {"code": CODE}, {"state": STATE, "code": CODE, "error": "denied"}):
        assert callback(url, **fields).status == 400
        assert post(url, "confirm", **fields).status == 400
    assert post(url, "confirm", state=STATE, code=CODE, unexpected="oops").status == 400
    assert post(url, "poll", state=STATE, code=CODE).status == 400
    assert not relay.entries
    out, err = capfd.readouterr()
    assert all(value not in out + err for value in (STATE, CODE, "bad-input"))
    longest = "?" * 2048
    assert callback(url, state=STATE, code=longest).status == 200
    assert post(url, "confirm", state=STATE, code=longest).status == 200
    assert post(url, "poll", state=STATE).json() == {"code": longest}


def test_callback_ignores_repeated_extensions_only_within_wire_limit(online):
    _, url = online
    form = urlencode({"code": CODE, "state": STATE})
    fields = (form + "&iss=https%3A%2F%2Fissuer.example" + "&extension=private" * 5 + "&other=").ljust(8192, "x")
    response = request(url, "GET", "/signin/callback?" + fields, token=None)
    assert response.status == 200 and b"issuer.example" not in response.body and b"private" not in response.body
    assert request(url, "GET", "/signin/callback?" + fields + "x", token=None).status == 400
    assert request(url, "POST", "/signin/confirm", raw=fields.encode(), token=None, headers=FORM).status == 400


def test_bounds_and_malformed_wire_forms(online):
    _, url = online
    form = urlencode({"code": CODE, "state": STATE})
    for malformed in (form + "&code=twice", form + "&state=" + STATE, form + "&", form + "&x",
                      form + "%FF", form + "%foo", "x=" + "a" * 8192):
        get = request(url, "GET", "/signin/callback?" + malformed, token=None)
        put = request(url, "POST", "/signin/confirm", raw=malformed.encode(), token=None, headers=FORM)
        for response in (get, put):
            assert response.status == 400
            protected(response)
    assert request(url, "GET", "/signin/callback?" + form, raw=b"x", token=None).status == 400
    assert request(url, "POST", "/signin/confirm?" + form, raw=form.encode(), token=None, headers=FORM).status == 400
    assert request(url, "POST", "/signin/poll", body={"state": STATE}, token=None).status == 400
    assert request(url, "POST", "/signin/poll", raw=b"\xff", token=None, headers=FORM).status == 400

    # Bad framing must be rejected before attempting to read the claimed body.
    for headers in ([('Content-Length', '9999')], [('Content-Length', '-1')], [('Transfer-Encoding', 'chunked')],
                    [('Content-Length', '50'), ('Content-Length', '2')], []):
        conn = HTTPConnection("127.0.0.1", urlsplit(url).port, timeout=3)
        try:
            conn.putrequest("POST", "/signin/poll")
            conn.putheader("Content-Type", FORM["Content-Type"])
            for k, v in headers:
                conn.putheader(k, v)
            conn.endheaders()
            response = conn.getresponse()
            assert response.status == 400 and response.headers["Connection"] == "close"
        finally:
            conn.close()


def test_wrong_method_cannot_confirm_or_collect(online):
    _, url = online
    fields = urlencode({"code": CODE, "state": STATE})
    for path in ("/signin/confirm?" + fields, "/signin/poll?" + urlencode({"state": STATE})):
        response = request(url, "GET", path, token=None)
        assert response.status == 405
        protected(response)
    assert post(url, "callback", code=CODE, state=STATE).status == 405
    assert post(url, "poll", state=STATE).json() == PENDING
