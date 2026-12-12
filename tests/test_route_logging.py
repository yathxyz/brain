"""Access and exception logs identify handlers, not submitted references."""

from http.client import HTTPConnection
from urllib.parse import quote, urlsplit

import pytest

import brain_server
from conftest import secret


@pytest.mark.parametrize("outcome", ["ok", "missing", "internal", "unmatched", "dav"])
def test_only_the_route_is_logged(api, capfd, monkeypatch, outcome):
    marker = "synthetic-private-log-reference"
    ref = f"https://example.invalid/{marker}/{outcome}"
    path = "/v1/items/" + quote("url:" + ref, safe="")
    route, status = "/v1/items/{ref}", 404
    if outcome == "ok":
        api.ok("POST", "/v1/nodes", body={"kind": "note", "identifiers": [{"scheme": "url", "value": ref}]})
        status = 200
    elif outcome == "internal":
        def unavailable(*args):
            raise RuntimeError(f"cannot open synthetic record {ref}")
        monkeypatch.setattr(brain_server, "find_node", unavailable)
        status = 500
    elif outcome == "unmatched":
        path, route = "/v1/unknown/" + marker, "<unmatched>"
    elif outcome == "dav":
        path, route = f"/dav/tasks/{marker}.ics", "/dav/tasks/{ref}"
    capfd.readouterr()
    address = urlsplit(api.url)
    conn = HTTPConnection(address.hostname, address.port, timeout=5)
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + secret("owner")})
        response = conn.getresponse()
        assert response.status == status
        response.read()
        # The next response on the same connection follows the first request's finally block.
        conn.request("GET", "/v1/health")
        conn.getresponse().read()
    finally:
        conn.close()
    out, err = capfd.readouterr()
    assert marker not in out + err
    assert f"GET {route} {status} " in out
    if outcome == "internal":
        assert route in err and "RuntimeError" in err
