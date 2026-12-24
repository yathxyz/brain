"""Faults found in the HTTP server, its MCP face and CalDAV. Each test fails until its fault is repaired."""

import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import pytest

from conftest import secret


def connection(api):
    address = urlsplit(api.url)
    return socket.create_connection((address.hostname, address.port), timeout=10)


def request_text(method, path, token="owner", *headers):
    lines = [f"{method} {path} HTTP/1.1", "Host: brain", "Authorization: Bearer " + secret(token), *headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def tool(api, name, arguments):
    return api("POST", "/mcp", body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": name, "arguments": arguments}})


@pytest.mark.parametrize("face", ["http", "mcp", "task"])
def test_deleted_as_text_deletes_nothing(api, face):
    """A chatbot that changes a title and sends deleted as the text "false" finds the record deleted."""
    path = "/v1/tasks" if face == "task" else "/v1/nodes"
    kind = {} if face == "task" else {"kind": "note"}
    record = api.ok("POST", path, body={"title": "water the ferns", **kind})
    change = {"title": "water the ferns twice", "deleted": "false", "expect_revision": record["revision"]}
    if face == "mcp":
        tool(api, "brain_edit", {"id": record["id"], **change})
    else:
        api("PATCH", f"{path}/{record['id']}", body=change)
    assert api.ok("GET", f"/v1/nodes/{record['id']}")["deleted_at"] is None


def test_force_as_text_forces_nothing(api):
    """A chatbot that sends force as the text "false" stores the near-duplicate memory it asked brain to refuse."""
    title = "The greenhouse key hangs behind the blue door"
    api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": title})
    assert api("POST", "/v1/nodes", body={"kind": "memory", "title": title}).status == 409
    assert api("POST", "/v1/nodes", body={"kind": "memory", "title": title, "force": "false"}).status in (400, 409)


def test_a_task_list_is_served_with_its_dates_of_change(api, monkeypatch):
    """A calendar app that asks for all properties, or for getlastmodified, gets an error and shows no tasks at all
    when the database keeps local time."""
    monkeypatch.setenv("PGTZ", "Europe/Dublin")  # as a database set to the machine's time zone
    api.ok("POST", "/v1/tasks", body={"title": "repot the lemon tree"})
    assert api("PROPFIND", "/dav/tasks/", headers={"Depth": "1"}).status == 207


@pytest.mark.parametrize("path, status", [("/dav/tasks/no-such-task.ics", 404), ("/dav/tasks/", 405)])
def test_a_refused_head_has_no_body(api, path, status):
    """A calendar app that asks HEAD for a task that is gone reads the refusal's text as the start of its next answer."""
    with connection(api) as conn:
        conn.sendall(request_text("HEAD", path) + request_text("GET", "/v1/health", "owner", "Connection: close"))
        answers = b"".join(iter(lambda: conn.recv(65536), b""))
    first, _, rest = answers.partition(b"\r\n\r\n")
    assert first.startswith(b"HTTP/1.1 %d " % status)
    assert rest.startswith(b"HTTP/1.1 200 "), rest[:60]


def test_clients_that_stopped_waiting_leave_room_for_others(api):
    """After a client has asked for changes and hung up some fifty times within a minute, brain answers others 500."""
    cursor = api.ok("GET", "/v1/changes?after=now")["cursor"]
    try:
        for _ in range(60):
            with connection(api) as conn:
                conn.sendall(request_text("GET", f"/v1/changes?wait=50&after={cursor}", "reader"))
                time.sleep(0.02)
        time.sleep(1)
        with ThreadPoolExecutor(6) as pool:
            answers = list(pool.map(lambda _: api("GET", "/v1/changes?wait=1&after=" + cursor).status, range(6)))
        assert answers == [200] * 6
    finally:  # a write ends every wait
        for _ in range(50):
            if api("POST", "/v1/tasks", body={"title": "wake the waiting"}).status == 200:
                break
            time.sleep(1)


def test_the_secret_check_does_not_stop_the_server(api):
    """While brain checks one odd text of 160 kB for secrets, nobody else gets an answer for seconds; at 2 MB,
    by the same growth, for a quarter of an hour."""
    post = threading.Thread(target=api, args=("POST", "/v1/nodes"),
                            kwargs={"body": {"kind": "note", "title": "odd", "body": "-eyJ" * 40_000}})
    post.start()
    slowest = 0
    try:
        while post.is_alive():
            started = time.monotonic()  # the pause counts too: this thread shares the server's interpreter
            time.sleep(0.05)
            assert api("GET", "/v1/health").status == 200
            slowest = max(slowest, time.monotonic() - started)
    finally:
        post.join()
    assert slowest < 1


def test_a_task_named_often_is_sent_once(api):
    """One request of 40 kB that names one long task 500 times is answered with 50 MB, made in memory."""
    task = api.ok("POST", "/v1/tasks", body={"title": "long", "body": "y" * 100_000})
    href = f"<d:href>/dav/tasks/{task['id']}.ics</d:href>"
    answer = api("REPORT", "/dav/tasks/", raw=(
        '<c:calendar-multiget xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><c:calendar-data/></d:prop>'
        + href * 500 + "</c:calendar-multiget>").encode())
    assert answer.status == 207
    assert len(answer.body) < 1_000_000


@pytest.mark.parametrize("name, arguments", [
    ("brain_wake", {"lines": None}),
    ("brain_wake", {"project": 7}),
    ("brain_search", {"query": "ferns", "limit": [5]}),
    ("brain_add", {"kind": "note", "title": "ferns", "identifiers": True}),
    ("brain_add", {"kind": "note", "title": "half an emoji \ud83c"}),
])
def test_a_wrong_argument_is_a_tool_error(api, name, arguments):
    """A chatbot that sends null, a wrong type or half an emoji gets a failed connection, not a reason it can act on."""
    answer = tool(api, name, arguments)
    assert answer.status == 200, answer.body
    assert "result" in answer.json()


def test_json_nested_too_deep_is_the_callers_mistake(api):
    """A program that sends JSON nested too deep is told that brain broke, not that its request is bad."""
    assert api("POST", "/v1/tasks", raw=b'{"title": ' + b"[" * 100_000).status == 400


def test_a_request_too_large_is_told_so(api):
    """Who sends a page over 20 MiB sees a broken connection, not the 413 with the limit that docs/API.md promises."""
    sent = urllib.request.Request(api.url + "/v1/nodes", data=b"x" * (25 << 20), method="POST",
                                  headers={"Authorization": "Bearer " + secret("owner")})
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(sent, timeout=20)
    assert refused.value.code == 413
