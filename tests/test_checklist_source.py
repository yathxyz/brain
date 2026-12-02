"""A note supplies steps, not task metadata or authority to read another record."""

import json
import uuid

import psycopg
import pytest

from test_notes import mcp
from test_projection import links, project


def source(api, body, **fields):
    return api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Checklist master", "body": body, **fields})


def test_only_live_held_notes_supply_steps(api):
    project(api, "checklist/org-source.org", {"id": "checklist-projected", "title": "File-only steps"})
    for ref in ("org-id:checklist-projected", api.ok("POST", "/v1/tasks", body={"title": "Not a note"})["id"]):
        response = api("POST", "/v1/tasks", body={"title": "No source", "checklist_source": ref})
        assert (response.status, response.json()["error"]) == (404, "checklist source unavailable")


def test_source_snapshots_and_steps_only(api):
    example = "````md\r\n```\r\n- [x] fenced example\r\n````\r\n"
    note = source(api, "note preamble\r\n" + example + "\r\n    - [ ] code\r\n\r\n"
                  "- [X] first\r\n  1. [ ] nested\r\n> - [x] quoted\r\n- ordinary bullet\r\nafterword")
    task = api.ok("POST", "/v1/tasks", body={"title": "Sourced checklist", "body": "Keep this\r\n- [x] old\r\n" + example,
                                            "due": "2026-09-01", "recur": "+1d", "checklist_source": note["id"][-8:]})
    path = f"/v1/tasks/{task['id']}"
    assert task["revision"] == 1  # The initial binding is part of creation.
    assert task["body"] == "Keep this\r\n- [ ] first\r\n- [ ] nested\r\n- [ ] quoted\r\n" + example
    ticked = task["body"].replace("[ ] first", "[x] first")
    api.ok("PATCH", path, body={"body": ticked})
    edited_note = api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "- [X] corrected\nprose"})
    done = api.ok("PATCH", path, body={"state": "done"})
    assert done["props"]["due"] == "2026-09-02"
    assert done["body"] == "Keep this\r\n- [ ] corrected\r\n" + example
    assert api.ok("GET", f"/v1/nodes/{task['id']}/history")["revisions"][0]["body"] == ticked
    assert api.ok("GET", f"/v1/nodes/{note['id']}")["revision"] == edited_note["revision"]
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "No steps left"})
    applied = api.ok("PATCH", path, body={"apply_checklist": True})
    assert applied["props"] == done["props"] and applied["body"] == "Keep this\r\n" + example
    again = api.ok("PATCH", path, body={"apply_checklist": True})
    assert again["revision"] == applied["revision"]


@pytest.mark.parametrize("body", [None, "- [ ] shared step"])
def test_binding_writes_version_the_task_once_even_when_body_is_unchanged(api, body):
    first, second = (source(api, body or "No checkbox here", title=title)["id"] for title in ("Master A", "Master B"))
    fields = {"body": body} if body is not None else {}
    task = api.ok("POST", "/v1/tasks", body={"title": "Version the binding", **fields})
    path = f"/v1/tasks/{task['id']}"
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    rev = task["revision"]

    def bind(ref, expect, **fields):
        return api.ok("PATCH", path, body={"checklist_source": ref, "expect_revision": expect, **fields})

    def changed(cursor, expected_revision):
        feed = api.ok("GET", f"/v1/changes?after={cursor}")
        assert [(c["op"], c["node"]["id"], c["node"]["revision"]) for c in feed["changes"]] == [
            ("changed", task["id"], expected_revision)]
        assert all(value not in json.dumps(feed) for value in (first, second, "Master A", "Master B", "checklist_source"))
        return feed["cursor"]

    attached = bind(first, rev)
    assert (attached["revision"], attached["body"]) == (rev + 1, body)
    assert bind(first, rev + 1)["revision"] == rev + 1
    cursor = changed(start, rev + 1)

    switched = bind(second, rev + 1)
    assert (switched["revision"], switched["body"]) == (rev + 2, body)
    cursor = changed(cursor, rev + 2)
    stale = api("PATCH", path, body={"checklist_source": None, "expect_revision": rev + 1})
    assert stale.status == 409
    detached = bind(None, rev + 2)
    assert (detached["revision"], detached["body"]) == (rev + 3, body)
    changed(cursor, rev + 3)
    stale = api("PATCH", path, body={"checklist_source": first, "expect_revision": rev + 2})
    assert stale.status == 409
    assert bind(None, rev + 3)["revision"] == rev + 3

    combined = bind(first, rev + 3, title="New task title")
    assert (combined["revision"], combined["title"], combined["body"]) == (rev + 4, "New task title", body)
    history = api.ok("GET", f"/v1/nodes/{task['id']}/history")["revisions"]
    assert [(r["revision"], r["body"]) for r in history] == [(r, body) for r in range(rev + 3, rev - 1, -1)]
    public = json.dumps([attached, switched, detached, combined, history, stale.json()])
    assert all(secret not in public for secret in (first, second, "Master A", "Master B", "checklist_source"))


def test_hard_deletes_cascade_task_but_leave_unavailable_note_binding(cluster, api):
    note = source(api, "- [x] old step")
    fields = {"checklist_source": note["id"], "scheduled": "2027-01-02", "recur": "+1d"}
    first, survivor = (api.ok("POST", "/v1/tasks", body={"title": title, **fields})["id"]
                       for title in ("Purged task", "Surviving task"))
    api.ok("PATCH", f"/v1/tasks/{survivor}", body={"body": "- [x] old step"})
    with psycopg.connect(host=str(cluster["sockets"]), dbname="brain", user="postgres") as conn:
        def bindings():
            return conn.execute("SELECT task_id::text, note_id::text FROM task_checklist_source "
                                "WHERE task_id IN (%s, %s)", (first, survivor)).fetchall()

        assert set(bindings()) == {(first, note["id"]), (survivor, note["id"])}
        # Purge only records created here. Leave the binding rows to their FKs.
        conn.execute("DELETE FROM change WHERE node_id IN (%s, %s)", (first, note["id"]))
        conn.execute("DELETE FROM revision WHERE node_id IN (%s, %s)", (first, note["id"]))
        conn.execute("DELETE FROM identifier WHERE node_id IN (%s, %s)", (first, note["id"]))
        conn.execute("DELETE FROM node WHERE id = %s", (first,))
        assert bindings() == [(survivor, note["id"])]
        conn.execute("DELETE FROM node WHERE id = %s", (note["id"],))
        assert bindings() == [(survivor, None)]
    done = api.ok("PATCH", f"/v1/tasks/{survivor}", body={"state": "done"})
    assert (done["warning"], done["props"]["scheduled"], done["body"]) == (
        "checklist source unavailable", "2027-01-03", "- [ ] old step")


def test_applying_to_indented_task_example_keeps_it_code(api):
    note = source(api, "- [x] real step")
    body = "    - [x] an indented code example"
    task = api.ok("POST", "/v1/tasks", body={"title": "Keep examples", "body": body,
                                             "checklist_source": note["id"]})
    assert task["body"] == body + "\n- [ ] real step"
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": ""})
    cleared = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"apply_checklist": True})
    assert cleared["body"].rstrip("\n") == body


def test_copy_does_not_land_inside_unclosed_task_fence(api):
    note = source(api, "- [x] outside")
    example = "  ```example\n- [x] inside the example"
    task = api.ok("POST", "/v1/tasks", body={"title": "Unclosed code fence", "body": example,
                                             "checklist_source": note["id"]})
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "- [ ] corrected"})
    refreshed = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"apply_checklist": True})
    assert example in refreshed["body"] and "- [ ] corrected" in refreshed["body"] and "outside" not in refreshed["body"]


@pytest.mark.parametrize("inaccessible", ["deleted", "hidden"])
def test_unavailable_source_keeps_steps_without_disclosing_note(api, inaccessible):
    note = source(api, "- [X] previously shared", title=f"Nonpublic master {inaccessible}")
    corrected = f"sensitive new step {inaccessible}"
    task = api.ok("POST", "/v1/tasks", body={"title": "Working copy", "due": "2026-08-15", "recur": "+1d"})
    path = f"/v1/tasks/{task['id']}"
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    api.ok("PATCH", path, body={"checklist_source": note["id"]})
    ticked = api.ok("PATCH", path, token="agents", body={"body": "- [x] previously shared"})
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": f"- [ ] {corrected}", **(
        {"deleted": True} if inaccessible == "deleted" else {"add_tags": ["own"]})})
    # Existing copied steps are task text. Reads never describe the binding, including history and feed.
    for route in (f"/v1/nodes/{task['id']}", f"/v1/nodes/{task['id']}/history", "/v1/tasks?q=Working+copy",
                  "/v1/agenda?from=2026-08-15&days=1", f"/v1/changes?after={start}&kind=task"):
        data = json.dumps(api.ok("GET", route, token="agents"))
        assert all(value not in data for value in (note["id"], note["title"], "checklist_source", corrected))
    for guessed in (note["id"], str(uuid.uuid4())):
        missing = api("PATCH", path, token="agents", body={"checklist_source": guessed})
        assert (missing.status, missing.json()["error"]) == (404, "checklist source unavailable")
    applied = api.ok("PATCH", path, token="agents", body={"apply_checklist": True})
    assert applied == {**ticked, "warning": "checklist source unavailable"}
    done = api.ok("PATCH", f"/v1/nodes/{task['id']}", token="agents", body={"set_props": {"state": "done"}})
    assert (done["warning"], done["body"], done["props"]["due"]) == (applied["warning"], "- [ ] previously shared", "2026-08-16")
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"deleted": False} if inaccessible == "deleted" else {"remove_tags": ["own"]})
    assert api.ok("PATCH", path, token="agents", body={"apply_checklist": True})["body"] == f"- [ ] {corrected}"


@pytest.mark.parametrize("token", ["agents", "tasks"])
def test_repeat_warning_discloses_binding_presence_only(api, token):
    task = api.ok("POST", "/v1/tasks", body={"title": "Same public work", "due": "2026-08-15", "recur": "+1d"})
    path = f"/v1/tasks/{task['id']}"
    # Complete the very same task with ordinary steps, with either of two
    # private sources, and with a source that no longer exists as a live note.
    ordinary = None
    for case in (None, "private A", "private B", "deleted"):
        note = source(api, "- [ ] same step", title=case, tags=["own"] if case != "deleted" else []) if case else None
        api.ok("PATCH", path, body={"due": "2026-08-15", "checklist_source": note["id"] if note else None})
        if case == "deleted":
            api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"deleted": True})
        api.ok("PATCH", path, token=token, body={"body": "- [x] same step"})
        done = api.ok("PATCH", path, token=token, body={"state": "done"})
        assert (done["body"], done["props"]["due"]) == ("- [ ] same step", "2026-08-16")
        # The date, caller, and public task fields are the same. Ignore only
        # the edit counter and clock: a bound repeat differs by one warning.
        observation = {k: v for k, v in done.items() if k not in ("revision", "updated_at")}
        del observation["props"]["last_done"]  # Completion timestamps also come from the clock.
        if note is None:
            assert "warning" not in observation
            ordinary = observation
        else:
            assert observation == {**ordinary, "warning": "checklist source unavailable"}


def test_task_token_cannot_use_a_source_or_resolve_body_links_on_refresh(api):
    target = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Owner-only link target", "tags": ["own"]})
    note = source(api, "- [ ] old")
    task = api.ok("POST", "/v1/tasks", body={"title": "Owner's public work", "due": "2026-08-15",
                                             "recur": "+1d", "checklist_source": note["id"]})
    path = f"/v1/tasks/{task['id']}"
    guessed = f"[private](brain:{target['id']})"
    api.ok("PATCH", path, token="tasks", body={"body": guessed + "\n- [X] old"})
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "- [x] new"})
    for method, route, fields in [("POST", "/v1/tasks", {"title": "x", "checklist_source": note["id"]}),
                                  ("PATCH", path, {"checklist_source": note["id"]}), ("PATCH", path, {"apply_checklist": True})]:
        assert api(method, route, token="tasks", body=fields).status == 400
    done = api.ok("PATCH", path, token="tasks", body={"state": "done"})
    assert done["warning"] == "checklist source unavailable" and done["body"] == guessed + "\n- [ ] old"
    # An implicit refresh must not run a suppressed body edit again under the owner's clearance.
    advanced = api.ok("PATCH", path, body={"body": done["body"], "state": "done"})
    assert advanced["body"] == guessed + "\n- [ ] new" and links(api, task["id"], "links_to") == []
    detached = api.ok("PATCH", path, body={"checklist_source": None})
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "- [ ] another"})
    assert api.ok("PATCH", path, body={"state": "done"})["body"] == detached["body"]


def test_generic_props_cannot_create_a_checklist_binding(api):
    note = source(api, "- [ ] owner copy", tags=["own"])
    task = api.ok("POST", "/v1/nodes", body={"kind": "task", "title": "Private source on public work", "checklist_source": note["id"]})
    assert task["body"] == "- [ ] owner copy" and note["id"] not in json.dumps(task)
    prop = {"checklist_source": note["id"]}
    for method, route, data in [("POST", "/v1/nodes", {"kind": "task", "title": "No spoof", "props": prop}),
                                ("POST", "/v1/tasks", {"title": "No spoof", "props": prop}),
                                ("PATCH", f"/v1/tasks/{task['id']}", {"set_props": prop}),
                                ("PATCH", f"/v1/nodes/{task['id']}", {"props": prop}),
                                ("PATCH", f"/v1/nodes/{task['id']}", {"set_props": prop})]:
        refused = api(method, route, token="agents", body=data)
        assert refused.status == 400 and note["id"] not in json.dumps(refused.json())


def test_mcp_attach_and_apply_now(api):
    note = source(api, "- [x] mow")
    task = api.ok("POST", "/v1/tasks", body={"title": "MCP checklist"})
    assert not mcp(api, "brain_task", id=task["id"], checklist_source=note["id"])[0]
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["body"] == "- [ ] mow"
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "- [ ] mulch"})
    assert not mcp(api, "brain_task", id=task["id"], apply_checklist=True)[0]
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["body"] == "- [ ] mulch"
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"add_tags": ["own"]})
    error, answer = mcp(api, "brain_task", id=task["id"], apply_checklist=True)
    assert not error and "checklist source unavailable" in answer and note["id"] not in answer


def test_template_refresh_retracts_only_disappearing_body_edges(api):
    refs = [api.ok("POST", "/v1/tasks", body={"title": title}) for title in ("Keep prose", "Old step", "Copied only")]
    keep, old, new = refs
    note = source(api, f"- [ ] [new](task:{new['number']})")
    prose = f"See [keep](brain:{keep['id']})"
    task = api.ok("POST", "/v1/tasks", body={"title": "Steps with links", "body": prose + "\n"
                     + f"- [x] [also keep](task:{keep['number']}) [obsolete](task:{old['number']})"})
    assert links(api, task["id"], "links_to") == sorted([keep["title"], old["title"]])
    path = f"/v1/tasks/{task['id']}"
    api.ok("PATCH", path, body={"checklist_source": note["id"]})
    # Same destination under a different spelling survives. Don't resolve copied-only text.
    assert links(api, task["id"], "links_to") == [keep["title"]]
    api.ok("PATCH", path, body={"body": prose + f"\n- [x] [old](brain:{old['id']})"})
    api.ok("PATCH", path, body={"apply_checklist": True})
    assert links(api, task["id"], "links_to") == [keep["title"]]
    # A weaker writer must preserve an obsolete edge above their trust.
    api.ok("PATCH", path, body={"body": f"- [x] [old](task:{old['number']})"})
    api.ok("PATCH", path, token="agents", body={"apply_checklist": True})
    assert links(api, task["id"], "links_to") == [old["title"]]


def test_extending_finished_list_refreshes_source_not_final_completion(api):
    note = source(api, "- [ ] original")
    task = api.ok("POST", "/v1/tasks", body={"title": "Published shift", "scheduled": "2026-12-31",
                                            "recur": "dates:2026-12-31", "checklist_source": note["id"]})
    path = f"/v1/tasks/{task['id']}"
    api.ok("PATCH", path, body={"body": "- [x] original"})
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "- [x] correction"})
    closed = api.ok("PATCH", path, body={"state": "done"})
    assert closed["date_list_ended"] and closed["body"] == "- [x] original"
    resumed = api.ok("PATCH", path, body={"recur": "dates:2026-12-31,2027-01-04"})
    assert (resumed["props"]["scheduled"], resumed["body"]) == ("2027-01-04", "- [ ] correction")
