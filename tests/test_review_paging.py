"""Synthetic regression cases for live continuations and bounded MCP reads."""

import json
from urllib.parse import urlencode

import pytest

import brain_server
from test_item_read import link, make_node
from test_notes import mcp


def test_item_continues_after_last_edge_even_when_it_is_retracted(api):
    parent = make_node(api, "reference", "Live item cursor")
    part = make_node(api, "note", "Same note at two positions")
    first = link(api, parent, "contains", part, "doc:000010")
    second = link(api, parent, "contains", part, "doc:000020")
    last = link(api, parent, "contains", make_node(api, "note", "Unkeyed"))
    path = f"/v1/items/{parent}?"
    page = api.ok("GET", path + "limit=1")
    assert [r["edge_id"] for r in page["parts"]] == [first]
    api.ok("POST", f"/v1/edges/{first}/retract")
    tail = api.ok("GET", path + urlencode({"limit": 1, "after": page["next_cursor"]}))
    assert [r["edge_id"] for r in tail["parts"]] == [second]
    link(api, parent, "contains", part, "doc:000005")
    final = api.ok("GET", path + urlencode({"limit": 1, "after": tail["next_cursor"]}))
    assert [r["edge_id"] for r in final["parts"]] == [last] and final["next_cursor"] is None


@pytest.mark.parametrize("name", ["brain_item", "brain_show", "brain_journal_list", "brain_search", "brain_tasks",
                                  "brain_wake", "brain_read_field"])
def test_read_tools_finish_while_an_unrelated_writer_holds_the_lock(api, service_config, name):
    nid = make_node(api, "note", "Read while writing", body="available")
    args = {"brain_item": {"id": nid}, "brain_show": {"id": nid, "history": True},
            "brain_journal_list": {"date": "2173-04-04"}, "brain_search": {"query": "Read while writing"},
            "brain_read_field": {"id": nid, "field": "body"}}.get(name, {})
    caller = brain_server.Caller("synthetic", brain_server.SYSTEM_ACTOR, [], "agent")
    with brain_server.connect(service_config) as writer, brain_server.connect(service_config) as reader:
        writer.execute("SELECT brain_change_lock()")
        with reader.cursor() as cur:
            brain_server.set_context(cur, service_config, caller.actor, [], caller.trust, "unrelated-reader")
            cur.execute("SET LOCAL lock_timeout TO '100ms'")
            assert brain_server.mcp_call(cur, caller, name, args)


def bounded_pages(api, tool, **args):
    seen = set()
    while True:
        failed, text = mcp(api, tool, **args)
        assert not failed, text[:400]
        # JSON escaping counts too; the budget is on the transport, not Python code points.
        assert len(json.dumps(text).encode()) <= 64 * 1024
        content, sep, continuation = text.rpartition("\nNext page: ")
        yield content if sep else text
        if not sep:
            break
        assert continuation not in seen and len(seen) < 30
        seen.add(continuation)
        args["page"] = continuation


def field_text(api, nid, field, revision):
    pieces = []
    offset = 0
    while True:
        failed, text = mcp(api, "brain_read_field", id=nid, field=field, revision=revision, offset=offset)
        assert not failed, text[:400]
        assert len(json.dumps(text).encode()) <= 64 * 1024
        chunk = json.loads(text)
        assert chunk["revision"] == revision
        pieces.append(chunk["text"])
        if chunk["next_offset"] is None:
            return "".join(pieces)
        assert chunk["next_offset"] == offset + len(pieces[-1]) > offset
        offset = chunk["next_offset"]


def test_large_item_props_are_retrievable_without_repeating_the_blob_in_mcp(api):
    parent = make_node(api, "reference", "Large visible item")
    props = {"transcript": "\U0001f3a5" * 18000 + " synthetic end"}
    child = make_node(api, "note", "Transcript", props=props)
    edges = [link(api, parent, "contains", child, f"doc:{n:06}") for n in range(4)]
    text = "".join(bounded_pages(api, "brain_item", id=parent))
    assert all(text.count(edge) == 1 for edge in edges)
    assert "brain_read_field" in text and 'synthetic end' not in text
    assert json.loads(field_text(api, child, "props", 1)) == props
    assert api.ok("GET", f"/v1/items/{parent}")["parts"][-1]["props"] == props


def test_history_is_budgeted_and_old_body_can_be_read_in_clearance_checked_chunks(api):
    body = "first version " + "v" * 70000 + " hidden-by-preview-cut"
    nid = make_node(api, "note", "Large revision", body=body)
    path = f"/v1/nodes/{nid}"
    api.ok("PATCH", path, body={"body": "second revision " + "w" * 42000})
    api.ok("PATCH", path, body={"body": "current revision " + "x" * 40000})
    pages = list(bounded_pages(api, "brain_show", id=nid, history=True))
    combined = "".join(pages)
    assert len(pages) > 1 and all(label in combined for label in ("current revision", "second revision", "first version"))
    assert "hidden-by-preview-cut" not in combined and "brain_read_field" in combined
    assert field_text(api, nid, "body", 1) == body
    api.ok("PATCH", path, body={"add_tags": ["own"]})
    failed, text = mcp(api, "brain_read_field", id=nid, field="body", revision=1, offset=65536)
    assert failed and "hidden-by-preview-cut" not in text


@pytest.mark.parametrize("tool", ["brain_journal_list", "brain_search"])
def test_multirow_read_enforces_wire_budget_and_keeps_last_result_reachable(api, tool):
    tag = "paging-" + tool.replace("_", "-")
    day = "2183-09-11"
    if tool == "brain_journal_list":
        ids = [api.ok("POST", "/v1/journal", body={"date": day, "title": str(n) + "\U0001f343" * 945,
                                                   "body": "synthetic entry", "tags": [tag]})["id"] for n in range(8)]
    else:
        ids = [make_node(api, "note", str(n) + "\U0001f343" * 945, tags=[tag]) for n in range(8)]
    args = {"date": day} if tool == "brain_journal_list" else {"query": "tag:" + tag}
    pages = list(bounded_pages(api, tool, **args))
    assert len(pages) > 1
    assert all("".join(pages).count(nid[-8:]) == 1 for nid in ids)
