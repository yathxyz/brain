"""Clearance on attribution and event metadata, not just on current payloads."""

import pytest

import brain_server
from conftest import request, serving


@pytest.fixture(scope="module")
def private_author(service_config):
    # Use this module's own synthetic principal: never retag any shared actor.
    token = {**service_config["tokens"]["agents"],
             "actor": {"kind": "agent", "name": "review-visibility@test"}}
    config = {**service_config, "tokens": {"agents": token, "owner": service_config["tokens"]["owner"]}}
    with brain_server.make_server(config) as server, serving(server) as url:
        def call(method, path, *, token="agents", body=None):
            response = request(url, method, path, token=token, body=body)
            assert response.status == 200, (response.status, response.body)
            return response.json()

        actor = call("GET", "/v1/whoami")["actor"]
        parent = call("POST", "/v1/nodes", body={"kind": "reference", "title": "Attribution review"})["id"]
        part = call("POST", "/v1/nodes", body={"kind": "file", "title": "Diagram",
                                              "links": [{"type": "attached", "to": parent}]})["id"]
        task = call("POST", "/v1/tasks", body={"title": "Attribution review task", "tags": ["review-attribution"]})
        call("PATCH", f"/v1/nodes/{task['id']}", body={"deleted": True})
        call("PATCH", f"/v1/nodes/{actor}", token="owner", body={"add_tags": ["own"]})
        yield call, actor, parent, part, task["id"]


def test_item_attribution_follows_actor_clearance(private_author):
    call, actor, parent, part, _ = private_author
    for token, expected in (("owner", actor), ("agents", None)):
        item = call("GET", f"/v1/items/{parent}", token=token)
        child, = item["parts"]
        assert child["id"] == part
        for row in (item["parent"], child):
            assert (row["created_by"], row["updated_by"]) == (expected, expected)
            assert (row["created_by_title"] is None) == (expected is None)
            assert (row["updated_by_title"] is None) == (expected is None)


def test_tombstone_and_task_list_attribution_follows_actor_clearance(private_author):
    call, actor, _, _, task = private_author
    for token, expected in (("owner", actor), ("agents", None)):
        direct = call("GET", f"/v1/nodes/{task}", token=token)
        listed, = call("GET", "/v1/tasks?deleted=1&state=all&tag=review-attribution", token=token)["tasks"]
        for row in (direct, listed):
            assert row["id"] == task and row["deleted_at"] is not None
            assert (row["created_by"], row["updated_by"], row["deleted_by"]) == (expected,) * 3


def test_revision_attribution_follows_actor_clearance(private_author):
    call, actor, _, _, task = private_author
    for token, expected in (("owner", actor), ("agents", None)):
        revision, = call("GET", f"/v1/nodes/{task}/history", token=token)["revisions"]
        assert revision["revision"] == 1 and revision["written_by"] == expected
        assert (revision["written_by_title"] is None) == (expected is None)


def test_whoami_does_not_name_a_hidden_actor(private_author):
    call, *_ = private_author
    caller = call("GET", "/v1/whoami")
    assert (caller["actor"], caller["actor_name"]) == (None, None)


def test_changes_check_node_visibility_at_event_time_before_limit(api):
    cursor = api.ok("GET", "/v1/changes?after=now")["cursor"]
    file = api.ok("POST", "/v1/nodes", body={"kind": "file", "title": "Hidden draft", "tags": ["own"]})
    url = f"/v1/nodes/{file['id']}"
    api.ok("PATCH", url, body={"title": "Still a draft"})
    api.ok("PATCH", url, body={"title": "Published", "remove_tags": ["own"]})
    assert api.ok("GET", url + "/history", token="agents")["revisions"] == []
    feed = f"/v1/changes?after={cursor}&kind=file&limit=1"
    created, = api.ok("GET", feed)["changes"]
    assert created["op"] == "created" and created["node"]["id"] == file["id"]
    published, = api.ok("GET", feed, token="agents")["changes"]
    assert (published["op"], published["at"]) == ("changed", published["node"]["updated_at"])
    assert not api.ok("GET", f"/v1/changes?after={published['cursor']}&kind=file", token="agents")["changes"]


@pytest.mark.parametrize("private_kind", ["file", "reference"])
def test_changes_check_each_endpoint_at_link_and_unlink_time(api, private_kind):
    def make(kind):
        return api.ok("POST", "/v1/nodes", body={"kind": kind, "title": kind,
                                                "tags": ["own"] if kind == private_kind else []})["id"]

    src, dst = make("file"), make("reference")
    url = "/v1/nodes/" + (src if private_kind == "file" else dst)
    cursor = api.ok("GET", "/v1/changes?after=now")["cursor"]
    edge = {"type": "attached", "src": src, "dst": dst}
    old = api.ok("POST", "/v1/edges", body=edge)["id"]
    api.ok("POST", f"/v1/edges/{old}/retract")
    api.ok("PATCH", url, body={"remove_tags": ["own"]})
    new = api.ok("POST", "/v1/edges", body=edge)["id"]
    # Paginate at one row so deduplication cannot swallow a bad link event.
    def edge_writes(token):
        after, events = cursor, []
        while rows := api.ok("GET", f"/v1/changes?after={after}&limit=1", token=token)["changes"]:
            row, = rows
            if "edge" in row:
                events.append((row["edge"]["id"], row["op"]))
            after = row["cursor"]
        return events

    assert edge_writes("owner") == [(old, "linked"), (old, "unlinked"), (new, "linked")]
    assert edge_writes("agents") == [(new, "linked")]


def test_legacy_edge_without_event_clearance_needs_full_clearance(api, service_config):
    src = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "First legacy endpoint"})["id"]
    dst = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Second legacy endpoint"})["id"]
    edge = api.ok("POST", "/v1/edges", body={"src": src, "dst": dst, "type": "links_to"})["id"]
    cursor = api.ok("GET", "/v1/changes?after=now", token="agents")["cursor"]
    # A row in the old shape: the upgrade must not infer the endpoints' past
    # clearance from their tags today. Both endpoints are visible now.
    with brain_server.connect(service_config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR,
                                 list(service_config["hiding"]), "owner", "migration fixture")
        cur.execute("INSERT INTO change (edge_id, op, by) VALUES (%s, 'linked', brain_actor())", (edge,))
    event, = api.ok("GET", f"/v1/changes?after={cursor}")["changes"]
    assert event["edge"]["id"] == edge
    assert api.ok("GET", f"/v1/changes?after={cursor}", token="agents")["changes"] == []
    assert api.ok("GET", "/v1/changes?after=now", token="agents")["cursor"] == cursor
