"""Notes that hold their own text: their versions, the links written in
their bodies, and how MCP changes them (docs/API.md §11)."""

import time

import pytest

import brain_server
from test_projection import links, note, project


def mcp(api, name, token="agents", **arguments):
    out = api.ok("POST", "/mcp", token=token, body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                     "params": {"name": name, "arguments": arguments}})
    return out["result"]["isError"], out["result"]["content"][0]["text"]


def test_a_note_keeps_its_earlier_bodies(api):
    held = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Versioned note vkq", "body": "first text"})
    ref = f"/v1/nodes/{held['id']}"
    api.ok("PATCH", ref, body={"body": "second text", "expect_revision": 1})
    assert [(r["revision"], r["body"]) for r in api.ok("GET", f"{ref}/history")["revisions"]] == [(1, "first text")]
    # An open version of a note hidden since is not shown to a token that is not cleared for the tag.
    assert [r["body"] for r in api.ok("GET", f"{ref}/history", token="chatbots")["revisions"]] == ["first text"]
    api.ok("PATCH", ref, body={"add_tags": ["prv"]})
    assert api("GET", f"{ref}/history", token="chatbots").status == 404
    # And a hidden version of a note opened since stays hidden from it.
    api.ok("PATCH", ref, body={"remove_tags": ["prv"]})
    seen = api.ok("GET", f"{ref}/history", token="chatbots")["revisions"]
    assert [(r["revision"], r["body"]) for r in seen] == [(2, "second text"), (1, "first text")], seen
    assert len(api.ok("GET", f"{ref}/history")["revisions"]) == 3


def test_links_in_a_body_become_edges(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Body link errand", "tags": ["prv"]})
    memory = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Body linked memory", "tags": ["prv"]})
    paper = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Body linked paper", "tags": ["prv"],
                                              "identifiers": [{"scheme": "doi", "value": "10.1000/body"}]})
    fenced = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Only in code", "tags": ["prv"]})
    text = (f"See [the errand](task:{task['number']}) and [a fact](brain:{memory['id'].upper()}).\n"
            "```\n"
            f"[in code](brain:{fenced['id']})\n"
            "```\n"
            f"![an image](brain:{fenced['id']}), [the paper](doi:10.1000/body), [the web](https://example.org),"
            " [nowhere](task:999999)\n")
    held = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Body links", "body": text, "tags": ["prv"]})
    assert links(api, held["id"], "links_to") == ["Body link errand", "Body linked memory", "Body linked paper"]
    assert "links" not in held["props"]

    # Edges others wrote between the same records: one by hand, one from a file's note.
    by_hand = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Linked by hand", "tags": ["prv"]})
    api.ok("POST", "/v1/edges", body={"src": held["id"], "dst": by_hand["id"], "type": "links_to"})
    project(api, "p/body-links.org", note("p-body", "File beside the held note", links=[f"brain:{held['id']}"]))
    # An edit replaces the body's edges: those it no longer names go, and a link to the note itself is none.
    api.ok("PATCH", f"/v1/nodes/{held['id']}", body={"body": f"[the file](id:p-body) [me](brain:{held['id']})"
                                                             f" [by hand](brain:{by_hand['id']})"})
    assert links(api, held["id"], "links_to") == ["File beside the held note", "Linked by hand"]
    assert links(api, held["id"], "linked from") == ["File beside the held note"]
    assert links(api, memory["id"], "linked from") == [] and links(api, task["id"], "linked from") == []
    # Taken out of the body, the note's own edge goes; the edge by hand and the projection's edge to it stay.
    api.ok("PATCH", f"/v1/nodes/{held['id']}", body={"body": "nothing linked"})
    assert links(api, held["id"], "links_to") == ["Linked by hand"]
    assert links(api, held["id"], "linked from") == ["File beside the held note"]

    # A kind change is not a body edit, whether it omits the text or echoes it.
    memo = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Becomes a note", "tags": ["prv"],
                                             "body": f"[fact](brain:{memory['id']})"})
    assert links(api, memo["id"], "links_to") == []
    ref = f"/v1/nodes/{memo['id']}"
    api.ok("PATCH", ref, body={"kind": "note", "body": memo["body"]})
    assert links(api, memo["id"], "links_to") == []
    api.ok("PATCH", ref, body={"body": "See " + memo["body"]})
    assert links(api, memo["id"], "links_to") == ["Body linked memory"]
    api.ok("PATCH", ref, body={"kind": "memory"})
    assert links(api, memo["id"], "links_to") == ["Body linked memory"]
    api.ok("PATCH", ref, body={"body": "No links"})
    assert links(api, memo["id"], "links_to") == []


def test_task_body_links_follow_the_stored_body(api):
    first = api.ok("POST", "/v1/tasks", body={"title": "Task body first target"})
    second = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Task body second target"})
    text = f"[first](task:{first['number']}) [also first](brain:{first['id']})"
    task = api.ok("POST", "/v1/tasks", body={"title": "Task body source", "body": text})
    assert links(api, task["id"], "links_to") == [first["title"]]
    assert links(api, first["id"], "linked from") == [task["title"]]

    ref = f"/v1/tasks/{task['id']}"
    changed = f"[second](brain:{second['id']}) [self](task:{task['number']})"
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"body": changed})
    assert links(api, task["id"], "links_to") == [second["title"]]
    assert links(api, first["id"], "linked from") == []
    # An offline client changed only the title: neither the live body nor its edges roll back.
    edited = api.ok("PATCH", ref, body={"title": "Renamed task body source", "body": text,
                                        "base_revision": task["revision"]})
    assert edited["body"] == changed and links(api, task["id"], "links_to") == [second["title"]]
    api.ok("POST", "/v1/edges", body={"src": task["id"], "dst": first["id"], "type": "links_to"})
    api.ok("PATCH", ref, body={"body": ""})
    assert links(api, task["id"], "links_to") == [first["title"]]
    assert links(api, second["id"], "linked from") == []


def test_agent_editing_owner_task_links_at_agent_trust(api):
    kept = api.ok("POST", "/v1/tasks", body={"title": "Owner's task body target"})
    other = api.ok("POST", "/v1/tasks", body={"title": "Agent's task body target"})
    task = api.ok("POST", "/v1/nodes", body={"kind": "task", "title": "Owner's task for agents",
                                              "body": f"[owner](task:{kept['number']})"})
    ref = f"/v1/tasks/{task['id']}"
    edited = api.ok("PATCH", ref, token="agents", body={"body": f"[agent](task:{other['number']})"})
    assert edited["trust"] == "owner"
    # The agent may edit the body, but not retract the owner's edge or mint a new one at owner trust.
    assert links(api, task["id"], "links_to") == sorted([kept["title"], other["title"]])
    api.ok("PATCH", ref, token="agents", body={"body": "no links"})
    assert links(api, task["id"], "links_to") == [kept["title"]]
    api.ok("PATCH", ref, body={"body": "no links"})
    assert links(api, task["id"], "links_to") == [kept["title"]]
    api.ok("PATCH", ref, body={"body": "still no links"})
    assert links(api, task["id"], "links_to") == []


def test_task_body_links_respect_clearance_at_both_ends(api):
    target = api.ok("POST", "/v1/tasks", body={"title": "Task body public target"})
    private = api.ok("POST", "/v1/tasks", body={"title": "Task body hidden source", "tags": ["own"],
                                               "body": f"[public](task:{target['number']})"})
    assert links(api, target["id"], "linked from") == [private["title"]]
    assert api.ok("GET", f"/v1/nodes/{target['id']}", token="agents")["links"] == []
    assert api("PATCH", f"/v1/tasks/{private['id']}", token="agents", body={"body": ""}).status == 404

    guessed = f"[hidden](task:{private['number']})"
    task = api.ok("POST", "/v1/tasks", token="agents", body={"title": "Task body hidden target", "body": guessed})
    assert links(api, task["id"], "links_to") == []
    ref = f"/v1/tasks/{task['id']}"
    # Even at agent trust, an edge to a target hidden from that agent is not theirs to retract.
    api.ok("PATCH", ref, body={"body": "See " + guessed})
    assert links(api, task["id"], "links_to") == [private["title"]]
    api.ok("PATCH", ref, token="agents", body={"body": ""})
    assert api.ok("GET", f"/v1/nodes/{task['id']}", token="agents")["links"] == []
    assert links(api, task["id"], "links_to") == [private["title"]]
    api.ok("PATCH", ref, body={"body": "No links now"})
    assert links(api, task["id"], "links_to") == []


def test_task_token_writes_the_body_but_not_its_edges(api):
    target = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Beyond a task token"})
    other = api.ok("POST", "/v1/tasks", body={"title": "Another task token target"})
    text = f"[note](brain:{target['id']})"
    task = api.ok("POST", "/v1/tasks", token="tasks", body={"title": "Limited task token source", "body": text})
    assert task["body"] == text and links(api, task["id"], "links_to") == []
    ref = f"/v1/tasks/{task['id']}"
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"body": text})
    assert links(api, task["id"], "links_to") == []
    api.ok("PATCH", ref, body={"body": "See " + text})
    assert links(api, task["id"], "links_to") == [target["title"]]
    replacement = f"[other](task:{other['number']})"
    edited = api.ok("PATCH", ref, token="tasks", body={"body": replacement})
    assert edited["body"] == replacement and links(api, task["id"], "links_to") == [target["title"]]


@pytest.mark.parametrize("current_base", [False, True], ids=["stale-base", "current-base"])
def test_repeat_reset_does_not_resolve_another_writers_links(api, current_base):
    kept = api.ok("POST", "/v1/tasks", body={"title": "Owner's original link"})
    private = api.ok("POST", "/v1/tasks", body={"title": "Owner's private target", "tags": ["own"]})
    original = f"[keep](task:{kept['number']})"
    task = api.ok("POST", "/v1/tasks", body={"title": "Shared checklist", "body": original,
                                            "due": "2026-08-01", "recur": "+1d"})
    ref = f"/v1/tasks/{task['id']}"
    guessed = f"- [x] [private](task:{private['number']})"
    api.ok("PATCH", ref, token="agents", body={"body": guessed})
    # The privileged caller echoes either its stale snapshot or the agent's current body.
    current = api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"kind": "task"})
    assert links(api, task["id"], "links_to") == [kept["title"]]
    snapshot = current if current_base else task
    done = api.ok("PATCH", ref, body={"state": "done", "body": snapshot["body"], "base_revision": snapshot["revision"]})
    assert done["body"] == guessed.replace("[x]", "[ ]") and done["props"]["due"] == "2026-08-02"
    assert links(api, task["id"], "links_to") == [kept["title"]]
    # When the owner actually writes the body while completing, process the new links.
    api.ok("PATCH", ref, body={"body": guessed, "state": "done"})
    assert links(api, task["id"], "links_to") == [private["title"]]


def test_completion_accepts_an_old_body_over_the_link_limit(api):
    names = " ".join(f"[x](task:{1000000 + i})" for i in range(brain_server.BODY_LINK_LIMIT + 1))
    # A task-only writer stores text without processing its links, like a body from before 0.12.
    task = api.ok("POST", "/v1/tasks", token="tasks", body={"title": "Long checklist", "body": "- [X] " + names,
                                                             "due": "2026-08-01", "recur": "+1d"})
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"body": task["body"]})
    done = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    assert done["body"] == "- [ ] " + names and done["props"]["due"] == "2026-08-02"


def test_deleted_task_hides_edges_without_retracting_them(api):
    target = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Neighbor of deleted task"})
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    task = api.ok("POST", "/v1/tasks", body={"title": "Task to delete", "body": f"[out](brain:{target['id']})"})
    api.ok("PATCH", f"/v1/nodes/{target['id']}", body={"body": f"[back](task:{task['number']})"})
    before = api.ok("GET", f"/v1/nodes/{target['id']}")["links"]
    assert {link["rel"] for link in before} == {"links_to", "linked from"}
    # A task-only token can delete this task, but cannot retract either edge.
    ref = f"/v1/tasks/{task['id']}"
    api.ok("PATCH", ref, token="tasks", body={"deleted": True})
    assert api.ok("GET", f"/v1/nodes/{target['id']}")["links"] == []
    feed = api.ok("GET", f"/v1/changes?after={start}")
    events = [c for c in feed["changes"] if c.get("node", {}).get("id") == task["id"]]
    assert len(events) == 1 and events[0]["op"] == "deleted" and events[0]["node"]["deleted_at"]
    assert not any("edge" in c for c in feed["changes"])
    api.ok("PATCH", ref, token="tasks", body={"deleted": False})
    assert api.ok("GET", f"/v1/nodes/{target['id']}")["links"] == before
    restored = api.ok("GET", f"/v1/changes?after={feed['cursor']}")["changes"]
    assert [(c["op"], c["node"]["id"], c["node"]["deleted_at"]) for c in restored] == [
        ("restored", task["id"], None)]


def test_body_links_skip_the_entire_matching_fence():
    body = ("````md\r\n```\r\n[short closer](task:1)\r\n"
            "~~~~\r\n[other character](task:2)\r\n"
            "```` not a closer\r\n[still fenced](task:3)\r\n"
            "`````  \r\n[outside](task:4)")
    assert brain_server.body_links(body) == {"task:4"}


def test_links_are_read_in_linear_time():
    """A long line of "[", or of links whose target never closes, is read at once: it is read while the write
    holds the change lock."""
    for text in ("[" * 300000, "[a](x" * 60000, "[a](x[a](x" * 30000 + ")"):
        started = time.monotonic()
        brain_server.body_links(text)
        assert time.monotonic() - started < 2, text[:20]


def test_a_body_names_at_most_so_many_links(api):
    limit = brain_server.BODY_LINK_LIMIT
    for count, status in ((limit, 200), (limit + 1, 400)):
        text = " ".join(f"[x](task:{1000000 + i})" for i in range(count))
        answer = api("POST", "/v1/nodes", body={"kind": "note", "title": f"{count} links", "body": text})
        assert answer.status == status, answer.body
    assert str(limit) in answer.json()["error"]
    held = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Too many links later", "body": "none"})
    refused = api("PATCH", f"/v1/nodes/{held['id']}", body={"body": text})
    assert refused.status == 400 and api.ok("GET", f"/v1/nodes/{held['id']}")["body"] == "none"


def test_a_link_trusted_above_its_writer_stays_until_one_who_may_retract_it_drops_it(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Linked at owner trust", "tags": ["prv"]})
    held = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Owner's note, then an agent's",
                                             "tags": ["prv"], "body": f"[the task](task:{task['number']})"})
    ref = f"/v1/nodes/{held['id']}"
    assert held["trust"] == "owner" and links(api, held["id"], "links_to") == ["Linked at owner trust"]
    api.ok("PATCH", ref, body={"trust": "agent"})
    edited = api.ok("PATCH", ref, token="agents", body={"body": "the link taken out"})
    assert edited["body"] == "the link taken out"
    assert links(api, held["id"], "links_to") == ["Linked at owner trust"]
    echoed = api.ok("PATCH", ref, body={"kind": "note", "body": edited["body"]})
    assert [link["title"] for link in echoed["links"]] == ["Linked at owner trust"]
    api.ok("PATCH", ref, body={"body": "still without it"})
    assert links(api, held["id"], "links_to") == []


def test_whoever_may_change_a_note_may_drop_its_links(api):
    """A body edge carries the note's trust, not its writer's: the owner's link on an agent's note is the
    agent's to take out."""
    target = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Linked by the owner", "tags": ["prv"]})
    held = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "Agent's note", "tags": ["prv"]})
    api.ok("PATCH", f"/v1/nodes/{held['id']}", body={"body": f"[x](brain:{target['id']})"})
    assert links(api, held["id"], "links_to") == ["Linked by the owner"]
    api.ok("PATCH", f"/v1/nodes/{held['id']}", token="agents", body={"body": "no link"})
    assert links(api, held["id"], "links_to") == []


def test_a_link_to_a_hidden_record_is_a_link_to_nothing(api):
    # The answer to a write carries the links it made.
    seen = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Seen by agents", "tags": ["prv"]})
    made = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "Agent link seen",
                                                             "body": f"[x](brain:{seen['id']})", "tags": ["prv"]})
    assert [(link["rel"], link["title"]) for link in made["links"]] == [("links_to", "Seen by agents")], made
    edited = api.ok("PATCH", f"/v1/nodes/{made['id']}", token="agents", body={"body": "[x](brain:nowhere)"})
    assert edited["links"] == [], edited
    edited = api.ok("PATCH", f"/v1/nodes/{made['id']}", token="agents", body={"body": f"[x](brain:{seen['id']})"})
    assert [link["title"] for link in edited["links"]] == ["Seen by agents"], edited

    hidden = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Hidden from agents", "tags": ["own"],
                                               "identifiers": [{"scheme": "doi", "value": "10.1000/hidden"}]})
    answers = []
    for target in (f"brain:{hidden['id']}", "brain:01900000-0000-7000-8000-000000000000",
                   "doi:10.1000/hidden", "doi:10.1000/missing"):
        answer = api("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "Agent links",
                                                                 "body": f"[x]({target})", "tags": ["prv"]})
        assert answer.status == 200, answer.body
        made = answer.json()
        assert made["links"] == [], made
        answers.append({k: v for k, v in made.items() if k not in ("id", "body", "created_at", "updated_at")})
        assert api.ok("GET", f"/v1/nodes/{made['id']}", token="agents")["links"] == []
        assert api.ok("GET", f"/v1/nodes/{made['id']}")["links"] == []
    assert all(answer == answers[0] for answer in answers), answers
    assert links(api, hidden["id"], "linked from") == []


def test_mcp_edits_with_a_revision_and_only_what_it_shows(api):
    held = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "MCP note", "body": "short"})
    failed, text = mcp(api, "brain_edit", id=held["id"], body="no revision")
    assert failed and "expect_revision" in text, text
    failed, text = mcp(api, "brain_edit", id=held["id"], body="longer now", expect_revision=held["revision"])
    assert not failed and "longer now" in text, text
    long = api.ok("POST", "/v1/nodes", token="agents", body={
        "kind": "note", "title": "Long MCP note", "body": "x" * (brain_server.MCP_BODY_LIMIT + 1)})
    failed, text = mcp(api, "brain_edit", id=long["id"], body="cut", expect_revision=long["revision"])
    assert failed and "brain command" in text, text
    assert api.ok("GET", f"/v1/nodes/{long['id']}")["body"] == "x" * (brain_server.MCP_BODY_LIMIT + 1)
    # What does not replace the body is changed as before.
    failed, text = mcp(api, "brain_edit", id=long["id"], title="Long MCP note, renamed", expect_revision=long["revision"])
    assert not failed and "renamed" in text, text


def test_mcp_changes_a_task_body_only_if_it_shows_all_of_it(api):
    long = api.ok("POST", "/v1/tasks", token="agents", body={
        "title": "Long MCP task", "body": "x" * (brain_server.MCP_BODY_LIMIT + 1)})
    ref = f"task:{long['number']}"
    failed, text = mcp(api, "brain_task", id=ref, body="cut")
    assert failed and "brain command" in text, text
    assert api.ok("GET", f"/v1/nodes/{ref}")["body"] == "x" * (brain_server.MCP_BODY_LIMIT + 1)
    failed, text = mcp(api, "brain_task", id=ref, state="next")
    assert not failed and api.ok("GET", f"/v1/nodes/{ref}")["props"]["state"] == "next", text
    short = api.ok("POST", "/v1/tasks", token="agents", body={"title": "Short MCP task", "body": "short"})
    failed, text = mcp(api, "brain_task", id=f"task:{short['number']}", body="longer now")
    assert not failed and api.ok("GET", f"/v1/nodes/task:{short['number']}")["body"] == "longer now", text


def test_mcp_task_batch_checks_each_body_at_its_turn(api):
    new = {"op": "add", "title": "MCP batch task", "body": "z" * (brain_server.MCP_BODY_LIMIT + 1),
           "client_id": "mcp-batch-body"}
    ref = "client:mcp-batch-body"
    failed, text = mcp(api, "brain_task_batch", operations=[new, {"op": "set", "ref": ref, "body": "cut"}])
    assert failed and "line 2" in text and "brain command" in text
    assert api("GET", f"/v1/nodes/{ref}").status == 404
    failed, text = mcp(api, "brain_task_batch", operations=[new, {"op": "done", "ref": ref}])
    assert not failed and "MCP batch task" in text, text
    assert api.ok("GET", f"/v1/nodes/{ref}")["props"]["state"] == "done"


def test_mcp_task_fields_are_nullable_only_in_batch(api):
    out = api.ok("POST", "/mcp", token="agents", body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in out["result"]["tools"]}
    single = schemas["brain_task"]
    fields = ("body", "state", "priority", "due", "scheduled", "recur", "waiting_on")
    assert all(single[name]["type"] == "string" for name in fields)
    assert single["state"]["enum"] == ["todo", "next", "waiting", "hold", "someday", "done", "cancelled"]
    assert single["priority"]["enum"] == ["A", "B", "C", ""]

    variants = schemas["brain_task_batch"]["operations"]["items"]["oneOf"]
    by_op = {v["properties"]["op"]["const"]: v["properties"] for v in variants}
    for operation in ("add", "set"):
        props = by_op[operation]
        assert all(props[name]["type"] == ["string", "null"] for name in fields)
        assert None in props["state"]["enum"] and None in props["priority"]["enum"]


def test_mcp_task_batch_declares_its_operation_limit(api):
    out = api.ok("POST", "/mcp", token="agents", body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tool = next(t for t in out["result"]["tools"] if t["name"] == "brain_task_batch")
    assert tool["inputSchema"]["properties"]["operations"]["maxItems"] == 500


def test_mcp_task_batch_requires_title_even_for_replayed_add(api):
    new = {"op": "add", "title": "MCP replay", "client_id": "mcp-replay-title"}
    failed, text = mcp(api, "brain_task_batch", operations=[new])
    assert not failed, text
    failed, text = mcp(api, "brain_task_batch", operations=[{"op": "add", "client_id": new["client_id"]}])
    assert failed and "line 1" in text and "title" in text, text


def test_mcp_task_batch_reports_merge_clashes_without_body_contents(api):
    base, current, incoming = "original private text", "server private text", "incoming private text"
    task = api.ok("POST", "/v1/tasks", token="agents", body={"title": "MCP merge", "body": base})
    api.ok("PATCH", "/v1/tasks/" + task["id"], token="agents", body={"body": current})
    failed, text = mcp(api, "brain_task_batch", operations=[{"op": "set", "ref": task["id"],
                       "base_revision": task["revision"], "body": incoming}])
    assert not failed and "body" in text, text
    assert all(value not in text for value in (base, current, incoming)), text


def test_mcp_task_batch_delete_needs_a_current_revision(api):
    task = api.ok("POST", "/v1/tasks", token="agents", body={"title": "MCP deletion"})
    ref, revision = task["id"], task["revision"]
    delete = {"op": "set", "ref": ref, "deleted": True}
    for precondition in ({}, {"base_revision": revision}, {"expect_revision": None}, {"expect_revision": True}):
        failed, text = mcp(api, "brain_task_batch", operations=[{**delete, **precondition}])
        assert failed and "line 1" in text and "expect_revision" in text, text
    # A preceding operation can make an otherwise correct revision stale.
    failed, text = mcp(api, "brain_task_batch", operations=[
        {"op": "set", "ref": ref, "priority": "B"}, {**delete, "expect_revision": revision}])
    assert failed and "line 2" in text and "revision" in text, text
    assert api.ok("GET", "/v1/nodes/" + ref)["revision"] == revision
    failed, text = mcp(api, "brain_task_batch", operations=[{**delete, "expect_revision": revision}])
    assert not failed and "deleted" in text, text
    assert api.ok("GET", "/v1/nodes/" + ref)["deleted_at"]


def test_mcp_task_batch_opening_needs_revision_and_owner_trust(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "MCP protected", "tags": ["prv", "errand"]})
    ref, path = task["id"], "/v1/nodes/" + task["id"]
    for tags in (["PrV"], ":errand:ＰＲＶ:"):
        failed, text = mcp(api, "brain_task_batch", token="owner",
                           operations=[{"op": "set", "ref": ref, "remove_tags": tags}])
        assert failed and "expect_revision" in text, text
    # Neither dropping an ordinary tag nor supplying a whole list opens the task.
    failed, text = mcp(api, "brain_task_batch", operations=[
        {"op": "set", "ref": ref, "remove_tags": ["errand"]}, {"op": "set", "ref": ref, "tags": ["shop"]}])
    assert not failed, text
    held = api.ok("GET", path)
    assert held["tags"] == ["prv", "shop"]
    opening = {"op": "set", "ref": ref, "remove_tags": ":ＰＲＶ:", "expect_revision": held["revision"]}
    failed, text = mcp(api, "brain_task_batch", operations=[opening])
    assert failed and "owner trust" in text, text
    assert api("GET", path, token="chatbots").status == 404
    failed, text = mcp(api, "brain_task_batch", token="owner", operations=[opening])
    assert not failed and api.ok("GET", path, token="chatbots")["tags"] == ["shop"], text


def test_mcp_task_batch_does_not_identify_uncleared_tags(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "MCP open"})
    # A request for a cleared hiding tag needs a revision even when the tag is
    # absent. A guessed tag outside clearance is indistinguishable from an ordinary tag.
    patch = {"op": "set", "ref": task["id"]}
    failed, text = mcp(api, "brain_task_batch", operations=[{**patch, "remove_tags": ["prv"]}])
    assert failed and "expect_revision" in text, text
    for absent in ("own", "not-on-this-task"):
        failed, text = mcp(api, "brain_task_batch", operations=[{**patch, "remove_tags": [absent]}])
        assert not failed and "unchanged" in text, text
