"""An item is a one-level view of live edges and independently visible nodes."""

import json
from urllib.parse import quote

import pytest
from test_cli import brain  # noqa: F401 - CLI fixture, pointed at the test service
from test_notes import mcp


def make_node(api, kind, title, **fields):
    return api.ok("POST", "/v1/nodes", body={"kind": kind, "title": title, **fields})["id"]


def link(api, src, rel, dst, key=""):
    return api.ok("POST", "/v1/edges", body={"src": src, "type": rel, "dst": dst, "key": key})["id"]


def test_item_reads_documents_in_order_then_metadata_and_pages_visible_rows(api, brain):
    ref = "url:https://example.invalid/item/read"
    parent = make_node(api, "reference", "Multi-part reading", identifiers=[{"scheme": "url", "value": ref[4:]}])
    early = make_node(api, "note", "Introduction", body="Before the figure")
    late = make_node(api, "note", "Evidence", body="After the figure")
    legacy = make_node(api, "note", "Imported unkeyed child")
    hidden = make_node(api, "note", "Confidential addendum", tags=["own"])
    media = make_node(api, "file", "Figure", props={"filename": "figure.svg"})
    link(api, parent, "contains", late, "doc:000020")
    link(api, parent, "contains", hidden, "doc:000001")
    link(api, media, "attached", parent)
    link(api, parent, "contains", legacy)
    link(api, parent, "contains", early, "doc:000010")
    path = "/v1/items/" + quote(ref, safe="")
    page = api.ok("GET", path + "?limit=2", token="agents")
    assert page["parent"]["id"] == parent and page["next_cursor"]
    assert [(p["body"], p["key"]) for p in page["parts"]] == [
        ("Before the figure", "doc:000010"), ("After the figure", "doc:000020")]
    tail = json.loads(brain("--json", "item", ref, "--limit", "2", "--after", page["next_cursor"], token="agents").stdout)
    assert [p["id"] for p in tail["parts"]] == [legacy, media] and tail["next_cursor"] is None
    assert tail["parts"][1]["props"]["filename"] == "figure.svg"
    failed, text = mcp(api, "brain_item", id=ref)
    assert not failed and "After the figure" in text and "figure.svg" in text
    assert hidden not in text and "Confidential addendum" not in text
    assert api.ok("GET", path, token="reader")["parts"][0]["id"] == hidden
    for token in ("notes", "tasks", "projector"):
        assert api("GET", path, token=token).status == 403


def test_hidden_parent_does_not_hide_or_identify_itself_on_visible_part(api):
    parent = make_node(api, "note", "Confidential binding", tags=["own"])
    part = make_node(api, "file", "Visible item read fixture", tags=["read-item-independent"])
    link(api, part, "attached", parent)
    response = api("GET", f"/v1/items/{parent}", token="agents")
    assert response.status == 404 and part.encode() not in response.body
    failed, text = mcp(api, "brain_item", id=parent)
    assert failed and "Confidential binding" not in text and part not in text
    direct = api.ok("GET", f"/v1/nodes/{part}", token="agents")
    assert direct["links"] == []
    results = api.ok("GET", "/v1/search?q=tag:read-item-independent", token="agents")["results"]
    assert [r["id"] for r in results] == [part]


def test_external_paths_follow_the_file_clearance_not_its_parents(api, brain):
    parent = make_node(api, "reference", "Public field report")
    cursor = api.ok("GET", "/v1/changes?after=now")["cursor"]
    location = {"kind": "path", "host": "synthetic-studio", "path": "/archive/observerxyz/flight.mp4"}
    # The named remote file need not exist to record the pointer.
    saved = json.loads(brain("--json", "add", "file", "Camera clip", "-t", "own", "--body", "Short description",
                             "--prop", "location=" + json.dumps(location), "--link", "attached:" + parent).stdout)
    nid = saved["id"]
    node_url = "/v1/nodes/" + nid
    change_url = f"/v1/changes?after={cursor}"
    assert saved["props"]["location"] == location
    assert brain("cat", nid).stdout == "Short description"
    failed, text = mcp(api, "brain_item", token="owner", id=parent)
    assert not failed and f'path on "{location["host"]}"' in text and location["path"] in text
    assert api.ok("GET", change_url + "&kind=file")["changes"][0]["node"]["props"]["location"] == location
    assert not api.ok("GET", "/v1/search?q=observerxyz")["results"]  # props aren't full-text hits, even for the owner

    for suffix in ("", "/history"):
        response = api("GET", node_url + suffix, token="agents")
        assert response.status == 404 and location["path"].encode() not in response.body
    assert api.ok("GET", change_url, token="agents")["changes"] == []
    assert api.ok("GET", "/v1/items/" + parent, token="agents")["parts"] == []
    failed, text = mcp(api, "brain_item", id=parent)
    assert not failed and all(value not in text for value in (nid, location["host"], location["path"], "Camera clip"))

    # The owner publishes just text. The UUID and link survive, but the
    # earlier, private path must not come back through the now-public history.
    assert not mcp(api, "brain_edit", token="owner", id=nid, expect_revision=saved["revision"],
                   set_props={"location": {"kind": "body"}}, remove_tags=["own"], body="Published text")[0]
    part, = api.ok("GET", "/v1/items/" + parent, token="agents")["parts"]
    assert (part["id"], part["props"]["location"], part["body"]) == (nid, {"kind": "body"}, "Published text")
    assert api.ok("GET", node_url + "/history", token="agents")["revisions"] == []
    assert api.ok("GET", node_url + "/history")["revisions"][0]["props"]["location"] == location


def test_item_parts_have_independent_lives_and_revisions(api):
    parent = make_node(api, "note", "Independent lives")
    child = make_node(api, "note", "Section")
    edge = link(api, parent, "contains", child, "doc:000005")
    path = f"/v1/items/{parent}"
    child_path = f"/v1/nodes/{child}"
    api.ok("PATCH", child_path, body={"body": "Updated section"})
    item = api.ok("GET", path)
    assert item["parent"]["revision"] == 1 and item["parts"][0]["revision"] == 2
    api.ok("PATCH", f"/v1/nodes/{parent}", body={"deleted": True})
    assert api("GET", path).status == 404
    assert api.ok("GET", child_path)["body"] == "Updated section"
    api.ok("PATCH", f"/v1/nodes/{parent}", body={"deleted": False})
    assert [p["id"] for p in api.ok("GET", path)["parts"]] == [child]
    api.ok("PATCH", child_path, body={"deleted": True})
    assert not api.ok("GET", path)["parts"]
    api.ok("PATCH", child_path, body={"deleted": False})
    api.ok("POST", f"/v1/edges/{edge}/retract")
    assert not api.ok("GET", path)["parts"]


@pytest.mark.parametrize("query", ["limit=21", "limit=", "limit=1&limit=2", "offset=-1", "offset=99999999999"])
def test_invalid_item_page_refused(api, query):
    assert api("GET", f"/v1/items/01234567?{query}").status == 400
