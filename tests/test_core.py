"""The v1 surface the deployed clients rely on, so later changes keep it."""

import urllib.parse

import pytest

import brain_server
from conftest import HIDING


def test_whoami_and_the_tags_that_hide(api):
    assert api.ok("GET", "/v1/whoami")["trust"] == "owner"
    assert list(api.ok("GET", "/v1/whoami")["hiding"]) == ["log", "own", "prv", "roam"]
    agent = api.ok("GET", "/v1/whoami", token="agents")
    # A caller is told of the hiding tags it may use, and of no other.
    assert agent["trust"] == "agent"
    assert agent["hiding"] == {"log": "the owner and the agents", "prv": "the owner and the agents"}
    assert api.ok("GET", "/v1/whoami", token="chatbots")["hiding"] == {}
    assert api.ok("GET", "/v1/kinds", token="agents")["hiding"] == agent["hiding"]
    # Tags are no records: there is no kind for one, and no relation to one.
    kinds = api.ok("GET", "/v1/kinds")
    assert "tag" not in str([k["name"] for k in kinds["kinds"]]) and "tagged" not in str(kinds)
    assert api("GET", "/v1/whoami", token=None).status == 401


def test_a_record_is_open_unless_a_tag_hides_it(api):
    made = {}
    for name, tags in (("open", []), ("topic", ["zeta", "Health"]), ("prv", ["prv", "zeta"]),
                       ("own", ["own"]), ("both", ["prv", "own"])):
        made[name] = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": f"Hiding wqz {name}", "tags": tags})
    # Tags are stored in lower case, sorted; one that hides nothing is a label and no more.
    assert made["topic"]["tags"] == ["health", "zeta"]

    def seen(token):
        found = api.ok("GET", "/v1/search?q=hiding+wqz&limit=50", token=token)["results"]
        return {r["title"].split()[-1] for r in found}

    assert seen("owner") == {"open", "topic", "prv", "own", "both"}
    assert seen("agents") == {"open", "topic", "prv"}
    assert seen("chatbots") == seen("laptop") == {"open", "topic"}
    # What is hidden is as absent as what is not there, to reads and to writes.
    for name in ("own", "both"):
        assert api("GET", f"/v1/nodes/{made[name]['id']}", token="agents").status == 404
        assert api("PATCH", f"/v1/nodes/{made[name]['id']}", token="agents", body={"title": "x"}).status == 404
    assert api("GET", f"/v1/nodes/{made['prv']['id']}", token="chatbots").status == 404
    # No caller writes under a tag it could not read back, on a new record or an old one.
    assert api("POST", "/v1/nodes", token="chatbots", body={"kind": "note", "title": "x", "tags": ["prv"]}).status == 403
    assert api("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "x", "tags": ["own"]}).status == 403
    assert api("PATCH", f"/v1/nodes/{made['open']['id']}", token="laptop", body={"add_tags": ["prv"]}).status == 403
    # A hiding tag is one whatever its case.
    shouted = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Hiding wqz shouted", "tags": ["OWN"]})
    assert shouted["tags"] == ["own"] and "shouted" not in seen("agents")


def test_identifier_conflict_is_the_same_for_visible_and_hidden_holders(api):
    ident = {"scheme": "doi", "value": "10.1000/private-reference"}
    api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Original", "tags": ["own"],
                                     "identifiers": [ident]})
    for token in ("owner", "laptop"):
        target = api.ok("POST", "/v1/nodes", token=token, body={"kind": "note", "title": "Different record"})
        refused = api("PATCH", f"/v1/nodes/{target['id']}", token=token,
                      body={"title": "Edited record", "identifiers": [ident]})
        assert refused.status == 409
        assert refused.json() == {"error": "identifier already exists: doi:10.1000/private-reference"}


def test_duplicate_live_edge_reports_the_submitted_endpoints_type_and_key(api):
    src = api.ok("POST", "/v1/tasks", body={"title": "Source of link"})
    dst = api.ok("POST", "/v1/tasks", body={"title": "Destination of link"})
    edge = {"src": f"task:{src['number']}", "dst": dst["id"], "type": "links_to", "key": "section 2"}
    saved = api.ok("POST", "/v1/edges", body=edge)
    duplicate = api("POST", "/v1/edges", body=edge)
    assert duplicate.status == 409
    assert duplicate.json() == {
        "error": f"live edge already exists: {edge['src']} links_to {edge['dst']} (key 'section 2')"}
    api.ok("POST", f"/v1/edges/{saved['id']}/retract")
    assert api.ok("POST", "/v1/edges", body=edge)["id"] != saved["id"]


def test_duplicate_inline_link_reports_the_submitted_link(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Inline link target"})
    link = {"to": f"task:{task['number']}", "type": "links_to"}
    refused = api("POST", "/v1/nodes", body={"kind": "note", "links": [link, link]})
    assert refused.status == 409
    assert refused.json() == {"error": f"duplicate link to {link['to']}: links_to (key '')"}


def test_tags_change_whole_or_by_parts(api):
    note = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "memory", "title": "Tag parts jhw are kept", "tags": "a b"})
    assert note["tags"] == ["a", "b"]
    ref = f"/v1/nodes/{note['id']}"
    assert api.ok("PATCH", ref, token="agents", body={"add_tags": ["c", "a"], "remove_tags": ["b"]})["tags"] == ["a", "c"]
    assert api.ok("PATCH", ref, token="agents", body={"tags": ":x:y:"})["tags"] == ["x", "y"]
    assert api.ok("PATCH", ref, token="agents", body={"tags": []})["tags"] == []
    assert api("PATCH", ref, token="agents", body={"tags": ["a"], "add_tags": ["b"]}).status == 400
    for bad in ("two words", "a:b", "+plus", "-minus", ".dot", "x" * 65, "(paren)", 'quo"te', "com,ma"):
        refused = api("PATCH", ref, token="agents", body={"tags": [bad]})
        assert refused.status == 400 and "tags is a list of tags" in refused.json()["error"], bad
    assert api("PATCH", ref, token="agents", body={"tags": [7]}).status == 400
    # Any script is a tag; so is a word with a sign inside it.
    assert api.ok("PATCH", ref, token="agents", body={"tags": ["Υγεία", "follow-up", "@home"]})["tags"] == \
        ["@home", "follow-up", "υγεία"]
    # Each change is a revision that says what the tags were.
    history = api.ok("GET", f"{ref}/history")["revisions"]
    assert {("a", "b"), ("a", "c"), ("x", "y")} <= {tuple(r["tags"]) for r in history}


def test_a_hiding_tag_is_dropped_with_owner_trust(api):
    """A guard against a slip, not against a cleared agent that means it: the
    agent reads the record, so it could copy it out."""
    note = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "Seatbelt kpf", "tags": ["prv", "t"]})
    ref = f"/v1/nodes/{note['id']}"
    refused = api("PATCH", ref, token="agents", body={"remove_tags": ["prv"]})
    assert refused.status == 403 and "owner trust" in refused.json()["error"]
    # A whole list of tags is the record's other tags: leaving the hiding one
    # out of it opens nothing, whoever sends it.
    assert api.ok("PATCH", ref, token="agents", body={"tags": ["t2"]})["tags"] == ["prv", "t2"]
    assert api.ok("PATCH", ref, token="agents", body={"tags": []})["tags"] == ["prv"]
    assert api.ok("PATCH", ref, body={"tags": ["t"]})["tags"] == ["prv", "t"]
    assert api("GET", ref, token="chatbots").status == 404
    # Its other tags are the agent's to change, and it may hide more.
    assert api.ok("PATCH", ref, token="agents", body={"remove_tags": ["t"], "add_tags": ["u"]})["tags"] == ["prv", "u"]
    # The owner opens it by naming the tag.
    assert api.ok("PATCH", ref, body={"remove_tags": ["prv"]})["tags"] == ["u"]
    assert api.ok("GET", ref, token="chatbots")["title"] == "Seatbelt kpf"
    assert api.ok("PATCH", ref, token="agents", body={"add_tags": ["prv"]})["tags"] == ["prv", "u"]
    # The same holds for a task, which an agent otherwise changes whoever made it.
    task = api.ok("POST", "/v1/tasks", body={"title": "Seatbelt kpf task", "tags": ["prv"]})
    refused = api("PATCH", f"/v1/tasks/{task['id']}", token="agents", body={"remove_tags": ["prv"]})
    assert refused.status == 403 and "owner trust" in refused.json()["error"]
    assert api.ok("PATCH", f"/v1/tasks/{task['id']}", token="tasks", body={"tags": ["x"]})["tags"] == ["prv", "x"]
    assert api.ok("PATCH", f"/v1/tasks/{task['id']}", token="tasks", body={"remove_tags": ["prv"]})["tags"] == ["x"]


def test_a_tag_is_one_however_it_is_typed(api):
    """A tag that looks like one that hides a record is that tag."""
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Typed kpf", "tags": ["ＰＲＶ", "Cafe\u0301", "caf\u00e9"]})
    assert note["tags"] == ["caf\u00e9", "prv"]
    assert api("GET", f"/v1/nodes/{note['id']}", token="chatbots").status == 404
    assert [r["id"] for r in api.ok("GET", "/v1/search?q=" + urllib.parse.quote("tag:CAFE\u0301 kind:note"))["results"]] == [note["id"]]
    for unseen in ("prv\u200b", "a\u00a0b", "\u202eprv"):
        refused = api("POST", "/v1/nodes", body={"kind": "note", "title": "Typed kpf 2", "tags": [unseen]})
        assert refused.status == 400, unseen


def test_add_search_edit(api):
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "core test note", "tags": ["prv"]})
    assert any(r["id"] == note["id"] for r in api.ok("GET", "/v1/search?q=core+test+note")["results"])
    changed = api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"title": "core test note 2", "expect_revision": 1})
    assert changed["revision"] == 2
    stale = api("PATCH", f"/v1/nodes/{note['id']}", body={"title": "x", "expect_revision": 1})
    assert stale.status == 409


@pytest.mark.parametrize(("route", "key"), [("nodes", "expect_revision"), ("tasks", "expect_revision"),
                                           ("tasks", "base_revision")])
def test_single_patch_null_revision_means_unconditional(api, route, key):
    path = "/v1/" + route
    record = api.ok("POST", path, body={"title": "Before revision check", **({"kind": "note"} if route == "nodes" else {})})
    path += "/" + record["id"]
    refused = api("PATCH", path, body={"title": "Refused", key: True})
    assert refused.status == 400 and key in refused.json()["error"]
    changed = api.ok("PATCH", path, body={"title": "Unconditional change", key: None})
    assert changed["title"] == "Unconditional change" and changed["revision"] == record["revision"] + 1


@pytest.mark.parametrize(("route", "field"), [("tasks", "identifiers"), ("tasks", "links"), ("nodes", "links")])
def test_single_create_accepts_empty_object_as_empty_list(api, route, field):
    body = {"title": "Empty collection", field: {}}
    if route == "nodes":
        body["kind"] = "note"
    made = api.ok("POST", "/v1/" + route, body=body)
    shown = api.ok("GET", "/v1/nodes/" + made["id"])
    assert shown["links"] == [] and all(i["scheme"] == "task" for i in shown["identifiers"])


def test_messages_only_on_request(api):
    api.ok("POST", "/v1/sessions", body={"harness": "claude", "id": "core-s1", "tags": ["prv"],
                                          "messages": [{"id": "m1", "role": "user", "body": "imported chatter"}]})
    # What is said later is kept as the session is, whatever the later import says.
    api.ok("POST", "/v1/sessions", body={"harness": "claude", "id": "core-s1",
                                          "messages": [{"id": "m2", "role": "user", "body": "imported afterthought"}]})
    [later] = api.ok("GET", "/v1/search?q=imported+afterthought&kind=message")["results"]
    assert later["tags"] == ["prv"]
    assert not api.ok("GET", "/v1/search?q=imported+afterthought&kind=message", token="chatbots")["results"]
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "written after chatter"})
    kinds = {r["kind"] for r in api.ok("GET", "/v1/recent?limit=50")["results"]}
    assert "message" not in kinds and note["id"] in {r["id"] for r in api.ok("GET", "/v1/recent")["results"]}
    assert all(r["kind"] == "message" for r in api.ok("GET", "/v1/recent?kind=message")["results"])
    assert api.ok("GET", "/v1/recent?kind=message")["results"]
    assert not api.ok("GET", "/v1/search?q=imported+chatter")["results"]
    assert api.ok("GET", "/v1/search?q=imported+chatter&kind=message")["results"]


def test_a_read_only_token_reads_and_nothing_else(api):
    private = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "read-only tokens see what they are cleared for", "tags": ["own"]})
    assert api.ok("GET", f"/v1/nodes/{private['id']}", token="reader")["title"] == "read-only tokens see what they are cleared for"
    assert api.ok("GET", "/v1/whoami", token="reader")["token"] == "reader"
    for method, path in (("POST", "/v1/nodes"), ("PATCH", f"/v1/nodes/{private['id']}"), ("POST", "/v1/edges"),
                         ("POST", "/v1/edges/x/retract"), ("POST", "/v1/tasks"), ("PATCH", "/v1/tasks/task:1"),
                         ("POST", "/v1/sessions"), ("POST", "/v1/projection"), ("POST", "/mcp"),
                         ("GET", "/dav/"), ("PROPFIND", "/dav/"), ("REPORT", "/dav/tasks/"),
                         ("PUT", "/dav/tasks/x.ics"), ("DELETE", "/dav/tasks/x.ics"), ("POST", "/v1/tag")):
        refused = api(method, path, token="reader", body={} if method in ("POST", "PATCH", "PUT") else None)
        assert refused.status == 403, (method, path, refused.status)
    assert api.ok("GET", f"/v1/nodes/{private['id']}")["revision"] == 1


def test_a_token_cleared_for_one_hiding_tag_sees_past_no_other(api):
    api.ok("POST", "/v1/projection", token="projector", body={
        "path": "n/sub.org", "tags": ["roam"], "notes": [{"id": "n-sub", "title": "Subscope vbq note"}]})
    private = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Subscope vbq secret", "tags": ["own"]})
    api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Subscope vbq public"})
    # A record under two hiding tags needs both.
    api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Subscope vbq doubly", "tags": ["roam", "prv"]})
    seen = {r["title"] for r in api.ok("GET", "/v1/titles?q=subscope+vbq", token="notes-reader")["results"]}
    assert seen == {"Subscope vbq note", "Subscope vbq public"}
    assert api.ok("GET", "/v1/nodes/org-id:n-sub", token="notes-reader")["tags"] == ["roam"]
    assert api("GET", f"/v1/nodes/{private['id']}", token="notes-reader").status == 404
    assert list(api.ok("GET", "/v1/whoami", token="notes-reader")["hiding"]) == ["roam"]
    # What the owner alone sees stays out of every other read too.
    api.ok("POST", "/v1/tasks", body={"title": "Subscope vbq errand", "tags": ["own"]})
    for path, rows in (("/v1/search?q=subscope+vbq", "results"), ("/v1/recent?limit=200", "results"),
                       ("/v1/tasks?state=all", "tasks"), ("/v1/changes?limit=1000", "changes")):
        answer = api.ok("GET", path, token="notes-reader")
        assert answer[rows], path
        assert "vbq secret" not in str(answer) and "vbq errand" not in str(answer), path


def test_a_task_token_is_for_the_task_routes_and_nothing_else(api):
    # It writes with its own trust: here the owner's, on a task an agent made and on one of its own.
    theirs = api.ok("POST", "/v1/tasks", token="agents", body={"title": "Task token qjx agent's", "tags": ["prv"]})
    assert theirs["trust"] == "agent"
    dated = api.ok("PATCH", f"/v1/tasks/task:{theirs['number']}", token="tasks",
                   body={"scheduled": "2026-11-12", "base_revision": theirs["revision"]})
    assert (dated["trust"], dated["props"]["scheduled"], dated["updated_by_title"]) == ("agent", "2026-11-12", "Yanni")
    mine = api.ok("POST", "/v1/tasks", token="tasks", body={"title": "Task token qjx own", "tags": ["prv", "infra"], "state": "next"})
    assert (mine["trust"], mine["tags"], mine["created_by_title"]) == ("owner", ["infra", "prv"], "Yanni")
    assert api.ok("PATCH", f"/v1/tasks/{mine['id']}", token="tasks", body={"state": "done"})["props"]["state"] == "done"
    titles = {t["title"] for t in api.ok("GET", "/v1/tasks?q=qjx&state=all", token="tasks")["tasks"]}
    assert titles == {"Task token qjx agent's", "Task token qjx own"}
    assert "next" in api.ok("GET", "/v1/agenda", token="tasks")

    # Its clearance holds on the task routes as anywhere.
    private = api.ok("POST", "/v1/tasks", body={"title": "Task token qjx errand", "tags": ["own"]})
    assert api("POST", "/v1/tasks", token="tasks", body={"title": "x", "tags": ["own"]}).status == 403
    assert api("PATCH", f"/v1/tasks/{private['id']}", token="tasks", body={"state": "done"}).status == 404
    assert api("PATCH", f"/v1/tasks/{mine['id']}", token="tasks", body={"add_tags": ["own"]}).status == 403
    assert "qjx errand" not in str(api.ok("GET", "/v1/tasks?state=all&limit=500", token="tasks"))

    # It writes a task's own fields: nothing that reaches another record or is another writer's fact.
    memory = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Task token qjx memory", "tags": ["prv"]})
    for more in ({"links": [{"type": "supersedes", "to": memory["id"]}]}, {"identifiers": [{"scheme": "org-id", "value": "qjx"}]},
                 {"props": {"source": "x"}}, {"client_id": "qjx-1"}, {"kind": "memory"}):
        refused = api("POST", "/v1/tasks", token="tasks", body={"title": "x", "tags": ["prv"], **more})
        assert refused.status == 400 and "own fields" in refused.json()["error"], more
    for more in ({"identifiers": [{"scheme": "org-id", "value": "qjx"}]}, {"set_props": {"source": "x"}},
                 {"occurred_at": "2026-11-11T10:00:00Z"}, {"links": []}):
        refused = api("PATCH", f"/v1/tasks/{mine['id']}", token="tasks", body={"title": "y", **more})
        assert refused.status == 400 and "own fields" in refused.json()["error"], more
    assert api.ok("GET", f"/v1/nodes/{mine['id']}")["title"] == "Task token qjx own"
    assert not [link for link in api.ok("GET", f"/v1/nodes/{memory['id']}")["links"]]
    # A record that is not a task is as absent to it as one that is not there.
    for ref in (memory["id"], memory["id"][-8:], "org-id:no-such-qjx", "ffffffff"):
        refused = api("PATCH", f"/v1/tasks/{ref}", token="tasks", body={"state": "done"})
        assert (refused.status, refused.json()["error"]) == (404, f"no task {ref} within your clearance"), ref
    assert api("PATCH", f"/v1/tasks/{memory['id']}", body={"state": "done"}).status == 400
    assert api("POST", "/v1/tasks", body={"title": "x", "identifiers": 7}).status == 400

    # Every other route refuses it, reads included.
    for method, path in (("GET", "/v1/whoami"), ("GET", "/v1/search?q=qjx"), ("GET", "/v1/titles?q=qjx"),
                         ("GET", "/v1/recent"), ("GET", "/v1/wake"), ("GET", "/v1/changes"),
                         ("GET", f"/v1/nodes/{mine['id']}"), ("GET", f"/v1/nodes/{mine['id']}/history"),
                         ("POST", "/v1/nodes"), ("PATCH", f"/v1/nodes/{mine['id']}"), ("POST", "/v1/edges"),
                         ("POST", "/v1/edges/x/retract"), ("POST", "/v1/sessions"), ("POST", "/v1/projection"),
                         ("POST", "/v1/tag"), ("POST", "/mcp"), ("GET", "/dav/"), ("PROPFIND", "/dav/"),
                         ("REPORT", "/dav/tasks/"), ("PUT", "/dav/tasks/x.ics"), ("DELETE", "/dav/tasks/x.ics")):
        refused = api(method, path, token="tasks", body={} if method in ("POST", "PATCH", "PUT") else None)
        assert refused.status == 403, (method, path, refused.status)
    assert api.ok("GET", f"/v1/nodes/{mine['id']}")["props"]["state"] == "done"


def test_a_note_token_finds_opens_and_writes_held_notes(api):
    target = api.ok("POST", "/v1/tasks", body={"title": "Note token vqj link target", "tags": ["prv"]})
    hidden = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Note token vqj hidden", "tags": ["own"]})
    body = f"[visible](brain:{target['id']}) [hidden](brain:{hidden['id']})"
    note = api.ok("POST", "/v1/nodes", token="notes",
                  body={"kind": "note", "title": "Note token vqj held", "body": body, "tags": ["prv"]})
    assert (note["kind"], note["trust"], note["created_by_title"]) == ("note", "owner", "Yanni")
    assert (note["body"], note["tags"], note["props"], note["identifiers"]) == (body, ["prv"], {}, [])
    assert [link["id"] for link in note["links"]] == [target["id"]]

    path = f"/v1/nodes/{note['id']}"
    assert api.ok("GET", path, token="notes")["revision"] == note["revision"]
    for query in ("kind=note&limit=1", "q=vqj&kind=note"):
        results = api.ok("GET", f"/v1/titles?{query}", token="notes")["results"]
        assert [row["id"] for row in results] == [note["id"]]

    changes = {"title": "Edited note token vqj", "body": "No links now", "tags": ["prv", "infra"],
               "expect_revision": note["revision"]}
    assert api("PATCH", path, token="agent-notes", body=changes).status == 403
    assert api("PATCH", path, token="notes", body={**changes, "tags": ["own"]}).status == 403
    edited = api.ok("PATCH", path, token="notes", body=changes)
    assert (edited["title"], edited["body"], edited["tags"], edited["links"]) == (
        changes["title"], changes["body"], ["infra", "prv"], [])
    assert edited["revision"] == note["revision"] + 1
    stale = api("PATCH", path, token="notes", body={**changes, "body": body})
    assert stale.status == 409 and "revision" in stale.json()["error"]
    assert api.ok("GET", path, token="notes")["body"] == changes["body"]
    assert api.ok("GET", path)["links"] == []

    hidden_path = f"/v1/nodes/{hidden['id']}"
    assert api("GET", hidden_path, token="notes").status == 404
    assert api("PATCH", hidden_path, token="notes", body={**changes, "expect_revision": hidden["revision"]}).status == 404
    assert api("POST", "/v1/nodes", token="notes", body={"kind": "note", "title": "x", "tags": ["own"]}).status == 403


def test_a_note_token_only_writes_a_held_notes_own_fields(api):
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Held note for scope test"})
    task = api.ok("POST", "/v1/tasks", body={"title": "Task beside the held note"})
    projected = api.ok("POST", "/v1/projection", token="projector", body={
        "path": "note-token.org", "tags": ["prv"], "notes": [{"id": "note-token-file", "title": "Note kept in a file"}],
    })
    file_id = projected["notes"]["note-token-file"]
    path = f"/v1/nodes/{note['id']}"
    changed = {"title": "Should not change", "expect_revision": note["revision"]}
    new = {"kind": "note", "title": "Should not be added"}
    for kind in ("task", "memory", None):
        refused = api("POST", "/v1/nodes", token="notes", body={**new, "kind": kind})
        assert refused.status == 400 and "kind note" in refused.json()["error"]
    for extra in ({"deleted": True}, {"trust": "agent"}, {"sources": []}, {"props": {"sources": []}},
                  {"set_props": {"sources": ["test.org"]}}, {"add_tags": ["other"]},
                  {"identifiers": [{"scheme": "org-id", "value": "not-this-note"}]},
                  {"identifiers": [{"scheme": "doi", "value": "not-this-note"}]},
                  {"links": [{"type": "links_to", "to": task["id"]}]}):
        for method, route, fields in (("POST", "/v1/nodes", new), ("PATCH", path, changed)):
            refused = api(method, route, token="notes", body={**fields, **extra})
            assert refused.status == 400 and "own fields" in refused.json()["error"], (method, extra)
    refused = api("PATCH", path, token="notes", body={**changed, "kind": "memory"})
    assert refused.status == 400 and "own fields" in refused.json()["error"]
    for fields in ({}, {"expect_revision": None}, {"expect_revision": True}, {"expect_revision": "1"}):
        refused = api("PATCH", path, token="notes", body={"title": changed["title"], **fields})
        assert refused.status == 400 and "expect_revision" in refused.json()["error"], fields
    for ref, status in ((task["id"], 404), (file_id, 409)):
        other_path = f"/v1/nodes/{ref}"
        other = api.ok("GET", other_path, token="notes")
        refused = api("PATCH", other_path, token="notes", body={**changed, "expect_revision": other["revision"]})
        assert refused.status == status and set(refused.json()) == {"error"}
        assert api.ok("GET", other_path)["title"] == other["title"]
    assert api.ok("GET", path) == note


def test_a_note_token_has_no_other_routes(api):
    path = "/v1/nodes/ffffffff"
    for method, route in (
            ("GET", "/v1/whoami"), ("GET", "/v1/kinds"), ("GET", "/v1/resolve"), ("GET", "/v1/search?q=*"),
            ("GET", "/v1/recent"), ("GET", "/v1/wake"), ("GET", f"{path}/history"), ("GET", "/v1/changes"),
            ("GET", "/v1/agenda"), ("GET", "/v1/tasks"), ("POST", "/v1/tasks"), ("POST", "/v1/tasks/batch"),
            ("PATCH", "/v1/tasks/ffffffff"), ("POST", "/v1/tag"), ("POST", "/v1/edges"),
            ("POST", "/v1/edges/x/retract"), ("POST", "/v1/sessions"), ("POST", "/v1/projection"), ("POST", "/mcp")):
        refused = api(method, route, token="notes", body={} if method in ("POST", "PATCH") else None)
        assert refused.status == 403 and set(refused.json()) == {"error"}, (method, route)
    # CalDAV and unsupported HTTP methods answer in their own formats, as for tasks.
    for method, route, status in (("PROPFIND", "/dav/", 403), ("DELETE", path, 405)):
        refused = api(method, route, token="notes")
        tasks = api(method, route, token="tasks")
        assert refused.status == tasks.status == status
        assert refused.headers.get_content_type() == tasks.headers.get_content_type()


@pytest.fixture(scope="module")
def task_ref_collisions(service, cluster):
    # Supply UUIDs explicitly: neither random generation nor insertion order
    # should decide whether the resolver sees colliding task and non-task rows.
    database = {"database": f"host={cluster['sockets']} dbname=brain user=brain"}
    with brain_server.connect(database) as conn, conn.transaction(), conn.cursor() as cur:
        brain_server.set_context(cur, {"hiding": HIDING}, brain_server.SYSTEM_ACTOR,
                                 list(HIDING), "owner", "task-ref-tests")
        cur.execute("""
            INSERT INTO node (id, kind, title, props, tags) VALUES
            ('11111111-0000-7000-8000-0000b1c2d3e4', 'note', 'Mixed first', '{}', '{}'),
            ('22222222-0000-7000-8000-0000b1c2d3e4', 'note', 'Mixed second', '{}', '{}'),
            ('33333333-0000-7000-8000-0000b1c2d3e4', 'task', 'Mixed task', '{"state":"todo"}', '{}'),
            ('44444444-0000-7000-8000-0000b1c2d3e4', 'task', 'Hidden task', '{"state":"todo"}', '{own}'),
            ('11111111-0000-7000-8000-0000b1c2d3e5', 'note', 'Only notes first', '{}', '{}'),
            ('22222222-0000-7000-8000-0000b1c2d3e5', 'note', 'Only notes second', '{}', '{}'),
            ('11111111-0000-7000-8000-0000b1c2d3e6', 'task', 'Only tasks first', '{"state":"todo"}', '{}'),
            ('22222222-0000-7000-8000-0000b1c2d3e6', 'task', 'Only tasks second', '{"state":"todo"}', '{}')
        """)
        cur.execute("INSERT INTO identifier (scheme, value, node_id) VALUES"
                    " ('doi', 'task-ref-collision', '11111111-0000-7000-8000-0000b1c2d3e5')")


def test_task_token_short_ref_counts_only_visible_tasks(api, task_ref_collisions):
    ref = "b1c2d3e4"
    path = f"/v1/tasks/{ref}"
    assert api("GET", f"/v1/nodes/{ref}", token="agents").status == 409
    assert api("PATCH", path, body={"title": "Ambiguous"}).status == 409
    patched = api.ok("PATCH", path, token="tasks", body={"title": "Patched by suffix"})
    assert patched["id"] == "33333333-0000-7000-8000-0000b1c2d3e4"
    result = api.ok("POST", "/v1/tasks/batch", token="tasks", body={"operations": [
        {"op": "set", "ref": ref, "title": "Set by suffix"}, {"op": "done", "ref": ref},
    ]})["results"]
    assert [row["number"] for row in result] == [patched["number"]] * 2
    assert all(row["title"] == "Set by suffix" for row in result)
    assert result[1]["props"]["state"] == "done"
    assert api("PATCH", "/v1/tasks/b1c2d3e6", token="tasks", body={"state": "done"}).status == 409


def test_task_token_non_task_refs_answer_as_missing(api, task_ref_collisions):
    # For each spelling, both an existing non-task and a missing ref return
    # just the same 404 shape, with the submitted spelling echoed back.
    for ref in ("b1c2d3e5", "b1c2d3e7", "11111111-0000-7000-8000-0000b1c2d3e5",
                "11111111-0000-7000-8000-0000b1c2d3e7", "doi:task-ref-collision", "doi:task-ref-absent"):
        error = f"no task {ref} within your clearance"
        reply = api("PATCH", f"/v1/tasks/{ref}", token="tasks", body={"state": "done"})
        assert (reply.status, reply.json()) == (404, {"error": error}), ref
        for operation in ({"op": "set", "state": "done"}, {"op": "done"}):
            reply = api("POST", "/v1/tasks/batch", token="tasks", body={"operations": [{**operation, "ref": ref}]})
            assert (reply.status, reply.json()) == (404, {"error": f"line 1: {error}"}), (operation, ref)


def test_startup_refuses_a_token_that_cannot_be_what_it_says(cluster, service, tmp_path):
    def refused(token):
        file = tmp_path / "bad.token"
        file.write_text("x" * 40)
        config = {"database": f"host={cluster['sockets']} dbname=brain user=brain", "hiding": {"prv": "some"},
                  "tokens": {"bad": {**token, "actor": {"kind": "agent", "name": "bad@test"}, "file": str(file)}}}
        with pytest.raises(SystemExit) as stop:
            brain_server.load_callers(config)
        return str(stop.value)

    # A clearance names tags that hide; one that hides nothing is a slip in the configuration.
    assert "hide nothing" in refused({"clearance": ["prv", "own"], "trust": "external"})
    assert "read-only" in refused({"clearance": [], "trust": "owner", "projector": True, "readOnly": True})
    assert "task token" in refused({"clearance": [], "trust": "owner", "tasks": True, "readOnly": True})
    assert "task token" in refused({"clearance": [], "trust": "owner", "tasks": True, "projector": True})
    for other in ("tasks", "readOnly", "projector"):
        assert "note token" in refused({"clearance": [], "trust": "owner", "notes": True, other: True})
    for other in ("notes", "tasks", "readOnly", "projector"):
        assert "review token" in refused({"clearance": [], "trust": "owner", "reviews": True, other: True})
    for other in ("reviews", "notes", "tasks", "readOnly", "projector"):
        assert "acknowledging token" in refused({"clearance": [], "trust": "owner", "acknowledge": True, other: True})
    assert "owner trust" in refused({"clearance": [], "trust": "agent", "acknowledge": True})


def test_titles_finds_by_name(api):
    def found(q, token="owner", **more):
        query = "&".join(f"{key}={value}" for key, value in {"q": q, "limit": 50, **more}.items())
        return [(r["kind"], r["title"], r["alias"]) for r in api.ok("GET", f"/v1/titles?{query}", token=token)["results"]]

    for kind, title, tags, props in (
            ("note", "Zyx growth cone", ["own"], {"aliases": ["Zyx pathfinding", "100%_zyx"]}),
            ("note", "Zyx", ["prv"], {}),
            ("task", "Read the zyx growth paper", ["prv"], {"state": "todo"}),
            ("memory", "A cone is not a zyx", ["prv", "infra"], {})):
        api.ok("POST", "/v1/nodes", body={"kind": kind, "title": title, "tags": tags, "props": props})
    # Any order, any case, part of a word; a name that starts with what was typed first, then shorter names.
    assert found("zyx") == [("note", "Zyx", None), ("note", "Zyx growth cone", None),
                            ("memory", "A cone is not a zyx", None), ("task", "Read the zyx growth paper", None)]
    assert found("CONE+zy") == [("note", "Zyx growth cone", None), ("memory", "A cone is not a zyx", None)]
    # An alias finds its note and is named; the words must all be in one name.
    assert found("zyx+pathf") == [("note", "Zyx growth cone", "Zyx pathfinding")]
    assert found("pathfinding+cone") == []
    # What is typed is text, not a pattern.
    assert found("100%25_z") == [("note", "Zyx growth cone", "100%_zyx")]
    assert found("1__%25") == []
    # Clearance, kind and tag narrow it as they do search.
    assert found("zyx", token="agents")[:2] == [("note", "Zyx", None), ("memory", "A cone is not a zyx", None)]
    assert ("note", "Zyx growth cone", None) in found("zyx", token="reader")
    assert found("zyx", kind="task") == [("task", "Read the zyx growth paper", None)]
    assert found("zyx", tag="infra") == [("memory", "A cone is not a zyx", None)]
    # Nothing typed: what changed last.
    assert found("", limit=1) == [("memory", "A cone is not a zyx", None)]


def test_titles_lists_every_node_page_by_page(api):
    def page(after, token="owner", more=""):
        return [r["id"] for r in api.ok("GET", f"/v1/titles?tag=wvu&limit=2&after={after}{more}", token=token)["results"]]

    def every(change=lambda: None, **how):
        seen, after = [], ""
        while rows := page(after, **how):
            seen, after = seen + rows, rows[-1]
            change()
        return seen

    made = sorted(api.ok("POST", "/v1/nodes", body={"kind": kind, "title": f"Wvu {n}", "tags": tags})["id"]
                  for n, (kind, tags) in enumerate([("note", ["wvu"])] * 4 + [("reference", ["wvu"]), ("note", ["wvu", "prv"])]))
    hidden, = (r["id"] for r in api.ok("GET", "/v1/titles?tag=prv&q=wvu")["results"])
    assert every() == made
    # A node changed between two pages keeps its place.
    assert every(lambda: api.ok("PATCH", f"/v1/nodes/{made[-2]}", body={"props": {"touched": True}})) == made
    assert len(every(more="&kind=note")) == 5
    # Without clearance the hidden node is in no page, and its id is a place like any other.
    seen = [node for node in made if node != hidden]
    assert every(token="laptop") == seen
    assert page(hidden, token="laptop") == [node for node in seen if node > hidden][:2]
    assert page("ffffffff-ffff-ffff-ffff-ffffffffffff") == []
    for bad in ("after=nope", "after=&q=wvu", f"after={made[0]}&q=wvu"):
        assert api("GET", f"/v1/titles?{bad}").status == 400


def test_titles_says_where_a_projected_note_is(api):
    api.ok("POST", "/v1/projection", token="projector", body={
        "path": "t/qwv.org", "tags": ["own"], "notes": [{"id": "t-qwv", "title": "Qwv file note"}]})
    row, = api.ok("GET", "/v1/titles?q=qwv+file")["results"]
    assert (row["org_id"], row["path"], row["kind"], row["tags"]) == ("t-qwv", "t/qwv.org", "note", ["own"])


def test_flashcards_need_front_and_back(api):
    card = api.ok("POST", "/v1/nodes", body={"kind": "flashcard", "title": "What guides axons?", "tags": ["ref"],
                                             "props": {"front": "What guides axons?", "back": "Netrin"}},
                  token="agents")
    assert card["trust"] == "agent" and card["props"]["back"] == "Netrin"
    refused = api("POST", "/v1/nodes", body={"kind": "flashcard", "title": "No answer", "tags": ["ref"],
                                             "props": {"front": "No answer"}}, token="agents")
    assert refused.status == 400 and b"front and back" in refused.body, refused.body


def test_kept_alive_answers_are_not_held_back(service):
    """An answer on a kept-alive connection leaves at once: with Nagle's
    algorithm on, the body waited for the client's delayed acknowledgement of
    the head, 40 ms on Linux, on every request after the first."""
    import http.client
    import time
    from urllib.parse import urlsplit

    url = urlsplit(service)
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
    try:
        times = []
        for _ in range(9):
            started = time.perf_counter()
            conn.request("GET", "/v1/health")
            response = conn.getresponse()
            assert response.status == 200 and response.read()
            times.append(time.perf_counter() - started)
        assert sorted(times)[len(times) // 2] < 0.02, times
    finally:
        conn.close()


def test_retag_changes_every_record_a_search_finds(api):
    def add(kind, title, tags, token="agents", **more):
        return api.ok("POST", "/v1/nodes", token=token, body={"kind": kind, "title": title, "tags": tags, **more})

    def retag(token="agents", **body):
        return api("POST", "/v1/tag", token=token, body=body)

    mine = add("note", "Retag bqd agent note", ["bqd", "old"])
    task = api.ok("POST", "/v1/tasks", body={"title": "Retag bqd owner task", "tags": ["bqd", "old"]})
    owners = add("memory", "Retag bqd owner memory is kept as it was", ["bqd", "old"], token="owner", force=True)
    has = add("note", "Retag bqd already", ["bqd", "new"])
    hidden = add("note", "Retag bqd hidden", ["bqd", "old", "own"], token="owner")
    api.ok("POST", "/v1/projection", token="projector", body={
        "path": "r/bqd.org", "tags": [], "notes": [{"id": "r-bqd", "title": "Retag bqd projected", "tags": ["bqd", "old"]}]})
    api.ok("POST", "/v1/sessions", token="agents", body={"harness": "claude", "id": "bqd-s", "tags": ["bqd", "old"],
                                                          "messages": [{"id": "m", "role": "user", "body": "retag bqd said"}]})

    # A dry run counts and writes nothing. Messages are left out unless the query names their kind, as in
    # search; what the caller does not see is not there; an owner's record is not an agent's to change, but
    # a task is anyone's; a projected note's tags are its file's.
    out = retag(query="tag:bqd", add=["new"], remove=["old"], dry_run=True).json()
    assert out == {"matched": 6, "changed": 3, "unchanged": 1, "refused": 2, "dry_run": True}
    assert api.ok("GET", f"/v1/nodes/{mine['id']}")["tags"] == ["bqd", "old"]
    out = retag(query="tag:bqd", add=["New"], remove=["old"]).json()
    assert out == {"matched": 6, "changed": 3, "unchanged": 1, "refused": 2, "dry_run": False}
    tags = {name: api.ok("GET", f"/v1/nodes/{node['id']}")["tags"]
            for name, node in (("mine", mine), ("task", task), ("owners", owners), ("has", has), ("hidden", hidden))}
    assert tags == {"mine": ["bqd", "new"], "task": ["bqd", "new"], "owners": ["bqd", "old"], "has": ["bqd", "new"],
                    "hidden": ["bqd", "old", "own"]}
    assert api.ok("GET", "/v1/nodes/org-id:r-bqd")["tags"] == ["bqd", "old"]
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["updated_by_title"] == "agents@test"
    # The owner changes all of them but the projected note, messages too when asked for.
    assert retag(token="owner", query="tag:bqd and not kind:message", add=["new"], remove=["old"]).json()["changed"] == 2
    out = retag(token="owner", query="tag:bqd kind:message", add=["said"]).json()
    assert (out["matched"], out["changed"]) == (1, 1)
    assert retag(token="owner", query="tag:old tag:bqd", remove=["old"]).json() == {
        "matched": 1, "changed": 0, "unchanged": 0, "refused": 1, "dry_run": False}

    # Hiding in bulk is anyone's who is cleared; opening up is the owner's.
    assert retag(query="tag:bqd kind:note", add=["prv"]).json()["changed"] == 2
    open_notes = api.ok("GET", "/v1/search?q=tag:bqd+kind:note", token="chatbots")["results"]
    assert [r["title"] for r in open_notes] == ["Retag bqd projected"]
    refused = retag(query="tag:bqd", remove=["prv"])
    assert refused.status == 403 and "owner trust" in refused.json()["error"]
    assert retag(token="chatbots", query="tag:bqd", add=["prv"]).status == 403
    assert retag(token="owner", query="tag:bqd", remove=["prv"]).json()["changed"] == 2
    for bad in ({"query": "tag:bqd"}, {"add": ["x"]}, {"query": "tag:bqd", "add": ["x"], "remove": ["x"]},
                {"query": "(tag:bqd", "add": ["x"]}, {"query": "tag:bqd", "add": ["two words"]},
                {"query": "", "add": ["x"]}):
        assert retag(**bad).status == 400, bad
    # What the database refuses, a dry run refuses too: here a task would wait for one that is hidden.
    first, second = (api.ok("POST", "/v1/tasks", body={"title": f"Retag vqz {n}", "tags": ["vqz", n]}) for n in ("first", "second"))
    api.ok("POST", "/v1/edges", body={"src": second["id"], "type": "waits_for", "dst": first["id"]})
    tried, done = (retag(token="owner", query="tag:first", add=["prv"], dry_run=dry) for dry in (True, False))
    assert tried.status == done.status == 400 and tried.json() == done.json()
    # Everything is said with *, and only then.
    assert retag(token="owner", query="*", add=["x"], dry_run=True).json()["matched"] > 6


def test_words_beyond_ascii_are_found_by_their_plain_form(api):
    node = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Élan in Αθήνα", "body": "They call it “qwolth”."})
    for words in ("élan", "αθήνα", "qwolth"):
        assert [r["id"] for r in api.ok("GET", "/v1/search?" + urllib.parse.urlencode({"q": words}))["results"]] == [node["id"]], words


def test_search_reads_tags_kinds_and_words_together(api):
    for kind, title, tags in (("note", "Query mzt alpha", ["red", "round"]), ("note", "Query mzt beta", ["red"]),
                              ("reference", "Query mzt gamma", ["round"]), ("note", "Query mzt delta", [])):
        api.ok("POST", "/v1/nodes", body={"kind": kind, "title": title, "tags": tags})

    def found(q, **more):
        query = "&".join(f"{k}={v}" for k, v in {"q": q, "limit": 50, **more}.items())
        return sorted(r["title"].split()[-1] for r in api.ok("GET", f"/v1/search?{query}")["results"])

    assert found("mzt") == ["alpha", "beta", "delta", "gamma"]
    assert found("mzt+tag:red") == ["alpha", "beta"]
    assert found("mzt+TAG:Red+tag:round") == ["alpha"]
    assert found("mzt+(tag:red+or+tag:round)") == ["alpha", "beta", "gamma"]
    assert found("mzt+tag:red+or+gamma") == ["alpha", "beta", "gamma"]
    assert found("mzt+-tag:red") == found("mzt+not+tag:red") == ["delta", "gamma"]
    assert found("mzt+not+(tag:red+or+tag:round)") == ["delta"]
    assert found("mzt+kind:reference") == found("mzt", kind="reference") == ["gamma"]
    assert found("mzt+-beta") == ["alpha", "delta", "gamma"]
    assert found("%22query+mzt+alpha%22") == ["alpha"]
    assert found("tag:red+tag:round") == ["alpha"]
    # A colon that is no prefix is part of a word.
    assert found("mzt+10:30") == []
    hit, = api.ok("GET", "/v1/search?q=mzt+alpha+tag:red")["results"]
    assert hit["tags"] == ["red", "round"]
    for bad in ("", "(mzt", "mzt)", "mzt+or", "and+mzt", "not", "()"):
        refused = api("GET", f"/v1/search?q={bad}")
        assert refused.status == 400 and refused.json()["error"].startswith("query: "), bad


def test_startup_names_the_token_file_it_cannot_read(cluster, service, tmp_path):
    missing = tmp_path / "missing.token"
    config = {"database": f"host={cluster['sockets']} dbname=brain user=brain", "hiding": {},
              "tokens": {"me": {"file": str(missing), "actor": {"kind": "person", "name": "Yanni"},
                                "clearance": [], "trust": "owner"}}}
    with pytest.raises(SystemExit, match=f"token me: cannot read {missing}: No such file or directory"):
        brain_server.load_callers(config)
