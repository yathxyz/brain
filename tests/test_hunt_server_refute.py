"""What the first hunt over the server missed beside its finds, and what a repair of those finds must not break.
The tests under "Faults" fail until they are repaired; those under "Guards" pass today and must go on passing."""

import threading
import time
import urllib.error
import urllib.request

import pytest

from brain_secrets import SECRETS
from conftest import secret
from test_hunt_server import connection, request_text, tool

TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJub2JvZHkifQ.c2lnbmF0dXJlLW9mLW5vYm9keQ"
CALDAV = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'


# --- Faults -------------------------------------------------------------------

def test_null_for_a_field_left_out_wipes_no_text(api):
    """A chatbot that corrects a title and sends null for the body it leaves alone finds the note's text gone."""
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "fern", "body": "Water with rain."})
    tool(api, "brain_edit", {"id": note["id"], "expect_revision": note["revision"], "title": "Ferns", "body": None})
    assert api.ok("GET", f"/v1/nodes/{note['id']}")["body"] == "Water with rain."


def test_null_for_fields_left_out_ends_no_repeating_task(api):
    """A chatbot that marks a weekly task done and sends null for the rest ends the series and drops its notes."""
    task = api.ok("POST", "/v1/tasks", body={"title": "water the ferns", "body": "rain water", "recur": "+1w",
                                             "scheduled": "2026-12-01", "tags": ["plants"]})
    tool(api, "brain_task", {"id": task["id"], "state": "done", "recur": None, "scheduled": None, "body": None,
                             "tags": None})
    now = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert (now["body"], now["tags"], now["props"]["state"], now["props"].get("recur")) == (
        "rain water", ["plants"], "todo", "+1w")


def test_an_identifier_given_as_an_object_is_not_stored_as_nonsense(api):
    """A chatbot that writes an identifier as the HTTP API takes it gets a reference named {'scheme': 'isbn', ...}."""
    answer = tool(api, "brain_add", {"kind": "reference", "title": "On ferns", "identifiers": [
        {"scheme": "isbn", "value": "9780000000002"}]}).json()["result"]
    assert answer["isError"] or "isbn:9780000000002" in answer["content"][0]["text"], answer


@pytest.mark.parametrize("zone", ["GMT", "Etc/UTC"])
def test_a_database_on_gmt_serves_the_dates_of_change(api, monkeypatch, zone):
    """GMT is PostgreSQL's own default, so this fails too where nobody ever set a time zone."""
    monkeypatch.setenv("PGTZ", zone)
    api.ok("POST", "/v1/tasks", body={"title": "repot the lemon tree"})
    assert api("PROPFIND", "/dav/tasks/", headers={"Depth": "1"}).status == 207


def test_a_property_named_often_is_sent_once(api):
    """One request of 10 kB that names one property 500 times is answered with 50 MB, made in memory."""
    task = api.ok("POST", "/v1/tasks", body={"title": "long", "body": "y" * 100_000})
    answer = api("PROPFIND", f"/dav/tasks/{task['id']}.ics", headers={"Depth": "0"}, raw=(
        f"<d:propfind {CALDAV}><d:prop>" + "<c:calendar-data/>" * 500 + "</d:prop></d:propfind>").encode())
    assert answer.status == 207
    assert len(answer.body) < 1_000_000


def test_a_task_named_in_many_spellings_is_sent_once(api):
    """Percent-escapes give one task any number of names: leaving out equal names is not enough."""
    task = api.ok("POST", "/v1/tasks", body={"title": "long", "body": "y" * 100_000})
    names = ("".join(f"%{ord(c):02x}" if i >> at & 1 else c for at, c in enumerate(task["id"])) for i in range(500))
    answer = api("REPORT", "/dav/tasks/", raw=(
        f"<c:calendar-multiget {CALDAV}><d:prop><c:calendar-data/></d:prop>"
        + "".join(f"<d:href>/dav/tasks/{name}.ics</d:href>" for name in names) + "</c:calendar-multiget>").encode())
    assert answer.status == 207
    assert len(answer.body) < 1_000_000


def test_a_page_with_an_unknown_token_is_told_so(api):
    """Who saves a page of over 2 MiB with an expired token sees a broken connection, not that the token is refused."""
    for _ in range(5):  # it depends on timing
        sent = urllib.request.Request(api.url + "/v1/nodes", data=b"x" * (15 << 20), method="POST",
                                      headers={"Authorization": "Bearer nobody"})
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(sent, timeout=20)
        assert refused.value.code == 401


def test_props_nested_too_deep_are_the_callers_mistake(api):
    """The database's own limit on depth is told as brain's failure too."""
    raw = b'{"kind": "note", "title": "deep", "props": {"a": ' + b"[" * 30_000 + b"]" * 30_000 + b"}}"
    assert api("POST", "/v1/nodes", raw=raw).status == 400


# --- Guards -------------------------------------------------------------------

@pytest.mark.parametrize("name, arguments", [
    ("brain_search", {"query": "ferns", "limit": "5"}),
    ("brain_search", {"query": "ferns", "limit": 5.0}),
    ("brain_search", {"query": "ferns", "limit": 500}),
    ("brain_wake", {"lines": "10", "project": None}),
    ("brain_tasks", {"days": "7"}),
    ("brain_changes", {"limit": "3", "after": 0}),
    ("brain_due", {"limit": "3", "decks": None}),
    ("brain_add", {"kind": "note", "title": "ferns", "tags": "plants, green"}),
    ("brain_task", {"title": "ferns", "tags": "plants green", "due": None, "priority": ""}),
])
def test_calls_outside_the_schema_that_work_today_go_on(api, name, arguments):
    """The tools take a number as text, a list of tags as one text and more than a limit's maximum."""
    result = tool(api, name, arguments).json()["result"]
    assert not result["isError"], result


@pytest.mark.parametrize("before", ["", "-", "--jwt-", "session-", "=", "'", '"', "Bearer ", "token=", ":", "/", "("])
def test_a_token_is_found_wherever_it_is_pasted(before):
    assert SECRETS.search(before + TOKEN)


def test_null_for_tags_is_not_taken_as_left_out(api):
    """Tags left out of an item's part are copied from its parent; null is refused, so nobody takes one for the other."""
    parent = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "ferns", "tags": ["prv"]})
    result = tool(api, "brain_add", {"kind": "file", "title": "fern.jpg", "tags": None,
                                     "links": [{"type": "attached", "to": parent["id"]}]}).json()["result"]
    assert result["isError"] and "tags" in result["content"][0]["text"]


@pytest.mark.parametrize("token, status", [("owner", 413), ("nobody", 401)])
def test_a_refusal_does_not_wait_for_the_body(api, token, status):
    """A client that waits for leave to send (Expect: 100-continue) gets its answer before it has sent anything."""
    bearer = secret("owner") if token == "owner" else token
    with connection(api) as conn:
        conn.sendall((f"POST /v1/nodes HTTP/1.1\r\nHost: brain\r\nAuthorization: Bearer {bearer}\r\n"
                      f"Content-Length: {(30 if status == 413 else 15) << 20}\r\n\r\n").encode())
        conn.settimeout(5)
        assert conn.recv(65536).startswith(b"HTTP/1.1 %d " % status)


def test_a_wait_is_as_long_as_asked_however_many_wait(api):
    """`brain changes --follow` asks again at once: a wait cut short makes it ask without a pause."""
    cursor = api.ok("GET", "/v1/changes?after=now")["cursor"]
    waiting = [connection(api) for _ in range(20)]
    try:
        for conn in waiting:
            conn.sendall(request_text("GET", f"/v1/changes?wait=4&after={cursor}", "reader"))
        time.sleep(0.5)
        began = time.monotonic()
        assert api.ok("GET", f"/v1/changes?wait=2&after={cursor}")["changes"] == []
        assert time.monotonic() - began > 1.5
    finally:
        for conn in waiting:
            conn.close()
        time.sleep(4)


def test_a_waiting_client_is_woken_only_by_what_it_may_see(api):
    """A hidden write ends no wait, and the next open one does."""
    cursor = api.ok("GET", "/v1/changes?after=now", token="agents")["cursor"]
    answers = []
    waiter = threading.Thread(target=lambda: answers.append(
        api.ok("GET", f"/v1/changes?wait=20&after={cursor}", token="agents")))
    waiter.start()
    time.sleep(0.5)
    api.ok("POST", "/v1/tasks", body={"title": "hidden errand", "tags": ["own"]})
    time.sleep(1)
    assert waiter.is_alive() and not answers
    api.ok("POST", "/v1/tasks", body={"title": "open errand"})
    waiter.join(5)
    assert [change["node"]["title"] for change in answers[0]["changes"]] == ["open errand"]
