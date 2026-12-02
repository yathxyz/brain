"""A published schedule advances one entry at a time, not one interval."""

from datetime import date, datetime, timedelta, timezone

import brain_tasks
import pytest

from test_caldav import dav, vtodo


DATES = "dates:2026-12-18,2026-12-28,2027-01-09"
EXHAUSTED = "date_list_exhausted_through"


def test_date_list_completion_and_extension(api, monkeypatch):
    monkeypatch.setattr(brain_tasks, "utcnow", lambda: datetime(2027, 2, 1, tzinfo=timezone.utc))
    task = api.ok("POST", "/v1/tasks", body={"title": "published rounds", "scheduled": "2026-12-18",
                                           "recur": DATES, "body": "- [x] report", "due": "2027-03-31"})
    path = f"/v1/tasks/{task['id']}"
    for day in ("2026-12-28", "2027-01-09"):
        done = api.ok("PATCH", path, body={"state": "done"})
        assert (done["props"]["scheduled"], done["props"]["state"], done["body"]) == (day, "todo", "- [ ] report")
        assert EXHAUSTED not in done["props"]
    api.ok("PATCH", path, body={"body": "- [x] filed"})
    ended = api.ok("PATCH", path, body={"state": "done"})
    assert ended["date_list_ended"] is True
    assert ended["props"]["closed"] == ended["props"]["last_done"]
    assert ended["props"][EXHAUSTED] == "2027-01-09"
    assert (ended["props"]["state"], ended["body"], ended["props"]["recur"]) == ("done", "- [x] filed", DATES)
    edited = api.ok("PATCH", path, body={"title": "finished rounds"})
    assert edited["props"] == ended["props"] and "date_list_ended" not in edited
    extended = api.ok("PATCH", path, body={"recur": DATES + ",2027-02-04,2027-02-18"})
    assert (extended["props"]["scheduled"], extended["props"]["state"], extended["props"]["due"],
            extended["body"]) == ("2027-02-04", "todo", "2027-03-31", "- [ ] filed")
    assert "closed" not in extended["props"] and EXHAUSTED not in extended["props"]


@pytest.fixture
def final_round(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Final round", "scheduled": "2027-01-09", "recur": DATES})
    path = f"/v1/tasks/{task['id']}"
    return api.ok("PATCH", path, body={"state": "cancelled"})


def test_exhaustion_survives_whole_props_edit(api, final_round):
    final = final_round
    path = f"/v1/tasks/{final['id']}"
    node = f"/v1/nodes/{final['id']}"
    assert final["date_list_ended"] and final["props"]["state"] == "cancelled"
    # A whole object can omit, echo, or carry stale service-owned properties.
    public = {k: v for k, v in final["props"].items() if k not in ("last_done", "closed", EXHAUSTED)}
    for props in (public, final["props"], {**public, "last_done": "2020-01-01T00:00:00Z",
                                           EXHAUSTED: "2020-01-01"}, {**public, EXHAUSTED: None}):
        kept = api.ok("PATCH", node, body={"props": {**props, "desk": "B"}})["props"]
        assert kept["last_done"] == kept["closed"] == final["props"]["closed"]
        assert kept[EXHAUSTED] == "2027-01-09"
    for key in ("last_done", EXHAUSTED):
        for route, patch in ((node, {"set_props": {key: "yesterday"}}), (node, {"unset_props": [key]}),
                             (path, {"set_props": {key: None}}), (path, {key: "yesterday"})):
            response = api("PATCH", route, body=patch)
            assert response.status == 400 and key in response.json()["error"]
    resumed = api.ok("PATCH", path, body={"recur": DATES + ",2027-02-04"})
    assert (resumed["props"]["state"], resumed["props"]["scheduled"]) == ("todo", "2027-02-04")


@pytest.mark.parametrize("key,value", [("last_done", "2027-01-09T01:00:00Z"), (EXHAUSTED, "2027-01-09")])
def test_creation_cannot_forge_exhaustion(api, key, value):
    props = {"state": "done", "scheduled": "2027-01-09", "recur": DATES}
    for path in ("/v1/tasks", "/v1/nodes"):
        for payload in ({"props": {**props, key: value}}, {"props": props, key: value}):
            response = api("POST", path, body={"kind": "task", "title": "Imported work", **payload})
            assert response.status == 400 and key in response.json()["error"]


def test_session_import_cannot_stamp_a_task_as_exhausted(api):
    sid = "not-a-session"
    task = api.ok("POST", "/v1/tasks", body={
        "title": "Imported closed task", "state": "done", "scheduled": "2027-01-09", "recur": DATES,
        "identifiers": [{"scheme": "omp-session", "value": sid}],
    })
    assert EXHAUSTED not in task["props"] and "last_done" not in task["props"]
    response = api("POST", "/v1/sessions", body={
        "harness": "omp", "id": sid, "title": "Not the task title",
        "props": {EXHAUSTED: "2027-01-09", "last_done": task["props"]["closed"]},
        "messages": [{"id": "1", "role": "user", "body": "Never added"}],
    })
    assert response.status == 409 and "not a session" in response.json()["error"]
    assert api("GET", f"/v1/nodes/omp-message:{sid}:1").status == 404
    kept = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert (kept["revision"], kept["title"], kept["props"]) == (task["revision"], task["title"], task["props"])
    extended = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"recur": DATES + ",2027-02-04"})
    assert extended["props"] == {**task["props"], "recur": DATES + ",2027-02-04"}


def test_equal_stamps_do_not_exhaust_a_list(api, monkeypatch):
    monkeypatch.setattr(brain_tasks, "utcnow", lambda: datetime(2027, 2, 1, tzinfo=timezone.utc))
    task = api.ok("POST", "/v1/tasks", body={"title": "Stopped early", "scheduled": "2026-12-28", "recur": DATES})
    path = f"/v1/tasks/{task['id']}"
    api.ok("PATCH", path, body={"state": "done"})  # advance to, not through, the final date
    stopped = api.ok("PATCH", path, body={"recur": None, "state": "done"})["props"]
    assert stopped["closed"] == stopped["last_done"]
    # Restoring the list through a whole-object write can't manufacture exhaustion either.
    node = f"/v1/nodes/{task['id']}"
    restored = api.ok("PATCH", node, body={"props": {**stopped, "recur": DATES, EXHAUSTED: "2027-01-09"}})
    assert EXHAUSTED not in restored["props"]
    extended = api.ok("PATCH", path, body={"recur": DATES + ",2027-02-04"})["props"]
    assert (extended["state"], extended["scheduled"]) == ("done", "2027-01-09")


def test_replacing_list_and_schedule_does_not_transfer_exhaustion(api, final_round):
    path = f"/v1/tasks/{final_round['id']}"
    new = "dates:2027-02-04,2027-02-18"
    switched = api.ok("PATCH", path, body={"recur": new, "scheduled": "2027-02-18"})["props"]
    assert EXHAUSTED not in switched
    extended = api.ok("PATCH", path, body={"recur": new + ",2027-03-01"})["props"]
    assert (extended["state"], extended["scheduled"]) == ("cancelled", "2027-02-18")


@pytest.mark.parametrize("not_an_append", [
    "dates:2026-12-28,2027-01-09,2027-02-04",                          # dropped old entry
    "dates:2026-12-18,2026-12-23,2026-12-28,2027-01-09,2027-02-04",    # inserted an earlier entry
])
def test_only_appending_to_the_exact_old_list_resumes(api, final_round, not_an_append):
    path = f"/v1/tasks/{final_round['id']}"
    changed = api.ok("PATCH", path, body={"recur": not_an_append})["props"]
    assert (changed["state"], changed["scheduled"]) == ("cancelled", "2027-01-09")
    assert EXHAUSTED not in changed


@pytest.mark.parametrize("stale_route", [None, "single", "batch"])
@pytest.mark.parametrize("change", [{"state": "cancelled"}, {"scheduled": "2027-01-09"}])
def test_explicit_state_or_schedule_wins_over_extension(api, final_round, change, stale_route):
    path = f"/v1/tasks/{final_round['id']}"
    fields = {"recur": DATES + ",2027-02-04", **change}
    if stale_route:
        api.ok("PATCH", path, body={"title": "New title for the final round"})
        fields["base_revision"] = final_round["revision"]
    if stale_route == "batch":
        op = {"op": "set", "ref": final_round["id"], **fields}
        api.ok("POST", "/v1/tasks/batch", body={"operations": [op]})
        chosen = api.ok("GET", f"/v1/nodes/{final_round['id']}")["props"]
    else:
        chosen = api.ok("PATCH", path, body=fields)["props"]
    assert (chosen["state"], chosen["scheduled"]) == ("cancelled", "2027-01-09")
    assert EXHAUSTED not in chosen


@pytest.mark.parametrize("key", ["state", "scheduled"])
def test_stale_override_does_not_restore_an_older_occurrence(api, key):
    base = api.ok("POST", "/v1/tasks", body={"title": "Two more rounds", "scheduled": "2026-12-28", "recur": DATES})
    path = f"/v1/tasks/{base['id']}"
    api.ok("PATCH", path, body={"state": "done"})
    final = api.ok("PATCH", path, body={"state": "done"})
    assert final["date_list_ended"]
    extended = api.ok("PATCH", path, body={"base_revision": base["revision"],
                                          "recur": DATES + ",2027-02-04", key: base["props"][key]})
    assert (extended["props"]["state"], extended["props"]["scheduled"]) == ("done", "2027-01-09")
    assert EXHAUSTED not in extended["props"]


@pytest.mark.parametrize("change", [{"state": "next"}, {"scheduled": "2026-12-28"}])
def test_reopening_or_rescheduling_forgets_exhaustion(api, final_round, change):
    chosen = api.ok("PATCH", f"/v1/tasks/{final_round['id']}", body=change)["props"]
    assert EXHAUSTED not in chosen


def test_current_date_cannot_be_removed(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Retain current round", "scheduled": "2026-12-28",
                                            "recur": DATES})
    response = api("PATCH", f"/v1/tasks/{task['id']}", body={"recur": "dates:2026-12-18,2027-01-09"})
    assert response.status == 400 and "listed" in response.json()["error"]
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["props"] == task["props"]


def test_date_list_size_limit(api):
    days = [(date(2027, 1, 1) + timedelta(days=i)).isoformat() for i in range(367)]
    fields = {"title": "Published shifts", "scheduled": days[0], "recur": "dates:" + ",".join(days[:-1])}
    task = api.ok("POST", "/v1/tasks", body=fields)
    path = f"/dav/tasks/{task['id']}.ics"
    assert dav(api, "PUT", path, dav(api, "GET", path).body.decode()).status == 204
    too_many = fields["recur"] + "," + days[-1]
    for method, route, body in [("POST", "/v1/tasks", {**fields, "recur": too_many}),
                                ("PATCH", f"/v1/nodes/{task['id']}", {"set_props": {"recur": too_many}})]:
        response = api(method, route, body=body)
        assert response.status == 400 and "366" in response.json()["error"]
    marker = too_many.replace(",", "\\,")
    obj = vtodo("too-many", "Over limit", f"DTSTART;VALUE=DATE:20270101\r\nX-BRAIN-RECUR:{marker}\r\n")
    # A private list marker is never how a calendar client defines recurrence.
    route = "/dav/tasks/too-many.ics"
    assert dav(api, "PUT", route, obj).status == 201
    assert "recur" not in api.ok("GET", "/v1/nodes/ical-uid:too-many")["props"]
    assert dav(api, "PUT", route, obj.replace("END:VTODO", "RRULE:FREQ=WEEKLY\r\nEND:VTODO")).status == 204
    assert api.ok("GET", "/v1/nodes/ical-uid:too-many")["props"]["recur"] == "+1w"
    accepted = dav(api, "PUT", path, obj.replace("UID:too-many", f"UID:{task['id']}"))
    assert accepted.status == 204 and "ETag" not in accepted.headers
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert saved["title"] == "Over limit" and saved["props"]["recur"] == fields["recur"]
    assert not saved["props"].get("ical_extra")


@pytest.mark.parametrize("recur,message", [
    ("dates:", "YYYY-MM-DD"), ("dates:2027-02-29", "real"), ("dates:20261218", "YYYY-MM-DD"),
    ("dates:2026-12-18,2026-12-18", "increasing"), ("dates:2026-12-18,2026-12-04", "increasing"),
    ("dates:2026-12-19", "listed"),
])
def test_date_list_invalid(api, recur, message):
    response = api("POST", "/v1/tasks", body={"title": "bad dates", "scheduled": "2026-12-18", "recur": recur})
    assert response.status == 400 and message in response.json()["error"]


def test_agenda_projects_date_list(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "rounds", "scheduled": "2026-12-18", "recur": DATES,
                                           "tags": ["published-window"]})
    agenda = api.ok("GET", "/v1/agenda?from=2026-12-25&days=60&projections=1&tag=published-window")
    assert [(r["occurs_at"], r["why"]) for d in agenda["dated"] for r in d["tasks"] if r["id"] == task["id"]] == [
        ("2026-12-28", "scheduled"), ("2027-01-09", "scheduled")]
