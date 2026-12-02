"""POST /v1/projection: note files as edwind sends them (docs/API.md)."""

import http.client
import json
from urllib.parse import urlsplit

import brain_server
from conftest import HIDING, SRC, secret
from psycopg.types.json import Jsonb


def project(api, path, *notes, tags=("roam",), status=200):
    response = api("POST", "/v1/projection", token="projector", body={"path": path, "tags": list(tags), "notes": list(notes)})
    assert response.status == status, (response.status, response.body)
    return response.json()


def note(oid, title, **rest):
    return {"id": oid, "title": title, **rest}


def links(api, ref, rel):
    return sorted(link["title"] for link in api.ok("GET", f"/v1/nodes/{ref}")["links"] if link["rel"] == rel)


def test_only_the_projector_projects(api):
    body = {"path": "p/token.org", "tags": ["roam"], "notes": []}
    for token in ("owner", "agents"):
        assert api("POST", "/v1/projection", token=token, body=body).status == 403
    assert api("POST", "/v1/projection", token=None, body=body).status == 401
    for method, path in (("GET", "/v1/whoami"), ("GET", "/v1/search?q=x"), ("POST", "/v1/nodes"),
                         ("POST", "/v1/tag"), ("POST", "/mcp"), ("GET", "/dav/"), ("PROPFIND", "/dav/")):
        refused = api(method, path, token="projector", body={} if method == "POST" else None)
        assert refused.status == 403, (method, path, refused.status)


def test_a_refused_request_does_not_break_the_next_on_its_connection(api):
    """The body of a request answered early (no token, no route) is read all the same, or the next request on
    the connection would be parsed out of it."""
    conn = http.client.HTTPConnection(urlsplit(api.url).netloc, timeout=30)
    record = json.dumps({"path": "p/keep alive.org", "tags": ["roam"], "notes": [{"id": "p-ka", "title": "Keep alive"}]})
    for method, path, token, status in (
            ("POST", "/v1/projection", "not-a-token", 401), ("POST", "/v1/projection", secret("owner"), 403),
            ("POST", "/v1/nowhere", secret("projector"), 404), ("PUT", "/dav/tasks/x.ics", "not-a-token", 401),
            ("POST", "/v1/projection", secret("projector"), 200)):
        conn.request(method, path, body=record, headers={"Authorization": f"Bearer {token}"})
        response = conn.getresponse()
        response.read()
        assert response.status == status, (path, response.status)
    # Without a length the body cannot be read, so the connection closes.
    conn.putrequest("POST", "/v1/projection")
    conn.putheader("Authorization", f"Bearer {secret('projector')}")
    conn.putheader("Transfer-Encoding", "chunked")
    conn.endheaders()
    response = conn.getresponse()
    assert (response.status, response.getheader("Connection")) == (411, "close")
    conn.close()


def test_a_file_becomes_notes_with_structure_and_no_text(api):
    out = project(api, "p/axon.org",
                  note("p-axon", "Axon guidance", aliases=["Pathfinding"], tags=["Neuro", "@read", "a:b c"]),
                  note("p-netrin", "Netrin", parent="p-axon"), tags=["ref"])
    assert out["created"] == 2 and set(out["notes"]) == {"p-axon", "p-netrin"}
    file = api.ok("GET", "/v1/nodes/org-id:p-axon")
    # The file's tags are the note's, beside those the projector puts on every note; what no tag holds becomes _.
    assert (file["kind"], file["title"], file["body"], file["tags"], file["trust"]) == \
        ("note", "Axon guidance", None, ["@read", "a_b_c", "neuro", "ref"], "owner")
    assert file["props"] == {"sources": ["p/axon.org"], "aliases": ["Pathfinding"]}
    assert api.ok("GET", "/v1/nodes/org-id:p-netrin")["tags"] == ["ref"]
    assert [r["title"] for r in api.ok("GET", "/v1/search?q=tag:neuro+tag:ref")["results"]] == ["Axon guidance"]
    assert links(api, "org-id:p-axon", "contains") == ["Netrin"]
    assert links(api, "org-id:p-netrin", "part of") == ["Axon guidance"]
    # Sending the same record again writes nothing.
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    again = project(api, "p/axon.org",
                    note("p-axon", "Axon guidance", aliases=["Pathfinding"], tags=["Neuro", "@read", "a:b c"]),
                    note("p-netrin", "Netrin", parent="p-axon"), tags=["ref"])
    assert (again["created"], again["deleted"], again["linked"], again["unlinked"]) == (0, 0, 0, 0)
    assert api.ok("GET", f"/v1/changes?after={start}")["changes"] == []
    # The files hold a note's text; brain keeps what it held before, without a body, and only the projector
    # writes it.
    project(api, "p/axon.org", note("p-axon", "Axon guidance, revised"), note("p-netrin", "Netrin", parent="p-axon"),
            tags=["ref"])
    revised = api.ok("GET", "/v1/nodes/org-id:p-axon")
    assert (revised["revision"], revised["tags"]) == (2, ["ref"]), "a tag taken out of the file leaves the note"
    [before] = api.ok("GET", "/v1/nodes/org-id:p-axon/history")["revisions"]
    assert (before["revision"], before["title"], before["body"]) == (1, "Axon guidance", None)
    for token in ("owner", "agents"):
        for change in ({"title": "mine"}, {"body": "the text"}, {"deleted": True}, {"set_props": {"sources": []}},
                       {"add_tags": ["mine"]}, {"tags": []}):
            assert api("PATCH", "/v1/nodes/org-id:p-axon", token=token, body=change).status == 409, (token, change)
    assert api.ok("GET", "/v1/nodes/org-id:p-axon")["title"] == "Axon guidance, revised"


def test_a_file_sent_again_without_a_hiding_tag_opens_its_notes(api):
    project(api, "p/opened.org", note("p-opened", "Opened"))
    assert api("GET", "/v1/nodes/org-id:p-opened", token="agents").status == 404
    project(api, "p/opened.org", note("p-opened", "Opened"), tags=())
    assert api.ok("GET", "/v1/nodes/org-id:p-opened", token="agents")["tags"] == []


def test_links_become_edges_now_or_when_the_target_arrives(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "projection errand", "tags": ["own"]})
    out = project(api, "p/links.org", note("p-links", "Links", links=[
        f"task:{task['number']}", "id:p-later::*Section", "ID:p-links", "attachment:fig.png", "Bare title"]))
    assert out["linked"] == 1
    assert api.ok("GET", "/v1/nodes/org-id:p-links")["props"]["links"] == \
        ["attachment:fig.png", "org-id:p-later", "org-id:p-links", f"task:{task['number']}"]
    assert links(api, "org-id:p-links", "links_to") == ["projection errand"]
    # The note it links to is projected afterwards, from another file.
    assert project(api, "p/later.org", note("p-later", "Later"))["linked"] == 1
    assert links(api, "org-id:p-links", "links_to") == ["Later", "projection errand"]
    assert links(api, "org-id:p-later", "linked from") == ["Links"]
    # A link taken out of the text is retracted; an edge someone else added stays.
    mine = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "linked by hand", "tags": ["own"]})
    api.ok("POST", "/v1/edges", body={"src": "org-id:p-links", "dst": mine["id"], "type": "links_to"})
    out = project(api, "p/links.org", note("p-links", "Links", links=["id:p-later"]))
    assert (out["linked"], out["unlinked"]) == (0, 1)
    assert links(api, "org-id:p-links", "links_to") == ["Later", "linked by hand"]


def test_a_brain_link_names_any_record_by_its_id(api):
    memory = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Linked from a file", "tags": ["prv"]})
    link = f"brain:{memory['id'].upper()}"
    project(api, "p/brainlink.org", note("p-bl", "Brain link", links=[link, "brain:not-an-id",
                                                                      "brain:01900000-0000-7000-8000-000000000000"]))
    assert links(api, "org-id:p-bl", "links_to") == ["Linked from a file"]
    assert [l["title"] for l in api.ok("GET", f"/v1/nodes/{memory['id']}")["links"] if not l["forward"]] == ["Brain link"]
    out = project(api, "p/brainlink.org", note("p-bl", "Brain link"))
    assert out["unlinked"] == 1 and links(api, "org-id:p-bl", "links_to") == []


def test_ids_that_leave_a_file_are_tombstoned_and_a_rename_keeps_identity(api):
    project(api, "p/old.org", note("p-move", "Moving"), note("p-drop", "Dropped", parent="p-move"))
    moving = api.ok("GET", "/v1/nodes/org-id:p-move")["id"]
    out = project(api, "p/old.org", note("p-move", "Moving"))
    assert out["deleted"] == 1 and api.ok("GET", "/v1/nodes/org-id:p-drop")["deleted_at"]
    assert links(api, "org-id:p-move", "contains") == []
    # Renamed: the new path may be sent before or after the old one is reported empty.
    project(api, "p/new.org", note("p-move", "Moving"))
    assert project(api, "p/old.org")["deleted"] == 0
    moved = api.ok("GET", "/v1/nodes/org-id:p-move")
    assert (moved["id"], moved["props"]["sources"], moved["deleted_at"]) == (moving, ["p/new.org"], None)
    assert project(api, "p/new.org")["deleted"] == 1
    assert project(api, "p/newer.org", note("p-move", "Moving"), note("p-drop", "Dropped", parent="p-move"))["created"] == 0
    assert api.ok("GET", "/v1/nodes/org-id:p-drop")["deleted_at"] is None
    assert links(api, "org-id:p-move", "contains") == ["Dropped"]


def test_a_note_lives_while_any_file_holds_its_id(api):
    """A file copied with its ids: whichever order the two are sent in, the note is there while either has it."""
    project(api, "p/a.org", note("p-copied", "Copied"))
    project(api, "p/b.org", note("p-copied", "Copied"), note("p-b", "Only in b"))
    assert api.ok("GET", "/v1/nodes/org-id:p-copied")["props"]["sources"] == ["p/a.org", "p/b.org"]
    # The copy gets ids of its own; a.org is not sent again, and still holds the note.
    assert project(api, "p/b.org", note("p-b", "Only in b"))["deleted"] == 0
    kept = api.ok("GET", "/v1/nodes/org-id:p-copied")
    assert (kept["props"]["sources"], kept["deleted_at"]) == (["p/a.org"], None)
    assert project(api, "p/a.org")["deleted"] == 1
    gone = api.ok("GET", "/v1/nodes/org-id:p-copied")
    assert gone["props"]["sources"] == [] and gone["deleted_at"]


def test_an_id_that_names_a_task_is_left_alone(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "imported heading", "tags": ["own"],
                                             "identifiers": [{"scheme": "org-id", "value": "p-task"}]})
    project(api, "p/target.org", note("p-target", "Target"))
    out = project(api, "p/tasks.org", note("p-file", "Tasks file", links=["id:p-task"]),
                  note("p-task", "TODO imported heading", parent="p-file", links=["id:p-target"]),
                  note("p-under", "Under the task", parent="p-task"))
    assert out["skipped"] == ["p-task"] and set(out["notes"]) == {"p-file", "p-under"}
    after = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert (after["kind"], after["title"], after["revision"]) == ("task", "imported heading", task["revision"])
    # What is written under the task counts for the note above it.
    assert links(api, "org-id:p-file", "links_to") == ["Target", "imported heading"]
    assert links(api, "org-id:p-file", "contains") == ["Under the task"]


def test_it_adopts_a_note_the_mirror_wrote_and_drops_its_text(api, cluster):
    """Migration 004 leaves the mirror's notes with their path in props.sources."""
    target = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Linked from the mirror", "tags": ["own"]})
    pathed = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "No id", "body": "text", "tags": ["own"],
                                               "props": {"source": "p/no-id.org", "hash": "def"},
                                               "identifiers": [{"scheme": "note-path", "value": "p/no-id.org"}]})
    database = {"database": f"host={cluster['sockets']} dbname=brain user=brain"}
    with brain_server.connect(database) as conn, conn.transaction(), conn.cursor() as cur:
        brain_server.set_context(cur, {"hiding": HIDING}, brain_server.SYSTEM_ACTOR, list(HIDING), "owner",
                                 "brain-migrate")
        # As a writer could before 0.11: an agent's note under an org-id, with a link from its body. No route
        # gives a note an org-id now.
        cur.execute("INSERT INTO node (kind, title, body, props, tags, trust) VALUES ('note', 'Mirrored before',"
                    " 'the whole file', %s, '{own,mirror}', 'agent') RETURNING id",
                    (Jsonb({"source": "p/mirrored.org", "hash": "abc"}),))
        mirrored = cur.fetchone()["id"]
        cur.execute("INSERT INTO identifier (scheme, value, node_id) VALUES ('org-id', 'p-mirrored', %s)", (mirrored,))
        cur.execute("INSERT INTO edge (src, dst, type, method, trust) VALUES (%s, %s, 'links_to', %s, 'agent')"
                    " RETURNING id", (mirrored, target["id"], brain_server.BODY_LINKS))
        body_edge = cur.fetchone()["id"]
        cur.execute((SRC / "migrations" / "004-projected-notes.sql").read_text())
        # 008 comes after it on a real database: notes keep their versions, here and in the tests that follow.
        cur.execute((SRC / "migrations" / "008-notes-keep-versions.sql").read_text())
    assert api.ok("GET", f"/v1/nodes/{pathed['id']}")["props"]["sources"] == ["p/no-id.org"]
    assert links(api, "org-id:p-mirrored", "links_to") == ["Linked from the mirror"]
    assert project(api, "p/mirrored.org", note("p-mirrored", "Mirrored"))["created"] == 0
    adopted = api.ok("GET", "/v1/nodes/org-id:p-mirrored")
    assert (adopted["title"], adopted["trust"], adopted["tags"], adopted["body"], adopted["props"]) == \
        ("Mirrored", "owner", ["roam"], None, {"sources": ["p/mirrored.org"]})
    # The text it held is kept as an earlier version.
    assert "the whole file" in [r["body"] for r in api.ok("GET", "/v1/nodes/org-id:p-mirrored/history")["revisions"]]
    # Nobody could change the links of its body any more, so they go with it.
    assert links(api, "org-id:p-mirrored", "links_to") == []
    with brain_server.connect(database) as conn, conn.transaction(), conn.cursor() as cur:
        brain_server.set_context(cur, {"hiding": HIDING}, brain_server.SYSTEM_ACTOR, list(HIDING), "owner",
                                 "brain-migrate")
        cur.execute("SELECT retracted_at FROM edge WHERE id = %s", (body_edge,))
        assert cur.fetchone()["retracted_at"] is not None
    # A file without an id is not in brain.
    assert project(api, "p/no-id.org")["deleted"] == 1
    assert api.ok("GET", f"/v1/nodes/{pathed['id']}")["deleted_at"]

def test_only_the_projection_gives_a_note_an_org_id(api):
    """A note under an org-id would be taken over by the projection of that id, so no other writer gives a note
    one: nobody captures or blocks a file note's id, and a note that holds its text is never taken over."""
    squat = {"kind": "note", "title": "Squatter", "body": "an agent's text", "tags": ["prv", "squat"],
             "identifiers": [{"scheme": "org-id", "value": "p-squatted"}]}
    for token in ("agents", "owner"):
        refused = api("POST", "/v1/nodes", token=token, body=squat)
        assert refused.status == 400 and "org-id" in refused.json()["error"], (token, refused.body)
    held = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Held squat", "tags": ["prv"]})
    for change in ({"identifiers": [{"scheme": "org-id", "value": "p-squatted"}]},
                   {"kind": "note", "identifiers": [{"scheme": "doi", "value": "10.1/x"},
                                                    {"scheme": "org-id", "value": "p-squatted"}]}):
        assert api("PATCH", f"/v1/nodes/{held['id']}", body=change).status == 400, change
    # Another kind keeps one (a task imported from its heading has one), and cannot become a note with it.
    memory = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Squat memory under an org id",
                                               "tags": ["prv"], "identifiers": [{"scheme": "org-id", "value": "p-sq-m"}]})
    assert api("PATCH", f"/v1/nodes/{memory['id']}", body={"kind": "note"}).status == 400
    assert api.ok("GET", f"/v1/nodes/{memory['id']}")["kind"] == "memory"
    assert api("GET", "/v1/nodes/org-id:p-squatted").status == 404
    project(api, "p/squatted.org", note("p-squatted", "The file's note"))
    taken = api.ok("GET", "/v1/nodes/org-id:p-squatted")
    assert (taken["title"], taken["body"], taken["trust"], taken["tags"]) == ("The file's note", None, "owner", ["roam"])
    assert api.ok("GET", f"/v1/nodes/{held['id']}")["title"] == "Held squat"


def test_what_it_refuses(api):
    project(api, "p/bad.org", note("p-a", "A"), note("p-a", "A again"), status=400)
    project(api, "p/bad.org", note("p-a", "A", parent="p-missing"), status=400)
    project(api, "p/bad.org", note("p-a", "A", parent="p-a"), status=400)
    project(api, "p/bad.org", note("p-a", "A", parent="p-b"), note("p-b", "B", parent="p-a"), status=400)
    project(api, "p/bad.org", note("p-a", "half a pair \ud83d"), status=400)
    project(api, "p/bad.org", note("p-a", "A", links="id:x"), status=400)
    project(api, "p/bad.org", note("p-a", "A"), tags=["no where"], status=400)
    project(api, "p/bad.org", note("p-a", "A", tags="neuro"), status=400)
    project(api, "", note("p-a", "A"), status=400)
    project(api, "p/bad.org", note("p-a", "ghp_" + "a" * 36), status=400)
    assert api("GET", "/v1/nodes/org-id:p-a").status == 404


def test_only_the_projection_says_which_files_hold_a_note(api):
    claim = {"kind": "note", "title": "Forged note", "tags": ["prv"], "props": {"sources": ["forged.org"]}}
    assert api("POST", "/v1/nodes", body=claim).status == 400
    plain = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Plain note", "tags": ["prv"]})
    for change in ({"set_props": {"sources": ["forged.org"]}}, {"props": {"sources": ["forged.org"]}}):
        assert api("PATCH", f"/v1/nodes/{plain['id']}", body=change).status == 400, change
    assert api.ok("PATCH", f"/v1/nodes/{plain['id']}", body={"set_props": {"aliases": ["Plain"]}})["props"] == {"aliases": ["Plain"]}
