"""Tasks: time IDs, checked props, repeats, merges, the agenda and the feed."""

import hashlib
import http.client
import json
import socket
import struct
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import brain_format
import brain_tasks
import pytest
from conftest import HIDING, secret


def add(api, title, **fields):
    return api.ok("POST", "/v1/tasks", body={"title": title, **fields})


def test_task_ids_are_resolvable_and_used_in_search(api):
    task = add(api, "Find by time ID")
    ref = f"task:{task['number']}"
    created = datetime.fromisoformat(task["created_at"]).replace(microsecond=0)
    assert datetime.strptime(task["number"], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc) >= created
    node = api.ok("GET", f"/v1/nodes/{ref}")
    assert (node["id"], node["number"]) == (task["id"], task["number"])
    hit, = api.ok("GET", f"/v1/search?q={ref}")["results"]
    assert (hit["id"], hit["number"]) == (task["id"], task["number"])
    assert api.ok("GET", f"/v1/tasks?q={ref}")["tasks"] == [task]


@pytest.mark.parametrize("value", ["999", "20261201-151207"])
def test_task_identifiers_are_service_owned(api, value):
    refused = api("POST", "/v1/nodes", body={"kind": "note", "title": "x",
                                             "identifiers": [{"scheme": "task", "value": value}]})
    assert refused.status == 400 and "assigned by brain" in refused.json()["error"]


@pytest.mark.parametrize("route,extra", [("tasks", {}), ("nodes", {"kind": "task"})])
def test_single_task_create_refuses_an_empty_client_id(api, route, extra):
    response = api("POST", f"/v1/{route}", body={**extra, "title": "Not an idempotent create", "client_id": ""})
    assert response.status == 400 and "client_id" in response.json()["error"]


def test_generic_writes_get_task_ids_and_checks(api):
    node = api.ok("POST", "/v1/nodes", body={"kind": "task", "title": "via nodes", "tags": ["prv"],
                                             "props": {"state": "next"}})
    assert api.ok("GET", f"/v1/nodes/{node['id']}")["identifiers"][0]["scheme"] == "task"
    bad = api("POST", "/v1/nodes", body={"kind": "task", "title": "bad", "tags": ["prv"],
                                         "props": {"state": "TODO"}})
    assert bad.status == 400 and "state must be" in bad.json()["error"]


def test_generic_writes_follow_task_rules(api):
    node = api.ok("POST", "/v1/nodes", body={"kind": "task", "title": "closed at birth", "tags": ["prv"],
                                             "props": {"state": "done"}})
    assert node["props"]["closed"].endswith("Z") and node["number"]
    task = add(api, "edit me", due="2026-01-31", recur="+1m")
    moved = api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"state": "done", "note": "x"},
                                                              "body": "- [X] new item"})
    assert moved["props"]["state"] == "todo" and moved["props"]["due"] == "2026-02-28"
    assert moved["props"]["note"] == "x"
    assert moved["body"] == "- [ ] new item"
    whole = api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"props": {**moved["props"], "recur": None,
                                                                       "state": "done", "note": None}})
    assert whole["props"]["closed"].endswith("Z") and "note" not in whole["props"] and "recur" not in whole["props"]
    stamped = api("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"closed": "2020-01-01T00:00:00Z"}})
    assert stamped.status == 400 and "closed is brain's" in stamped.json()["error"]
    kind = api("PATCH", f"/v1/nodes/{task['id']}", body={"kind": "note"})
    assert kind.status == 400 and "become or stop being a task" in kind.json()["error"]
    titled = api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"title": "edited", "expect_revision":
                                                              whole["revision"]})
    assert titled["title"] == "edited" and titled["props"]["state"] == "done"


def test_client_id_makes_create_idempotent(api):
    first = add(api, "from the phone", client_id="phone-123")
    again = add(api, "from the phone", client_id="phone-123")
    assert again["id"] == first["id"] and again["existing"]


def test_hidden_client_key_conflict_names_only_the_submitted_id(api):
    key = "opaque:phone-retry"
    private = add(api, "Private original task", tags=["own"], client_id=key)
    fields = {"title": "Public task", "client_id": key}
    assert api("GET", f"/v1/nodes/client:{key}", token="laptop").status == 404
    refused = api("POST", "/v1/tasks", token="laptop", body=fields)
    assert (refused.status, refused.json()) == (409, {"error": f"identifier already exists: client:{key}"})
    retry = add(api, "Private original task", tags=["own"], client_id=key)
    assert retry["existing"] and retry["id"] == private["id"]


@pytest.mark.parametrize("title", ["", "  "])
def test_single_create_accepts_blank_title(api, title):
    assert add(api, title)["title"] == title


TASK_BATCH = "/v1/tasks/batch"


def test_task_batch_derived_id_cannot_be_claimed_explicitly(api):
    prefix = "derived:collision"
    key = prefix + ":" + hashlib.sha256(b'{"priority":"A","title":"Derived task"}').hexdigest()
    explicit = {"title": "Unrelated task", "client_id": key}
    claimed = [api("POST", "/v1/tasks", body=explicit),
               api("POST", "/v1/nodes", body={"kind": "task", **explicit})]

    batch = {"client_id": prefix, "operations": [{"op": "add", "title": "Derived task", "priority": "A", "line": 4}]}
    created, = api.ok("POST", TASK_BATCH, body=batch)["results"]
    assert (created["status"], created["title"]) == ("created", "Derived task")
    for refused in claimed:
        assert refused.status == 400 and "client_id" in refused.json()["error"]
    node = api.ok("GET", f"/v1/nodes/client:{key}")
    assert [i["value"] for i in node["identifiers"] if i["scheme"] == "task"] == [created["number"]]

    batch["operations"] = [{"priority": "A", "title": "Derived task", "op": "add", "line": 9}]
    replay, = api.ok("POST", TASK_BATCH, body=batch)["results"]
    assert (replay["status"], replay["number"], replay["line"]) == ("existing", created["number"], 9)
    explicit = api("POST", "/v1/tasks", body={"title": "Not a retry", "client_id": key})
    assert explicit.status == 400 and "client_id" in explicit.json()["error"]


@pytest.mark.parametrize("resource,kind", [("nodes", "note"), ("tasks", None)])
def test_explicit_task_batch_id_spelling_is_reserved_in_identifiers(api, resource, kind):
    route = f"/v1/{resource}"
    body = {"title": "No claimed id"}
    if kind:
        body["kind"] = kind
    target = api.ok("POST", route, body=body)
    identifiers = [{"scheme": "client", "value": f"reserved:{resource}:" + "ab" * 32}]
    refused_create = api("POST", route, body={**body, "identifiers": identifiers})
    refused_patch = api("PATCH", f"{route}/{target['id']}", body={"title": "Not changed", "identifiers": identifiers})
    for refused in (refused_create, refused_patch):
        assert refused.status == 400 and "reserved" in refused.json()["error"]


def test_explicit_task_batch_id_spelling_is_reserved_with_batch_line(api):
    target = add(api, "Before rejected batch")
    key = "reserved:batch:" + "ab" * 32
    identifiers = [{"scheme": "client", "value": key}]
    for fields in ({"op": "add", "client_id": key},
                   {"op": "add", "identifiers": identifiers},
                   {"op": "set", "ref": target["id"], "identifiers": identifiers}):
        operation = {"title": "No claimed id", "line": 27, **fields}
        body = {"client_id": "reserved-check", "operations": [operation]}
        refused = api("POST", TASK_BATCH, body=body)
        assert refused.status == 400
        error = refused.json()["error"]
        assert error.startswith("line 27:") and "reserved" in error


@pytest.mark.parametrize("name", ["brain_add", "brain_task_batch"])
def test_explicit_task_batch_id_spelling_is_reserved_on_mcp(api, name):
    key = f"reserved:{name}:" + "ab" * 32
    if name == "brain_add":
        args = {"kind": "note", "title": "No claimed id", "identifiers": [f"client:{key}"]}
    else:
        args = {"operations": [{"op": "add", "line": 31, "title": "No claimed id", "client_id": key}]}
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    result = api.ok("POST", "/mcp", token="agents", body=rpc)["result"]
    assert result["isError"]
    error = result["content"][0]["text"]
    assert "reserved" in error
    if name == "brain_task_batch":
        assert error.startswith("line 31:")


def test_task_batch_reserved_spelling_does_not_change_id_limits(api):
    digest = "ab" * 32
    for key in (":" + digest, "id:" + digest.upper(), "id:" + digest[:-1], "x" * 200):
        task = add(api, "Normal explicit id", client_id=key)
        assert add(api, "Normal explicit id", client_id=key)["id"] == task["id"]

    prefix = "p" * 70 + ":" + digest
    operations = [{"op": "add", "title": "Maximal derived id", "line": 15}]
    created, = api.ok("POST", TASK_BATCH, body={"client_id": prefix, "operations": operations})["results"]
    assert created["status"] == "created"
    refused = api("POST", TASK_BATCH, body={"client_id": prefix + "p", "operations": operations})
    assert refused.status == 400 and refused.json()["error"].startswith("line 15:")
    assert "200 characters" in refused.json()["error"]

    # Identifiers can be longer than client_id, and only the client scheme is reserved.
    identifiers = [{"scheme": "client", "value": "p" * 136 + ":" + digest},
                   {"scheme": "external", "value": "id:" + digest}]
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Nonconflicting identifiers",
                                             "identifiers": identifiers})
    assert note["identifiers"] == [{**i, "content_hash": None} for i in identifiers]


def test_task_batch_rolls_back_middle_failure(api):
    ops = [{"op": "add", "title": "First", "client_id": "rolled-back-first"},
           {"op": "set", "ref": "client:rolled-back-first", "due": "not a date", "line": 5},
           {"op": "add", "title": "Last", "client_id": "rolled-back-last"}]
    cursor = api.ok("GET", "/v1/changes?after=now")["cursor"]
    refused = api("POST", TASK_BATCH, body={"operations": ops})
    assert refused.status == 400 and "line 5" in refused.json()["error"] and "date" in refused.json()["error"]
    assert api.ok("GET", f"/v1/changes?after={cursor}")["changes"] == []
    for key in ("rolled-back-first", "rolled-back-last"):
        assert api("GET", "/v1/nodes/client:" + key).status == 404
    after = add(api, "After failed batch")
    changes = api.ok("GET", f"/v1/changes?after={cursor}")["changes"]
    assert [(c["node"]["id"], int(c["cursor"])) for c in changes] == [(after["id"], int(cursor) + 1)]


def test_task_batch_allocates_consecutive_ids_for_same_creation_second(api):
    operations = [{"op": "add", "title": f"Same second {i}", "client_id": f"same-second-{i}"} for i in range(2)]
    first, second = api.ok("POST", TASK_BATCH, body={"operations": operations})["results"]
    a, b = [datetime.strptime(r["number"], "%Y%m%d-%H%M%S") for r in (first, second)]
    assert b - a == timedelta(seconds=1)
    one, two = [api.ok("GET", f"/v1/nodes/client:same-second-{i}") for i in range(2)]
    assert one["created_at"] == two["created_at"]
    assert (one["number"], two["number"]) == (first["number"], second["number"])


def test_task_batch_preview_executes_in_order_without_writing(api):
    anchor = add(api, "Before batch preview", scheduled="2026-12-01")
    cursor = api.ok("GET", "/v1/changes?after=now")["cursor"]
    ops = [{"op": "add", "title": "Preview series", "due": "2026-12-01", "recur": "+1d", "client_id": "preview"},
           {"op": "done", "ref": "client:preview"},
           {"op": "set", "ref": anchor["id"], "scheduled": "2026-12-02"},
           {"op": "set", "ref": anchor["id"], "scheduled": "2026-12-02"}]
    out = api.ok("POST", TASK_BATCH, body={"operations": ops, "dry_run": True})
    assert out["dry_run"] and [r["status"] for r in out["results"]] == ["created", "changed", "changed", "unchanged"]
    assert api("GET", "/v1/nodes/client:preview").status == 404
    assert api("GET", f"/v1/nodes/task:{out['results'][0]['number']}").status == 404
    assert api.ok("GET", "/v1/nodes/" + anchor["id"])["revision"] == anchor["revision"]
    assert api.ok("GET", f"/v1/changes?after={cursor}")["changes"] == []
    committed = api.ok("POST", TASK_BATCH, body={"operations": ops})
    assert not committed["dry_run"] and committed["results"][0]["status"] == "created"
    assert api.ok("GET", "/v1/nodes/client:preview")["props"]["due"] == "2026-12-02"


def test_task_batch_checks_add_shape_before_reusing_id(api):
    anchor = add(api, "Valid create", client_id="batch-retry-shape")
    for fields, reason in [
        ({}, "title"), ({"title": ""}, "title"), ({"title": 8}, "title"),
        ({"title": "Retry", "body": False}, "body"),
        ({"title": "Retry", "due": "not a date"}, "date"),
        ({"title": "Retry", "tags": [8]}, "tags"),
        ({"title": "Retry", "identifiers": [{"value": "abc"}]}, "scheme"),
        ({"title": "Retry", "identifiers": {}}, "identifiers"),
        ({"title": "Retry", "links": {}}, "links"),
        ({"title": "Retry", "links": [{"to": "task:12"}]}, "type"),
    ]:
        ops = [{"op": "set", "ref": anchor["id"], "title": "Should roll back"},
               {"op": "add", "client_id": "batch-retry-shape", **fields}]
        refused = api("POST", TASK_BATCH, body={"operations": ops})
        assert refused.status == 400 and refused.json()["error"].startswith("line 2:") and reason in refused.json()["error"]
        assert api.ok("GET", "/v1/nodes/" + anchor["id"])["revision"] == anchor["revision"]


def test_task_add_replay_checks_link_syntax_without_resolving(api):
    task = add(api, "Check links", client_id="retry-link-shape")
    for route in (TASK_BATCH, "/v1/tasks"):
        def replay(link):
            fields = {"title": "Check links", "client_id": "retry-link-shape", "links": [link]}
            body = {"operations": [{"op": "add", **fields}]} if route == TASK_BATCH else fields
            return api("POST", route, body=body)

        for link, reason in [
            ({"to": "not-a-ref"}, "link end"),
            *[({"from": task["id"], "confidence": v}, "confidence") for v in (True, -0.1, 1.1)],
        ]:
            refused = replay({"type": "links_to", **link})
            assert refused.status == 400 and reason in refused.json()["error"]
        for ref, confidence in [(task["id"], 0), ("DEADBEEF", 1), ("absent:but:valid", 0.5)]:
            out = replay({"type": "links_to", "to": ref, "confidence": confidence}).json()
            if route == TASK_BATCH:
                assert out["results"][0]["status"] == "existing"
            else:
                assert out["existing"] and out["id"] == task["id"]


@pytest.mark.parametrize("client_id", [None, ""])
def test_task_batch_explicit_empty_id_does_not_inherit(api, client_id):
    op = {"op": "add", "title": "Explicit but empty", "client_id": client_id}
    refused = api("POST", TASK_BATCH, body={"client_id": "valid-prefix", "operations": [op]})
    assert refused.status == 400 and "line 1:" in refused.json()["error"] and "client_id" in refused.json()["error"]


@pytest.mark.parametrize("key", ["expect_revision", "base_revision"])
@pytest.mark.parametrize("invalid", [True, None])
def test_task_batch_refuses_noninteger_revisions(api, key, invalid):
    target = add(api, "Batch revisions must be integers")
    if key == "base_revision":
        # Otherwise True compares equal to revision 1 and skips the merge.
        target = api.ok("PATCH", "/v1/tasks/" + target["id"], body={"priority": "B"})
    op = {"op": "set", "ref": target["id"], key: invalid, "priority": "A"}
    refused = api("POST", TASK_BATCH, body={"operations": [op]})
    assert refused.status == 400 and "line 1:" in refused.json()["error"] and key in refused.json()["error"]
    assert api.ok("GET", "/v1/nodes/" + target["id"])["revision"] == target["revision"]


def test_task_batch_limit_precedes_operation_checks(api):
    # Invalid first operation: processing any part of an oversized batch would report a line instead.
    for size, status in [(500, 400), (501, 413)]:
        refused = api("POST", TASK_BATCH, body={"operations": [{}] * size})
        assert refused.status == status
        error = refused.json()["error"]
        if size == 500:
            assert error.startswith("line 1:")
        else:
            assert "500" in error and "line" not in error


def test_task_batch_merge_reports_only_clashing_field_names(api):
    target = add(api, "Shared draft", body="initial body", priority="B")
    api.ok("PATCH", "/v1/tasks/" + target["id"], body={"body": "concurrent body", "priority": "A"})
    op = {"op": "set", "ref": target["id"], "base_revision": target["revision"], "body": "merged body",
          "priority": "C", "scheduled": "2026-12-01"}
    result, = api.ok("POST", TASK_BATCH, body={"operations": [op]})["results"]
    assert result["status"] == "changed" and sorted(result["clashes"]) == ["body", "priority"]
    assert all(text not in str(result) for text in ("initial body", "concurrent body", "merged body"))
    assert api.ok("GET", "/v1/nodes/" + target["id"])["body"] == "merged body"


@pytest.mark.parametrize("tags,patch,status", [(["own"], {"state": "done"}, 404), ([], {"deleted": True}, 403)])
def test_task_batch_preserves_refusals(api, tags, patch, status):
    task = add(api, "Protected batch target", tags=tags)
    single = api("PATCH", "/v1/tasks/" + task["id"], token="agents", body=patch)
    ops = [{"op": "add", "title": "Aborted", "client_id": "batch-denied"},
           {"op": "set", "ref": task["id"], **patch}]
    batch = api("POST", TASK_BATCH, token="agents", body={"operations": ops})
    assert single.status == batch.status == status
    assert "line 2" in batch.json()["error"] and single.json()["error"] in batch.json()["error"]
    assert api("GET", "/v1/nodes/client:batch-denied").status == 404
    assert api.ok("GET", "/v1/nodes/" + task["id"])["revision"] == task["revision"]


def test_hidden_client_key_on_line_two_rolls_back_batch_and_allows_next_write(api):
    key = "private-batch-key"
    add(api, "Hidden task", client_id=key, tags=["own"])
    visible = add(api, "Original title")
    nid = visible["id"]
    assert api("GET", f"/v1/nodes/client:{key}", token="laptop").status == 404
    ops = [{"op": "set", "ref": nid, "title": "Rolled back"},
           {"op": "add", "client_id": key, "title": "Conflicting claim"}]
    headers = {"Authorization": f"Bearer {secret('laptop')}", "Content-Type": "application/json"}
    with closing(http.client.HTTPConnection(urlsplit(api.url).netloc, timeout=30)) as conn:
        conn.request("POST", TASK_BATCH, json.dumps({"operations": ops}), headers)
        refused = conn.getresponse()
        assert (refused.status, json.load(refused)) == (409, {"error": f"line 2: identifier already exists: client:{key}"})
        assert not refused.will_close

        after = api.ok("GET", f"/v1/nodes/{nid}", token="laptop")
        assert (after["title"], after["revision"]) == (visible["title"], visible["revision"])
        conn.request("PATCH", f"/v1/tasks/{nid}", json.dumps({"title": "Next write"}), headers)
        saved = conn.getresponse()
        assert (saved.status, json.load(saved)["title"]) == (200, "Next write")


def test_task_batch_token_boundaries(api):
    target = add(api, "For the agenda")
    op = {"op": "set", "ref": target["id"], "priority": "A"}
    args = {"operations": [op]}
    for token in ("reader", "projector"):
        assert api("POST", TASK_BATCH, token=token, body=args).status == 403
    api.ok("POST", TASK_BATCH, token="tasks", body=args)
    assert api.ok("GET", "/v1/nodes/" + target["id"])["props"]["priority"] == "A"
    for token, bad, reason in [("tasks", {**op, "set_props": {"other": "no"}}, "own fields"),
                               ("tasks", {"op": "add", "title": "No", "client_id": "no"}, "own fields"),
                               ("owner", {**op, "scope": "private"}, "scope")]:
        refused = api("POST", TASK_BATCH, token=token, body={"operations": [bad]})
        assert refused.status == 400 and reason in refused.json()["error"]


def test_done_stamps_closed_and_reopen_clears(api):
    checked = "- [x] final item"
    task = add(api, "close me", body=checked)
    done = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    assert done["props"]["state"] == "done" and done["props"]["closed"].endswith("Z")
    assert done["body"] == checked
    edited = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"title": "renamed"})
    assert (edited["title"], edited["body"]) == ("renamed", checked)
    reopened = api.ok("PATCH", f"/v1/tasks/task:{task['number']}", body={"state": "todo"})
    assert "closed" not in reopened["props"]
    assert reopened["body"] == checked


def test_repeating_task_moves_on(api):
    task = add(api, "water plants", due="2026-01-31", recur="+1m")
    done = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    assert done["props"]["state"] == "todo" and done["props"]["due"] == "2026-02-28"
    assert "last_done" in done["props"] and "closed" not in done["props"]


@pytest.mark.parametrize("recur", ["+1d", "+1m", "+1y"])
def test_completion_beyond_calendar_range_is_refused(api, recur):
    task = add(api, "Last day", due="9999-12-31", recur=recur, body="- [x] last item")
    result = api("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    assert result.status == 400 and "next occurrence" in result.json()["error"]
    after = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert (after["revision"], after["body"], after["props"]) == (task["revision"], task["body"], task["props"])


def test_agenda_beyond_calendar_range_is_refused(api):
    result = api("GET", "/v1/agenda?from=9999-12-31&days=1")
    assert result.status == 400 and "agenda window" in result.json()["error"]


@pytest.mark.parametrize("completed,expected", [
    ("2026-11-12T09:00+00:00", "2026-11-23"),  # early: consume the November 16 occurrence
    ("2026-12-02T09:00+00:00", "2026-12-07"),  # overdue: skip November 23 and 30
])
def test_weekly_catch_up_completion(api, monkeypatch, completed, expected):
    now = datetime.fromisoformat(completed)
    monkeypatch.setattr(brain_tasks, "utcnow", lambda: now)
    task = add(api, "weekly visit", scheduled="2026-11-16", recur="++1w")
    done = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    assert (done["props"]["state"], done["props"]["scheduled"]) == ("todo", expected)


@pytest.mark.parametrize("scheduled,completed,expected", [
    ("2026-11-19", "2026-11-18", "2026-11-24"),  # early, cross the weekend
    ("2026-12-31", "2026-12-31", "2027-01-05"),
    ("2026-12-22", "2027-01-05", "2027-01-07"),  # several missed, including today
])
def test_weekday_completion(api, monkeypatch, scheduled, completed, expected):
    monkeypatch.setattr(brain_tasks, "utcnow", lambda: datetime.fromisoformat(completed + "T12:00+00:00"))
    task = add(api, "twice a week", scheduled=scheduled, due="2027-02-01", recur="tue,thu", body="- [x] log")
    done = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    assert (done["props"]["state"], done["props"]["scheduled"], done["props"]["due"], done["body"]) == (
        "todo", expected, "2027-02-01", "- [ ] log")


@pytest.mark.parametrize("rule,scheduled,completed,expected", [
    ("thu", "2026-12-31", "2027-01-07T00:29:59+00:30", "2027-01-07"),  # not Thursday in UTC yet
    ("thu", "2026-12-31", "2027-01-06T23:30:00-00:30", "2027-01-14"),  # now Thursday in UTC
    ("mon,tue,wed,thu,fri,sat,sun", "2026-12-31", "2027-01-02T23:59:59+00:00", "2027-01-03"),
])
def test_weekday_completion_uses_utc_day(api, monkeypatch, rule, scheduled, completed, expected):
    monkeypatch.setattr(brain_tasks, "utcnow", lambda: datetime.fromisoformat(completed))
    task = add(api, "Roster", scheduled=scheduled, recur=rule)
    done = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    assert done["props"]["scheduled"] == expected


@pytest.mark.parametrize("recur,scheduled,message", [
    ("tue,fry", "2026-12-29", "weekday"),
    ("thu,thu", "2026-12-31", "once"),
    ("tue,thu", None, "scheduled"),
    ("tue,thu", "2026-12-31T10:30", "without a time"),
    ("tue,thu", "2027-01-01", "listed"),
])
def test_weekday_invalid(api, recur, scheduled, message):
    response = api("POST", "/v1/tasks", body={"title": "bad weekdays", "scheduled": scheduled, "recur": recur})
    assert response.status == 400 and message in response.json()["error"]


def test_agenda_projects_weekdays(api):
    task = add(api, "calendar rounds", scheduled="2020-12-31", recur="thu,tue", due="2027-01-06",
               tags=["weekday-window"])
    agenda = api.ok("GET", "/v1/agenda?from=2027-01-03&days=8&projections=1&tag=weekday-window")
    assert [(d["date"], r["why"], r.get("projected", False)) for d in agenda["dated"]
            for r in d["tasks"] if r["id"] == task["id"]] == [
        ("2027-01-05", "scheduled", True), ("2027-01-06", "due", False), ("2027-01-07", "scheduled", True)]


def test_repeat_resets_only_markdown_list_checkboxes(api):
    unchanged = ("[x] not a list\r\ntext - [x] not a list either\r\n"
                 "`- [x] inline code`\r\n- `[x]` inline code in a list\r\n"
                 "Inside ``a code span:\r\n2. [X] still code ` here``\r\n"
                 "\r\n    - [x] indented code\r\n\r\n"
                 "````md\r\n```\r\n- [x] inside a four-backtick fence\r\n````\r\n"
                 "~~~\r\n- [X] inside a tilde fence\r\n~~~\r\n"
                 "- ```example\r\n  - [x] code in a list's fence\r\n  ```\r\n"
                 "- [ ] already open\r\n- [x]word is not a checkbox\r\n")
    checked = "- [x] first `[x]`\r\n  * [X] nested\r\n    * [x] deeper\r\n+ [x] another\r\n1. [X] numbered"
    reset = "- [ ] first `[x]`\r\n  * [ ] nested\r\n    * [ ] deeper\r\n+ [ ] another\r\n1. [ ] numbered"
    task = add(api, "daily checklist", body=unchanged + checked, due="2026-10-01", recur="+1d")
    path = f"/v1/tasks/{task['id']}"
    working = api.ok("PATCH", path, body={"state": "next"})
    assert working["body"] == unchanged + checked
    advanced = api.ok("PATCH", path, body={"state": "done"})
    assert (advanced["props"]["due"], advanced["body"]) == ("2026-10-02", unchanged + reset)
    assert advanced["revision"] == working["revision"] + 1
    previous = api.ok("GET", f"/v1/nodes/{task['id']}/history")["revisions"][0]
    assert (previous["revision"], previous["body"]) == (working["revision"], unchanged + checked)
    # A new occurrence can be ticked off without advancing it again.
    assert api.ok("PATCH", path, body={"body": checked})["body"] == checked


@pytest.mark.parametrize("body,expected", [
    ("- - -\r\n    - [x] indented example\r\n- [X] real",
     "- - -\r\n    - [x] indented example\r\n- [ ] real"),
    ("> - [X] quoted\n>   - [x] nested\n> > 1. [X] quoted twice",
     "> - [ ] quoted\n>   - [ ] nested\n> > 1. [ ] quoted twice"),
    ("A literal ` here\n- [x] new item with a ` later",
     "A literal ` here\n- [ ] new item with a ` later"),
    ("> ````md\n> ```\n> - [x] code\n> ~~~~\n> - [X] still code\n> `````\n> - [x] real",
     "> ````md\n> ```\n> - [x] code\n> ~~~~\n> - [X] still code\n> `````\n> - [ ] real"),
])
def test_checklist_block_boundaries(body, expected):
    assert brain_tasks.reset_checklist(body) == expected


def test_repeat_resets_the_merged_body(api):
    task = add(api, "offline checklist", body="- [x] old", scheduled="2026-10-01", recur="+1w")
    path = f"/v1/tasks/{task['id']}"
    api.ok("PATCH", path, body={"body": "- [X] updated"})
    advanced = api.ok("PATCH", path, body={"base_revision": task["revision"], "body": task["body"],
                                          "state": "cancelled"})
    assert (advanced["props"]["scheduled"], advanced["body"]) == ("2026-10-08", "- [ ] updated")


def test_repeat_kinds():
    now = datetime(2026, 10, 18, 12, 0, tzinfo=timezone.utc)
    assert brain_tasks.repeat({"recur": "+1w", "due": "2026-10-01"}, now) == {"due": "2026-10-08"}
    assert brain_tasks.repeat({"recur": "++1w", "due": "2026-10-01"}, now) == {"due": "2026-10-22"}
    assert brain_tasks.repeat({"recur": ".+2d", "scheduled": "2026-10-01T09:30"}, now) == \
        {"scheduled": "2026-10-20T09:30"}
    assert brain_tasks.repeat({"recur": "+1y", "due": "2024-02-29"}, now) == {"due": "2025-02-28"}


@pytest.mark.parametrize("kind,expected,date_companion", [
    ("+", "2000-01-01T13:15+02:00", "2020-01-01"),
    ("++", "2026-10-19T02:15+02:00", "2020-01-01"),
    (".+", "2026-10-19T02:20+02:00", "2026-10-18"),
])
@pytest.mark.parametrize("timed,companion", [("due", "scheduled"), ("scheduled", "due")])
def test_subday_repeat_date_companion(monkeypatch, kind, expected, date_companion, timed, companion):
    props = {"recur": kind + "1h", timed: "2000-01-01T12:15+02:00", companion: "2020-01-01"}
    brain_tasks.check(props)
    # No database lock or unbounded catch-up, even if a date fails to advance.
    shift = brain_tasks.shift
    calls = 0

    def bounded_shift(*args):
        nonlocal calls
        calls += 1
        assert calls <= 4, "hourly catch-up must not iterate over elapsed hours"
        return shift(*args)

    monkeypatch.setattr(brain_tasks, "shift", bounded_shift)
    # Completion is 23:20 UTC: the next hour falls on a different UTC day.
    now = datetime.fromisoformat("2026-10-19T01:20+02:00")
    assert brain_tasks.repeat(props, now) == {timed: expected, companion: date_companion}


@pytest.mark.parametrize("old,good_steps", [("2026-12-01", 0), ("2026-08-01", 1)])
def test_catch_up_rejects_nonadvancing_step(monkeypatch, old, good_steps):
    shift = brain_tasks.shift
    calls = 0

    def stuck(value, count, unit):
        nonlocal calls
        calls += 1
        assert calls <= good_steps + 1, "retried a nonadvancing step"
        return shift(value, count, unit) if calls <= good_steps else value

    monkeypatch.setattr(brain_tasks, "shift", stuck)
    with pytest.raises(brain_tasks.Invalid):
        brain_tasks.repeat({"recur": "++1m", "due": old}, datetime(2026, 10, 18, tzinfo=timezone.utc))


@pytest.mark.parametrize("fields,message", [
    ({"priority": "D"}, "priority"),
    ({"due": "tomorrow"}, "not a date"),
    ({"due": "2026-02-30"}, "not a real date"),
    ({"recur": "+1w"}, "needs a due"),
    ({"recur": "++1h\n", "due": "2026-10-18"}, "repeater"),
    ({"recur": ".+1h\n", "due": "2026-10-18T23:20Z"}, "repeater"),
    ({"tags": ["two words"]}, "tags"),
    ({"tags": ["a:b"]}, "tags"),
    ({"scope": "work"}, "scope"),
])
def test_bad_fields_are_refused(api, fields, message):
    response = api("POST", "/v1/tasks", body={"title": "bad", **fields})
    assert response.status == 400 and message in response.json()["error"], response.json()


def test_stale_write_merges_by_field(api):
    task = add(api, "merge me", priority="B")
    base = task["revision"]
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"due": "2026-11-01"})
    # A copy from before the due date was set completes the task: the due date stays.
    merged = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={
        "base_revision": base, "title": "merge me", "priority": "B", "due": None, "state": "done"})
    assert merged["props"]["due"] == "2026-11-01" and merged["props"]["state"] == "done"
    assert merged["clashes"] == []
    # Both sides changed the priority: the write wins and the clash is reported.
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"priority": "A"})
    clash = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"base_revision": base, "priority": "C"})
    assert clash["props"]["priority"] == "C"
    assert clash["clashes"] == [{"field": "priority", "was": "A", "base": "B", "now": "C"}]
    assert api("PATCH", f"/v1/tasks/{task['id']}", body={"expect_revision": base, "priority": "A"}).status == 409


def test_anyone_cleared_for_a_task_works_on_it(api):
    """A task is handed to whoever does it: an agent changes and closes the
    owner's, and who did is on the task and in its history. Deleting it,
    bringing it back and changing its trust stay with the owner."""
    task = add(api, "owner's task", tags=["prv"], due="2026-10-20")
    path = f"/v1/tasks/{task['id']}"
    noted = api.ok("PATCH", path, token="agents", body={"body": "Half done.", "state": "next", "due": "2026-10-22"})
    assert (noted["body"], noted["props"]["state"], noted["props"]["due"]) == ("Half done.", "next", "2026-10-22")
    assert (noted["trust"], noted["created_by_title"], noted["updated_by_title"]) == ("owner", "Yanni", "agents@test")
    done = api.ok("PATCH", path, token="agents", body={"state": "done", "title": "owner's task, done"})
    assert done["props"]["state"] == "done" and done["revision"] == 3
    # The owner's version is kept.
    first = api.ok("GET", f"/v1/nodes/{task['id']}/history")["revisions"][-1]
    assert (first["revision"], first["title"], first["props"]["due"], first["written_by_title"]) == (
        1, "owner's task", "2026-10-20", "Yanni")
    # The generic route follows the same rule, since the database holds it.
    assert api.ok("PATCH", f"/v1/nodes/{task['id']}", token="agents",
                  body={"title": "owner's task", "expect_revision": 3})["revision"] == 4

    for refused in ({"deleted": True}, {"trust": "agent"}, {"trust": "agent", "state": "todo"}):
        assert api("PATCH", path, token="agents", body=refused).status == 403, refused
    assert api.ok("GET", path.replace("/v1/tasks/", "/v1/nodes/"))["trust"] == "owner"
    # An agent's own task: it cannot make it the owner's, and it may delete it.
    own = api.ok("POST", "/v1/tasks", token="agents", body={"title": "agent's task", "tags": ["prv"]})
    assert own["trust"] == "agent"
    assert api("PATCH", f"/v1/tasks/{own['id']}", token="agents", body={"trust": "owner"}).status == 403
    assert api.ok("PATCH", f"/v1/tasks/{own['id']}", body={"priority": "A"})["trust"] == "agent"
    api.ok("PATCH", f"/v1/tasks/{own['id']}", token="agents", body={"deleted": True})
    # Deleted by the owner, it is not an agent's to bring back.
    api.ok("PATCH", path, body={"deleted": True})
    assert api("PATCH", path, token="agents", body={"deleted": False}).status in (403, 404)

    # Clearance holds as ever, and so does trust on every other kind.
    private = add(api, "owner's errand", tags=["own"])
    assert api("PATCH", f"/v1/tasks/{private['id']}", token="agents", body={"state": "done"}).status == 404
    assert api("PATCH", f"/v1/tasks/{noted['id']}", token="agents", body={"add_tags": ["own"]}).status == 403
    memory = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "An owner's fact about tasks", "tags": ["prv"]})
    assert api("PATCH", f"/v1/nodes/{memory['id']}", token="agents",
               body={"title": "changed", "expect_revision": 1}).status == 403
    # Nor is the rule got round by making a task another kind, or another kind a task.
    assert api("PATCH", f"/v1/nodes/{memory['id']}", token="agents",
               body={"kind": "task", "expect_revision": 1}).status in (400, 403)
    kept = add(api, "owner's kept task", tags=["prv"])
    assert api("PATCH", f"/v1/nodes/{kept['id']}", token="agents",
               body={"kind": "memory", "expect_revision": 1}).status in (400, 403)
    assert api.ok("GET", f"/v1/nodes/{kept['id']}")["kind"] == "task"
    assert api.ok("GET", f"/v1/nodes/{memory['id']}")["kind"] == "memory"


def test_list_and_agenda(api):
    add(api, "agenda overdue", due="2026-10-01", tags=["prv", "agenda"])
    add(api, "agenda today", scheduled="2026-10-18T09:00", tags=["prv", "agenda"])
    add(api, "agenda next", state="next", tags=["prv", "agenda"])
    add(api, "agenda later", due="2026-12-01", tags=["prv", "agenda"])
    done = add(api, "agenda done", due="2026-10-18", tags=["prv", "agenda"], state="done")
    out = api.ok("GET", "/v1/agenda?from=2026-10-18&days=7&tag=agenda")
    assert [t["title"] for t in out["overdue"]] == ["agenda overdue"]
    assert [(d["date"], [t["title"] for t in d["tasks"]]) for d in out["dated"]] == \
        [("2026-10-18", ["agenda today"])]
    assert [t["title"] for t in out["next"]] == ["agenda next"]
    listed = api.ok("GET", "/v1/tasks?tag=agenda")["tasks"]
    assert done["id"] not in [t["id"] for t in listed] and len(listed) == 4
    assert len(api.ok("GET", "/v1/tasks?tag=agenda&state=all")["tasks"]) == 5


def test_agenda_projects_visible_series_without_advancing_it(api, monkeypatch):
    tag = "weekly-visits"
    fields = {"scheduled": "2026-11-16", "recur": "++1w"}
    task = add(api, "Weekly visit", tags=[tag], **fields)
    add(api, "Hidden visit", tags=[tag, "own"], **fields)
    path = f"/v1/agenda?from=2026-11-16&days=14&tag={tag}"
    for flag in ("", "&projections=0"):
        legacy = api.ok("GET", path + flag, token="agents")
        assert [(day["date"], [t["id"] for t in day["tasks"]]) for day in legacy["dated"]] == [
            ("2026-11-16", [task["id"]])]
    out = api.ok("GET", path + "&projections=1", token="agents")
    assert [(day["date"], t["id"], t.get("projected", False))
            for day in out["dated"] for t in day["tasks"]] == [
                ("2026-11-16", task["id"], False), ("2026-11-23", task["id"], True)]
    projected = out["dated"][1]["tasks"][0]
    assert projected["occurs_at"] == "2026-11-23" and projected["why"] == "scheduled"
    text = [line for line in brain_format.agenda(out).splitlines() if "Weekly visit" in line]
    assert "projection" not in text[0] and "projection" in text[1]

    monkeypatch.setattr(brain_tasks, "utcnow", lambda: datetime(2026, 11, 16, tzinfo=timezone.utc))
    done = api.ok("PATCH", f"/v1/tasks/{task['id']}",
                  body={"expect_revision": task["revision"], "state": "done"})
    assert done["props"]["scheduled"] == "2026-11-23"


@pytest.mark.parametrize("due,recur,start,days,expected", [
    ("2024-02-29", "+1y", "2026-02-28", 2, ["2026-02-28"]),
    ("2026-01-31", "++1m", "2026-02-01", 60, ["2026-02-28", "2026-03-28"]),
    ("2026-03-01T10:30+02:00", ".+2d", "2026-03-02", 4,
     ["2026-03-03T10:30+02:00", "2026-03-05T10:30+02:00"]),
])
def test_agenda_projects_into_later_window(api, due, recur, start, days, expected):
    task = add(api, "In a later window", due=due, recur=recur, tags=["later-window"])
    out = api.ok("GET", f"/v1/agenda?projections=1&from={start}&days={days}&tag=later-window")
    assert any(t["id"] == task["id"] and not t.get("projected") for t in out["overdue"])
    assert [t["occurs_at"] for day in out["dated"] for t in day["tasks"] if t["id"] == task["id"]] == expected


def test_agenda_projects_one_completion_for_both_restart_dates(api):
    task = add(api, "Restart together", scheduled="2026-11-16", due="2026-11-18", recur=".+1d",
               tags=["restart-series"])
    out = api.ok("GET", "/v1/agenda?projections=1&from=2026-11-16&days=4&tag=restart-series")
    assert [(d["date"], t["why"], t.get("projected", False), t.get("projected_why"))
            for d in out["dated"] for t in d["tasks"] if t["id"] == task["id"]] == [
                ("2026-11-16", "scheduled", False, None),
                ("2026-11-17", "due+scheduled", True, None),
                ("2026-11-18", "due", False, "due+scheduled"),
                ("2026-11-19", "due+scheduled", True, None)]


def test_agenda_coalesces_equal_dates_before_counting_and_orders_seconds(api):
    task = add(api, "Same hourly dates", scheduled="2026-11-16T10:00Z", due="2026-11-16T10:00Z",
               recur="+1h", tags=["same-hour"])
    other = add(api, "A second later", due="2026-11-16T10:00:01Z", tags=["same-hour"])
    path = "/v1/agenda?from=2026-11-16&days=4&tag=same-hour"
    legacy = api.ok("GET", path)["dated"][0]["tasks"]
    assert [r["why"] for r in legacy if r["id"] == task["id"]] == ["due", "scheduled"]
    rows = [r for day in api.ok("GET", path + "&projections=1")["dated"] for r in day["tasks"]]
    assert [r["id"] for r in rows[:2]] == [task["id"], other["id"]]
    assert rows[0]["why"] == "due+scheduled" and not rows[0].get("projected")
    projected = [r for r in rows if r.get("projected")]
    assert len(projected) == 64 and all(r["why"] == "due+scheduled" for r in projected)
    assert projected[-1]["occurs_at"] == "2026-11-19T02:00Z"

    overdue = api.ok("GET", path.replace("2026-11-16", "2026-11-17") + "&projections=1")["overdue"]
    assert [(r["id"], r["why"]) for r in overdue] == [(task["id"], "due+scheduled"), (other["id"], "due")]


def test_agenda_bounds_hourly_projections_across_both_dates(api, monkeypatch):
    task = add(api, "Two hourly dates", scheduled="2000-01-01T00:15", due="2000-01-01T00:45",
               recur="+1h", tags=["hourly-window"])
    # A year contains 17,520 field occurrences; only pull enough for 64 rows.
    limit_shifts(monkeypatch, 80)
    out = api.ok("GET", "/v1/agenda?projections=1&from=2026-01-01&days=365&tag=hourly-window")
    rows = [t for day in out["dated"] for t in day["tasks"]]
    assert len(rows) == 64
    assert all(t["projected"] and t["id"] == task["id"] for t in rows)
    assert [(t["why"], t["occurs_at"]) for t in rows[:2]] == [
        ("scheduled", "2026-01-01T00:15"), ("due", "2026-01-01T00:45")]
    assert rows[-1]["occurs_at"] == "2026-01-02T07:45"


def limit_shifts(monkeypatch, budget):
    shift = brain_tasks.shift

    def counted(*args):
        nonlocal budget
        budget -= 1
        assert budget >= 0, "enumerated the series instead of seeking or stopping at the cap"
        return shift(*args)

    monkeypatch.setattr(brain_tasks, "shift", counted)


@pytest.mark.parametrize("due,recur,expected", [
    ("1000-01-31", "+1m", "2400-02-28"),       # cannot regain 29 in a leap year
    ("1600-02-29", "+4y", "2400-02-28"),       # 1700 was not a leap year
    ("1000-01-31", "+2m", "2400-03-30"),       # series never visits February
])
def test_agenda_seeks_without_losing_month_end_clamps(api, monkeypatch, due, recur, expected):
    task = add(api, "Long calendar series", due=due, recur=recur, body="private notes " * 100,
               tags=["seek-series"])
    limit_shifts(monkeypatch, 32)
    out = api.ok("GET", "/v1/agenda?projections=1&from=2400-02-01&days=60&tag=seek-series")
    row = next(t for d in out["dated"] for t in d["tasks"] if t["id"] == task["id"])
    assert row == {"id": task["id"], "number": task["number"], "title": task["title"], "why": "due", "projected": True,
                   "occurs_at": expected}


def test_agenda_subday_restart_projects_completion_days_once(api, monkeypatch):
    task = add(api, "Restart every six hours", scheduled="2000-01-01", due="2026-11-16T00:30+02:00",
               recur=".+6h", tags=["six-hour-restart"])
    path = "/v1/agenda?projections=1&tag=six-hour-restart"
    out = api.ok("GET", path + "&from=2026-11-14&days=3")
    rows = [t for day in out["dated"] for t in day["tasks"] if t.get("projected")]
    # The first completion is on Nov 15 UTC, not Nov 16; several later
    # completions share Nov 16 UTC but project only one date-only row.
    assert [(t["occurs_at"], t["why"]) for t in rows] == [
        ("2026-11-15", "scheduled"), ("2026-11-16", "scheduled"),
        ("2026-11-16T06:30+02:00", "due"), ("2026-11-16T12:30+02:00", "due"),
        ("2026-11-16T18:30+02:00", "due")]

    # Seek both series and stop at the same shared cap in a far future window.
    limit_shifts(monkeypatch, 200)
    out = api.ok("GET", path + "&from=2126-01-01&days=365")
    rows = [t for day in out["dated"] for t in day["tasks"]]
    assert len(rows) == 64
    assert all(t["projected"] and t["id"] == task["id"] for t in rows)
    assert [(t["occurs_at"], t["why"]) for t in rows[:2]] == [
        ("2126-01-01", "scheduled"), ("2126-01-01T00:30+02:00", "due")]


def test_restart_seek_uses_the_completion_in_each_fields_timezone(api, monkeypatch):
    task = add(api, "Month boundary", scheduled="2000-03-01T00:30+02:00", due="2000-03-10",
               recur=".+1m", tags=["restart-boundary"])
    limit_shifts(monkeypatch, 32)
    out = api.ok("GET", "/v1/agenda?projections=1&from=2026-03-01&days=61&tag=restart-boundary")
    # Each scheduled completion is on the previous UTC date: Feb 28, then Mar 31.
    assert [t["occurs_at"] for day in out["dated"] for t in day["tasks"]
            if t["id"] == task["id"] and t["why"] == "due"] == ["2026-03-28", "2026-04-30"]


def test_tags_are_a_task_s_own_and_merge_like_its_fields(api):
    task = add(api, "tagged task", tags=["home", "Errand"])
    assert task["tags"] == ["errand", "home"] and "tags" not in task["props"]
    path = f"/v1/tasks/{task['id']}"
    # A new task with no tag is open to all: nothing is hidden unless it says so.
    assert api.ok("GET", f"/v1/nodes/{task['id']}", token="chatbots")["tags"] == ["errand", "home"]
    base = task["revision"]
    assert api.ok("PATCH", path, body={"add_tags": ["phone"], "remove_tags": ["home"]})["tags"] == ["errand", "phone"]
    # A copy from before that sets a date and sends back the tags it had: the newer tags stay.
    merged = api.ok("PATCH", path, body={"base_revision": base, "tags": ["errand", "home"], "due": "2026-11-20"})
    assert merged["tags"] == ["errand", "phone"] and merged["props"]["due"] == "2026-11-20" and merged["clashes"] == []
    assert api.ok("PATCH", path, body={"tags": []})["tags"] == []
    # The list is searched as everything is.
    for title, tags in (("Query yvk one", ["a", "b"]), ("Query yvk two", ["a"]), ("Query yvk three", [])):
        add(api, title, tags=tags)

    def found(q):
        return sorted(t["title"].split()[-1] for t in api.ok("GET", f"/v1/tasks?q={q}")["tasks"])

    assert found("yvk+tag:a") == ["one", "two"]
    assert found("yvk+tag:a+-tag:b") == ["two"]
    assert found("yvk+not+tag:a") == ["three"]
    assert found("tag:b+or+three+yvk") == ["one", "three"]
    assert api("GET", "/v1/tasks?q=(yvk").status == 400


def test_list_pages_follow_task_order(api):
    # Made in the reverse of their order, so recency would put them backwards.
    for title, fields in (("order closed", {"state": "done"}), ("order c", {"priority": "C"}),
                          ("order b late", {"due": "2026-12-01"}), ("order b early", {"scheduled": "2026-10-01T09:00"}),
                          ("order a", {"priority": "A"})):
        add(api, title, tags=["order"], **fields)
    pages = [api.ok("GET", f"/v1/tasks?tag=order&state=all&limit=2&offset={offset}")["tasks"]
             for offset in (0, 2, 4)]
    assert [t["title"] for page in pages for t in page] == \
        ["order a", "order b early", "order b late", "order c", "order closed"]


def test_changes_feed(api):
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    task = add(api, "feed task")
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"priority": "A"})
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "feed note"})
    out = api.ok("GET", f"/v1/changes?after={start}")
    ids = [c["node"]["id"] for c in out["changes"] if "node" in c]
    assert ids == [task["id"], note["id"]]
    assert out["changes"][0]["node"]["props"]["priority"] == "A"
    assert out["changes"][0]["node"]["number"] == task["number"]
    only = api.ok("GET", f"/v1/changes?after={start}&kind=task")
    assert [c["node"]["id"] for c in only["changes"]] == [task["id"]]
    assert api.ok("GET", f"/v1/changes?after={out['cursor']}")["changes"] == []


def test_changes_feed_respects_clearance(api):
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    add(api, "private errand", tags=["own"])
    assert api.ok("GET", f"/v1/changes?after={start}", token="agents")["changes"] == []


def test_changes_long_poll_wakes_on_write(api):
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    timer = threading.Timer(0.5, lambda: add(api, "wake the poll"))
    timer.start()
    began = time.monotonic()
    out = api.ok("GET", f"/v1/changes?after={start}&wait=20")
    assert time.monotonic() - began < 10
    assert [c["node"]["title"] for c in out["changes"]] == ["wake the poll"]


def test_a_dropped_long_poll_is_not_an_error(api, capfd):
    """A client that drops a held GET /v1/changes (edwind, when the last
    agenda closes) leaves an answer with no one to take it. That is no
    failure of brain's: its log says the client left, and has no error."""
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    address = urlsplit(api.url)
    sock = socket.create_connection((address.hostname, address.port))
    sock.sendall(f"GET /v1/changes?after={start}&wait=20 HTTP/1.1\r\nHost: brain\r\n"
                 f"Authorization: Bearer {secret('owner')}\r\n\r\n".encode())
    time.sleep(0.5)
    # Closed with a reset, so brain's first write to it fails whatever the timing.
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()
    capfd.readouterr()
    add(api, "after the client left")
    out = err = ""
    deadline = time.monotonic() + 10
    while "GET /v1/changes" not in out and time.monotonic() < deadline:
        time.sleep(0.05)
        captured = capfd.readouterr()
        out, err = out + captured.out, err + captured.err
    assert "(client gone)" in next(line for line in out.splitlines() if line.startswith("GET /v1/changes"))
    time.sleep(0.2)
    err += capfd.readouterr().err
    assert "error" not in err and "Traceback" not in err, err
    assert api.ok("GET", f"/v1/changes?after={start}")["changes"][0]["node"]["title"] == "after the client left"


def test_task_batch_leaves_feed_sequence_owned_by_migration_role(api, cluster):
    import brain_server

    actor = api.ok("GET", "/v1/whoami")["actor"]
    caller = brain_server.Caller("batch member", actor, list(HIDING), "owner")
    config = {"database": f"host={cluster['sockets']} dbname=brain user=postgres", "hiding": HIDING}
    with brain_server.connect(config) as conn, conn.transaction(force_rollback=True), conn.cursor() as cur:
        cur.execute("CREATE ROLE batch_member")
        cur.execute("GRANT brain TO batch_member")
        cur.execute("SET LOCAL ROLE batch_member")
        brain_server.set_context(cur, config, actor, caller.clearance, caller.trust, "member test")
        op = {"op": "add", "title": "Written through membership", "client_id": "batch-member"}
        batch = brain_server.task_batch(cur, caller, {}, {"operations": [op]})
        assert batch["results"][0]["status"] == "created"
        cur.execute("SELECT sequenceowner FROM pg_sequences WHERE schemaname = 'public'"
                    " AND sequencename = 'change_seq_seq'")
        assert cur.fetchone()["sequenceowner"] == "brain"


def test_task_batch_does_not_reissue_a_concurrent_feed_cursor(api, cluster):
    from concurrent.futures import ThreadPoolExecutor

    import psycopg

    sequence = "change_seq_seq"
    operation = {"op": "add", "title": "Concurrent allocation", "client_id": "allocation-" + sequence}
    with ThreadPoolExecutor(max_workers=1) as pool:
        with psycopg.connect(f"host={cluster['sockets']} dbname=brain user=brain") as allocator:
            # nextval holds a relation lock until commit, but takes no brain_change_lock.
            allocator.execute("SELECT nextval(%s)", (sequence,))
            batch = pool.submit(api.ok, "POST", TASK_BATCH, body={"operations": [operation]})
            deadline = time.monotonic() + 10
            while not allocator.execute(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE relation = %s::regclass AND NOT granted"
                " AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))", (sequence,)
            ).fetchone()[0]:
                assert not batch.done(), f"batch did not wait: {batch.result()}"
                assert time.monotonic() < deadline, f"batch never waited for {sequence}"
                time.sleep(0.01)
            # A sample taken before the batch got its lock is now stale.
            reserved = allocator.execute("SELECT nextval(%s)", (sequence,)).fetchone()[0]
        assert batch.result()["results"][0]["status"] == "created"

    issued = int(api.ok("GET", "/v1/changes?after=now")["cursor"])
    assert issued == reserved + 1


def test_changes_are_in_commit_order(api, cluster):
    """A writer holds the change lock until it commits, so a later writer's
    change can never become visible before an earlier one's."""
    import brain_server
    import psycopg
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    actor = api.ok("GET", "/v1/whoami")["actor"]
    with psycopg.connect(f"host={cluster['sockets']} dbname=brain user=brain") as slow:
        with slow.cursor() as cur:
            brain_server.set_context(cur, {"hiding": HIDING}, actor, list(HIDING), "owner", "test")
            cur.execute("INSERT INTO node (kind, title, tags) VALUES ('note', 'slow writer', '{prv}')")
        fast = threading.Thread(target=add, args=(api, "fast writer"))
        fast.start()
        time.sleep(0.5)
        assert fast.is_alive(), "the second writer did not wait for the first"
        assert api.ok("GET", f"/v1/changes?after={start}")["changes"] == []
        slow.commit()
    fast.join(10)
    titles = [c["node"]["title"] for c in api.ok("GET", f"/v1/changes?after={start}")["changes"]]
    assert titles == ["slow writer", "fast writer"]


def test_mcp_task_tools(api):
    def call(name, token="agents", **arguments):
        out = api.ok("POST", "/mcp", token=token, body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                         "params": {"name": name, "arguments": arguments}})
        return out["result"]["isError"], out["result"]["content"][0]["text"]

    failed, text = call("brain_task", title="mcp task", due="2026-10-19", tags=["home", "mcp", "prv"])
    assert not failed and text.startswith("added") and "due 2026-10-19" in text and ":home:mcp:prv:" in text, text
    ref = text.splitlines()[1].split()[0]
    assert ref.startswith("task:") and datetime.strptime(ref[5:], "%Y%m%d-%H%M%S")
    failed, text = call("brain_task", id=ref, due="", priority="A")
    assert not failed and "due" not in text and "[A]" in text, text
    failed, text = call("brain_tasks", view="list", tag="mcp")
    assert not failed and ref in text and "mcp task" in text, text
    failed, text = call("brain_tasks", tag="mcp", **{"from": "2026-10-18"})
    assert not failed and "nothing due" in text, text
    # An agent works on the owner's task; a task's line has no owner mark and names an agent that made it.
    owner = add(api, "handed over", tags=["prv", "mcp"])
    failed, text = call("brain_task", id=owner["id"], state="done")
    assert not failed and "done" in text and "*" not in text and " by " not in text, text
    failed, text = call("brain_tasks", view="list", tag="mcp", state="all")
    assert not failed and "*" not in text, text
    assert [line for line in text.splitlines() if "mcp task" in line][0].endswith(":home:mcp:prv:  by agents@test"), text
    failed, text = call("brain_search", query="handed over")
    assert not failed and "*handed over" not in text, text
