"""Catching up (020-catching-up.sql, docs/API.md §6): the list of what changed,
who is shown what in it, the owner's position, closing records, and the task
an unread one holds. On a database of the module's own (module_api): the
position is one for all of brain."""

import json
import os
import subprocess
import sys
import uuid

import brain_format
import brain_server
import pytest
from conftest import HIDING, SRC, client, serving
from test_cli import CLI
from test_migration import SYSTEM

CLOSING = "closing-record"


@pytest.fixture
def api(module_api):
    return module_api


def word():
    return f"w{uuid.uuid4().hex[:10]}"


def make(api, title, token="agents", kind="note", **fields):
    if kind == "task":
        return api.ok("POST", "/v1/tasks", token=token, body={"title": title, **fields})
    return api.ok("POST", "/v1/nodes", token=token, body={"kind": kind, "title": title, **fields})


def patch(api, record, token="owner", **fields):
    return api.ok("PATCH", f"/v1/nodes/{record['id']}", token=token, body=fields)


def listing(api, token="owner", **query):
    query = "&".join(f"{key}={value}" for key, value in {"limit": 200, **query}.items())
    return api.ok("GET", f"/v1/catchup?{query}", token=token)


def of(api, record, token="owner", **query):
    return [c for c in listing(api, token, **query)["changes"] if c["node"]["id"] == record["id"]]


def ops(changes):
    return [(c["op"], c["node"]["title"]) for c in changes]


def seen(api, cursor=None, token="owner"):
    return api("POST", "/v1/catchup/seen", token=token, body={"cursor": cursor or listing(api)["cursor"]})


def ack(api, record, token="owner", **more):
    """With the cursor of a list shown just now, unless one is given."""
    body = {"id": record["id"], "cursor": listing(api)["cursor"], **more}
    return api("POST", "/v1/catchup/acknowledged", token=token, body=body)


def tool(api, token="owner", **args):
    result = api.ok("POST", "/mcp", token=token, body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "brain_changes", "arguments": args}})["result"]
    text = result["content"][0]["text"]
    return result.get("isError", False), text


# --- clearance ----------------------------------------------------------------

def nowhere(api, record, *words, token="chatbots"):
    """Neither the record nor any of its words are in any answer to the token."""
    for query in ({}, {"new": 1}, {"kind": "note,task,session"}, {"tag": CLOSING}):
        text = json.dumps(listing(api, token, **query))
        assert record["id"] not in text and not any(w in text for w in words), query
    text = tool(api, token, limit=200)[1]
    assert record["id"] not in text and not any(w in text for w in words)


def test_a_hidden_record_is_not_listed(api):
    title, body = word(), word()
    hidden = make(api, title, body=body, tags=["prv"])
    patch(api, hidden, token="agents", body=body + " more")
    nowhere(api, hidden, title, body)
    assert len(of(api, hidden, "agents")) == 2
    own = make(api, word(), token="owner", tags=["own"])
    assert of(api, own, "agents") == [] and len(of(api, own)) == 1


def test_a_write_made_while_the_record_was_hidden_stays_hidden(api):
    before, body, after = word(), word(), word()
    note = make(api, before, token="owner", body=body, tags=["prv"])
    patch(api, note, body=body + " and more")
    patch(api, note, title=after, body="open text", remove_tags=["prv"])
    assert ops(of(api, note, "chatbots")) == [("changed", after)]
    text = json.dumps(listing(api, "chatbots"))
    assert before not in text and body not in text
    assert ops(of(api, note)) == [("changed", after), ("changed", before), ("created", before)]


def test_a_hiding_tag_added_later_hides_the_writes_before_it(api):
    title, body = word(), word()
    note = make(api, title, token="owner", body=body)
    assert len(of(api, note, "chatbots")) == 1
    patch(api, note, add_tags=["prv"])
    nowhere(api, note, title, body)


def test_done_does_not_tell_of_a_hidden_version(api):
    """Done while hidden, then shown: the open write is no completion, and the hidden one is not there."""
    task = make(api, word(), token="owner", kind="task", tags=["prv"])
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    patch(api, task, remove_tags=["prv"])
    (shown,) = of(api, task, "chatbots")
    assert shown["done"] is False and shown["node"]["state"] == "done"
    assert [c["done"] for c in of(api, task)] == [False, True, False]


def test_a_deleted_record_gives_no_text_and_a_restored_one_does(api):
    title, body = word(), word()
    note = make(api, title, token="owner", body=body)
    patch(api, note, deleted=True)
    for token in ("owner", "chatbots"):
        gone = of(api, note, token)
        # What the feed gives today: the title.
        assert ops(gone) == [("deleted", title), ("created", title)]
        assert [c["node"]["excerpt"] for c in gone] == ["", ""]
        assert body not in json.dumps(listing(api, token))
    patch(api, note, deleted=False)
    back = of(api, note, "chatbots")
    assert ops(back)[0] == ("restored", title) and back[0]["node"]["excerpt"] == body
    hidden = make(api, word(), token="owner", tags=["prv"])
    patch(api, hidden, deleted=True)
    nowhere(api, hidden, hidden["title"])


def test_hidden_writes_do_not_show_in_the_cursors(api):
    make(api, word())
    assert seen(api).status == 200
    before = listing(api, "chatbots")
    make(api, word(), token="owner", tags=["own"])
    assert seen(api).status == 200
    after = listing(api, "chatbots")
    assert (after["cursor"], after["seen"]["cursor"]) == (before["cursor"], before["seen"]["cursor"])
    assert listing(api)["cursor"] > after["cursor"]
    assert listing(api, "chatbots", new=1)["changes"] == []


def test_when_the_owner_caught_up_is_told_to_who_sees_every_record(api):
    """The time moves with writes a caller may not see, though its cursor does not."""
    make(api, word())
    assert seen(api).json()["seen"].keys() == {"cursor", "at"}
    before = {token: listing(api, token)["seen"] for token in ("agents", "chatbots", "laptop")}
    make(api, word(), token="owner", tags=["own"])
    assert seen(api).status == 200
    for token, shown in before.items():
        assert shown.keys() == {"cursor"} and listing(api, token)["seen"] == shown, token
        assert json.loads(tool(api, token)[1])["seen"] == shown
    assert listing(api, "reader")["seen"].keys() == {"cursor", "at"}


def test_the_log_messages_and_brains_own_writes_are_not_listed(api):
    line = api.ok("POST", "/v1/log/lines", token="agents", body={"text": word()})
    for query in ({}, {"kind": "line,message,block"}):
        assert line["id"] not in json.dumps(listing(api, **query))
    actors = {c["by"]["actor"] for c in listing(api)["changes"]}
    assert actors <= {"Yanni", "agents@test", "chatbots@test"}


# --- the list -----------------------------------------------------------------

def test_an_entry_has_the_fields_of_the_contract(api):
    task = make(api, "A task to list", kind="task", tags=["listed"], body="x" * 400)
    (entry,) = of(api, task)
    assert entry.keys() == {"cursor", "at", "op", "done", "new", "by", "node"}
    assert entry["by"] == {"actor": "agents@test", "owner": False}
    assert entry["at"].endswith("Z") and entry["cursor"].isdigit()
    assert entry["node"] == {"id": task["id"], "number": task["number"], "kind": "task", "title": "A task to list",
                             "tags": ["listed"], "state": "todo", "excerpt": "x" * 300}


def test_each_write_shows_the_record_as_it_left_it(api):
    note = make(api, "first", body="one")
    patch(api, note, token="agents", title="second", body="two")
    assert [(c["op"], c["node"]["title"], c["node"]["excerpt"]) for c in of(api, note)] == [
        ("changed", "second", "two"), ("created", "first", "one")]
    assert of(api, note)[0]["node"]["number"] is None and of(api, note)[0]["node"]["state"] is None


def test_owner_is_the_trust_of_the_write_not_of_the_record_or_a_name(api):
    task = make(api, word(), token="owner", kind="task")
    api.ok("PATCH", f"/v1/tasks/{task['id']}", token="agents", body={"state": "next"})
    api.ok("PATCH", f"/v1/tasks/{task['id']}", token="laptop", body={"body": "mine"})
    assert [(c["by"]["actor"], c["by"]["owner"]) for c in of(api, task)] == [
        ("Yanni", True), ("agents@test", False), ("Yanni", True)]


def test_a_write_from_before_trust_was_kept(api, cluster):
    """Old rows have no trust: the record's own tells it, but for a changed task."""
    note, task = make(api, word(), token="owner"), make(api, word(), token="owner", kind="task")
    theirs = make(api, word())
    for record in (note, theirs):
        patch(api, record, body="later")
    api.ok("PATCH", f"/v1/tasks/{task['id']}", token="agents", body={"state": "next"})
    db = api.config["database"].split("dbname=")[1].split()[0]
    ids = ",".join(f"'{r['id']}'" for r in (note, task, theirs))
    cluster["psql"](f"UPDATE change SET trust = NULL WHERE node_id IN ({ids})", db=db)
    owners = lambda record: [c["by"]["owner"] for c in of(api, record)]  # noqa: E731
    assert owners(note) == [True, True]
    assert owners(task) == [False, True]
    assert owners(theirs)[-1] is False


def test_done_is_the_write_that_completed_the_task(api):
    task = make(api, word(), kind="task")
    for fields in ({"state": "next"}, {"state": "done"}, {"body": "a note after"}, {"state": "todo"}, {"state": "done"}):
        api.ok("PATCH", f"/v1/tasks/{task['id']}", token="agents", body=fields)
    assert [c["done"] for c in of(api, task)] == [True, False, False, True, False, False]
    dropped = make(api, word(), kind="task")
    api.ok("PATCH", f"/v1/tasks/{dropped['id']}", token="agents", body={"state": "cancelled"})
    assert [c["done"] for c in of(api, dropped)] == [False, False]


def test_paging_back_with_writes_in_between(api):
    tag = word()
    notes = [make(api, f"page {i}", tags=[tag]) for i in range(7)]
    page = listing(api, tag=tag, limit=3)
    newest, got = page["cursor"], list(page["changes"])
    assert page["more"] is True and got[0]["cursor"] == newest
    while page["more"]:
        make(api, "written in between", tags=[tag])
        patch(api, notes[0], token="agents", body=word())
        page = listing(api, tag=tag, limit=3, before=page["changes"][-1]["cursor"])
        got += page["changes"]
    assert [c["node"]["title"] for c in got] == [f"page {i}" for i in reversed(range(7))]
    since = listing(api, tag=tag, after=newest)
    assert len(since["changes"]) == 4 and since["more"] is False
    nothing = listing(api, after=since["cursor"])
    assert nothing["changes"] == [] and nothing["cursor"] == since["cursor"]


def test_the_cursor_never_lies_below_the_one_given(api):
    """A write already listed is not listed again when its record was hidden for a while."""
    note = make(api, word())
    mine = listing(api, "chatbots")["cursor"]
    patch(api, note, add_tags=["own"])
    hidden = listing(api, "chatbots", after=mine)
    assert hidden["changes"] == [] and hidden["cursor"] == mine
    patch(api, note, remove_tags=["own"])
    since = listing(api, "chatbots", after=hidden["cursor"])
    assert [c["op"] for c in since["changes"]] == ["changed"] and since["cursor"] > mine


@pytest.mark.parametrize("over_mcp", [False, True])
def test_an_answer_is_of_one_moment(api, monkeypatch, over_mcp):
    """A record hidden while the answer is made is in it with its cursor, or neither is."""
    tag = word()
    note = make(api, "seen for a moment", tags=[tag])
    position = brain_server.owners_position

    def meanwhile(*args):
        monkeypatch.setattr(brain_server, "owners_position", position)
        patch(api, note, add_tags=["own"])
        return position(*args)
    monkeypatch.setattr(brain_server, "owners_position", meanwhile)
    out = json.loads(tool(api, "chatbots", tag=tag)[1]) if over_mcp else listing(api, "chatbots", tag=tag)
    assert [c["cursor"] for c in out["changes"]] == [out["cursor"]]
    assert listing(api, "chatbots", tag=tag)["changes"] == []


def test_filters_by_kind_and_tag_go_together(api):
    tag = word()
    note, task = make(api, "n", tags=[tag]), make(api, "t", kind="task", tags=[tag])
    ids = lambda **query: {c["node"]["id"] for c in listing(api, **query)["changes"]}  # noqa: E731
    assert ids(tag=tag) == {note["id"], task["id"]}
    assert ids(tag=tag, kind="task") == {task["id"]}
    assert ids(tag=tag.upper()) == ids(tag=tag)
    assert ids(tag=tag, new=1) == {note["id"], task["id"]}
    assert ids(tag=word()) == set()


@pytest.mark.parametrize("query", ["before=x", "after=-1", "limit=no"])
def test_a_wrong_argument_is_refused(api, query):
    assert api("GET", f"/v1/catchup?{query}").status == 400


def test_the_tool_answers_as_the_route_does(api):
    tag = word()
    make(api, "for the tool", tags=[tag])
    failed, text = tool(api, "chatbots", tag=tag, limit=5)
    assert not failed and json.loads(text) == listing(api, "chatbots", tag=tag, limit=5)
    assert json.loads(tool(api, "chatbots", new=True, tag=tag)[1])["changes"][0]["new"] is True
    assert tool(api, new="yes")[0] and tool(api, before="x")[0]
    tools = api.ok("POST", "/mcp", token="chatbots", body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    (described,) = [t for t in tools["result"]["tools"] if t["name"] == "brain_changes"]
    assert described["annotations"]["readOnlyHint"] is True


def test_a_page_stays_inside_the_read_budget(api):
    tag = word()
    for i in range(60):
        make(api, "漢" * 200, body="漢" * 300, tags=[tag])
    failed, text = tool(api, tag=tag, limit=200)
    page = json.loads(text)
    assert not failed and len(json.dumps(text)) <= brain_server.MCP_READ_BYTES
    assert page["more"] is True and 0 < len(page["changes"]) < 60
    rest = listing(api, tag=tag, before=page["changes"][-1]["cursor"])
    assert rest["changes"][0]["cursor"] < page["changes"][-1]["cursor"]


# --- the owner's position -------------------------------------------------------

def test_new_is_what_came_after_the_position(api):
    old = make(api, word())
    shown = listing(api)["cursor"]
    late = make(api, word())  # after the list was shown, before the owner said so
    answer = seen(api, shown)
    assert answer.status == 200 and answer.json()["seen"]["cursor"] == shown
    assert [c["new"] for c in of(api, old)] == [False] and [c["new"] for c in of(api, late)] == [True]
    assert {c["node"]["id"] for c in listing(api, new=1)["changes"] if "acknowledged" not in c["node"]} == {late["id"]}
    # Every caller is told the same, a chatbot too; and reading moved nothing.
    assert of(api, late, "chatbots", new=1) and listing(api)["seen"]["cursor"] == shown
    # Back it does not go.
    assert seen(api).status == 200
    assert seen(api, shown).json()["seen"]["cursor"] > shown
    assert of(api, late, new=1) == []


def test_only_an_owner_who_sees_everything_moves_the_position(api):
    make(api, word())
    before = listing(api)["seen"]
    cursor = listing(api, "chatbots")["cursor"]
    for token in ("agents", "chatbots", "laptop", "tasks", "notes", "reviews", "reader", "projector", "acknowledge"):
        assert seen(api, cursor, token).status == 403, token
    assert listing(api)["seen"] == before
    for body in ({}, {"cursor": 5}, {"cursor": "x"}, {"cursor": str(10**15)}, {"cursor": cursor, "more": 1}):
        assert api("POST", "/v1/catchup/seen", body=body).status == 400, body


def test_the_position_and_acknowledgements_are_not_in_the_list(api):
    record = make(api, word(), tags=[CLOSING])
    before = listing(api)
    assert seen(api).status == 200 and ack(api, record).status == 200
    after = listing(api)
    assert after["cursor"] == before["cursor"] and len(after["changes"]) == len(before["changes"])


# --- closing records --------------------------------------------------------------

def test_a_closing_record_is_new_until_it_is_acknowledged(api):
    record = make(api, word(), tags=[CLOSING], body="what was done")
    assert seen(api).status == 200
    (entry,) = of(api, record, new=1)
    assert entry["new"] is True and entry["node"]["acknowledged"] is None
    answer = ack(api, record)
    assert answer.status == 200 and answer.json().keys() == {"id", "at"} and answer.json()["id"] == record["id"]
    assert of(api, record, new=1) == []
    (entry,) = of(api, record)
    assert entry["new"] is False and entry["node"]["acknowledged"] == {"at": answer.json()["at"]}
    assert ack(api, record).json() == answer.json()  # a second time changes nothing
    # A tag leaves the text as it was read, new text does not. New once, on its newest write.
    patch(api, record, token="agents", add_tags=["filed"])
    assert of(api, record, new=1) == []
    patch(api, record, token="agents", body="what was done, and more")
    assert [c["new"] for c in of(api, record)] == [True, False, False]
    patch(api, record, deleted=True)
    assert of(api, record, new=1) and "acknowledged" not in of(api, record)[0]["node"]


def test_a_record_that_changed_since_the_list_is_not_acknowledged_unread(api):
    record = make(api, word(), tags=[CLOSING], body="one")
    shown = listing(api)["cursor"]
    patch(api, record, token="agents", body="two")
    assert ack(api, record, cursor=shown).status == 409
    assert ack(api, record, cursor=listing(api)["cursor"]).status == 200


def test_acknowledging_takes_the_cursor_of_what_was_shown(api):
    record = make(api, word(), tags=[CLOSING])
    for token in ("owner", "acknowledge"):
        assert api("POST", "/v1/catchup/acknowledged", token=token, body={"id": record["id"]}).status == 400
        for cursor in (None, "", 5, "x"):
            assert ack(api, record, token, cursor=cursor).status == 400, cursor
    assert of(api, record, new=1)


def test_who_may_acknowledge_and_what(api):
    record, hidden = make(api, word(), tags=[CLOSING]), make(api, word(), token="owner", tags=[CLOSING, "own"])
    for token in ("agents", "chatbots", "tasks", "notes", "reviews", "reader", "projector"):
        assert ack(api, record, token).status == 403, token
    note, task = make(api, word()), make(api, word(), kind="task", tags=[CLOSING])
    gone = make(api, word(), token="owner", tags=[CLOSING])
    patch(api, gone, deleted=True)
    unknown = {"id": str(uuid.uuid4())}
    for token in ("owner", "acknowledge"):
        for other in (note, task, gone, unknown):
            refused = ack(api, other, token)
            assert refused.status == 404
            assert refused.json()["error"] == f"no closing record {other['id']} within your clearance"
    # Hidden from the token: refused as one that does not exist.
    assert ack(api, hidden, "acknowledge").json()["error"] == f"no closing record {hidden['id']} within your clearance"
    done = ack(api, record, "acknowledge")
    assert done.status == 200 and done.json().keys() == {"id", "at"}
    assert ack(api, record, more=1).status == 400


def test_an_acknowledging_token_is_refused_on_every_other_route(api):
    """Walk the route table, so a route added later is refused by default."""
    some = make(api, word(), tags=[CLOSING])
    for method, template, _, handler in brain_server.ROUTES:
        if handler is brain_server.acknowledge:
            continue
        reply = api(method, template.replace("{ref}", some["id"]), token="acknowledge",
                    body={} if method in ("POST", "PATCH") else None)
        assert reply.status == 403, (method, template, reply.status)
    for method, path in (("GET", "/v1/catchup"), ("POST", "/v1/catchup/seen"), ("GET", f"/v1/nodes/{some['id']}"),
                         ("PATCH", f"/v1/nodes/{some['id']}"), ("GET", "/v1/changes"), ("GET", "/v1/whoami"),
                         ("GET", "/v1/search?q=x"), ("POST", "/v1/nodes"), ("POST", "/mcp")):
        assert api(method, path, token="acknowledge", body={} if method != "GET" else None).status == 403, path
    assert api("PROPFIND", "/dav/tasks/", token="acknowledge", basic=True, headers={"Depth": "1"}).status == 403


# --- the task an unread closing record holds ---------------------------------------

def closing(api, task, token="agents", **fields):
    return make(api, fields.pop("title", word()), token=token, tags=[CLOSING, *fields.pop("tags", [])],
                links=[{"type": "about", "to": task["id"]}], **fields)


def look(api, record, token="agents"):
    return api.ok("GET", f"/v1/nodes/{record['id']}", token=token)


def test_an_unread_closing_record_holds_its_task_and_those_that_wait_for_it(api):
    game, engine = make(api, "Game", kind="task"), make(api, "Engine", kind="task")
    api.ok("POST", "/v1/edges", token="agents", body={"src": game["id"], "type": "waits_for", "dst": engine["id"]})
    record = closing(api, engine, title="Engine is built")
    held = look(api, engine)
    assert held["may"] == "wait" and [(u["id"], u["title"]) for u in held["unread"]] == [(record["id"], "Engine is built")]
    refused = api("PATCH", f"/v1/tasks/{engine['id']}", token="agents", body={"state": "next"})
    assert refused.status == 409 and "finished, not read yet: Engine is built" in refused.json()["error"]
    assert "go-ahead" not in refused.json()["error"]
    # Done, and still those that wait for it are not free.
    done = api.ok("PATCH", f"/v1/tasks/{engine['id']}", token="agents", body={"state": "done"})
    assert "freed" not in done
    (wait,) = look(api, game)["waits_for"]
    assert wait["finished"] is False and [u["id"] for u in wait["unread"]] == [record["id"]]
    assert brain_format.waits(look(api, game)) == "waits for Engine (finished, not read yet: Engine is built)"
    assert ack(api, record, "acknowledge").status == 200
    assert look(api, engine)["may"] == look(api, game)["may"] == "go"
    assert look(api, game)["waits_for"][0]["finished"] is True and look(api, engine)["unread"] == []


def test_what_frees_a_task_from_a_closing_record(api):
    task = make(api, word(), kind="task")
    record = closing(api, task)
    assert look(api, task)["may"] == "wait"
    patch(api, record, deleted=True)
    assert look(api, task)["may"] == "go"
    patch(api, record, deleted=False)
    assert look(api, task)["may"] == "wait"
    patch(api, record, token="agents", remove_tags=[CLOSING])
    assert look(api, task)["may"] == "go"
    # Another link, or another note, holds nothing.
    make(api, word(), tags=[CLOSING], links=[{"type": "cites", "to": task["id"]}])
    make(api, word(), links=[{"type": "about", "to": task["id"]}])
    assert look(api, task)["may"] == "go"


def test_a_reader_is_not_held_by_a_record_it_may_not_see(api):
    task, title = make(api, word(), kind="task"), word()
    waiter = make(api, word(), kind="task")
    api.ok("POST", "/v1/edges", token="agents", body={"src": waiter["id"], "type": "waits_for", "dst": task["id"]})
    closing(api, task, title=title, tags=["prv"])
    assert look(api, task)["may"] == "wait"
    for record in (task, waiter):
        shown = look(api, record, "chatbots")
        assert title not in json.dumps(shown) and shown["unread"] == []
    assert look(api, task, "chatbots")["may"] == "go"


# --- the command line ---------------------------------------------------------------

@pytest.fixture
def brain(api, cluster, tmp_path):
    def run(*args, token="owner", code=0):
        env = {**os.environ, "BRAIN_URL": api.url, "BRAIN_TOKEN_FILE": str(cluster["root"] / f"{token}.token"),
               "BRAIN_AGENT": "1", "PYTHONPATH": str(SRC), "XDG_STATE_HOME": str(tmp_path / "state"), "TZ": "UTC"}
        done = subprocess.run([sys.executable, "-I", "-c", CLI, *args], capture_output=True, text=True, env=env,
                              cwd=tmp_path)
        assert done.returncode == code, done.stderr
        run.last = done
        return done.stdout if code in (0, 3) else done.stderr
    return run


def test_the_command_line_lists_marks_and_acknowledges(api, brain):
    assert "run brain catchup first" in brain("catchup", "--seen", code=1)
    note, record = make(api, "A note of today"), make(api, "Agent finished", tags=[CLOSING], body="It works.")
    patch(api, note, token="agents", body="more")
    text = brain("catchup")
    assert text.index("finished agents") < text.index("Agent finished") < text.index("A note of today")
    assert "It works." in text and "created, changed" in text and text.count("A note of today") == 1
    assert "--seen" in text and "--ack" in text
    # Written after the list was shown, and an agent's own look at the list: --seen means neither.
    late = make(api, "Came too late")
    brain("catchup", token="agents")
    brain("--json", "catchup")
    assert brain("catchup", "--seen").startswith("caught up to ")
    text = brain("catchup")
    assert "A note of today" not in text and "Came too late" in text and "Agent finished" in text
    assert of(api, late, new=1)
    assert "acknowledged" in brain("catchup", "--ack", record["id"][-8:])
    assert "Agent finished" not in brain("catchup")
    brain("catchup", "--seen")
    for _ in range(2):  # Whatever else this module left unread.
        for change in listing(api, new=1)["changes"]:
            ack(api, change["node"])
    assert brain("catchup").strip() == "nothing new"
    out = json.loads(brain("--json", "catchup"))
    assert out["changes"] == [] and out["cursor"] and out["more"] is False


def test_acknowledging_unlisted_shows_the_record_first(api, brain):
    record = make(api, "Never listed here", tags=[CLOSING], body="The result in full.")
    ref = record["id"][-8:]
    refused = brain("catchup", "--ack", ref, code=1)
    assert "nothing is acknowledged yet" in refused and of(api, record, new=1)
    shown = brain.last.stdout
    assert "Never listed here" in shown and "The result in full." in shown
    again = refused.strip().splitlines()[-1].split()[1:]
    assert again[:3] == ["catchup", "--ack", ref] and again[3] == "--cursor"
    # Changed after it was shown: to be shown again.
    patch(api, record, token="agents", body="Another result.")
    assert "has changed since" in brain(*again, code=1) and of(api, record, new=1)
    again = brain("catchup", "--ack", ref, code=1).strip().splitlines()[-1].split()[1:]
    assert "Another result." in brain.last.stdout
    assert "acknowledged" in brain(*again) and of(api, record, new=1) == []
    # Showing one record is no list: --seen has nothing to go by.
    assert "run brain catchup first" in brain("catchup", "--seen", code=1)
    assert "is not a closing record" in brain("catchup", "--ack", make(api, word())["id"], code=1)
    assert "--cursor" in brain("--json", "catchup", "--ack", ref, code=1)
    assert "--cursor goes with --ack" in brain("catchup", "--cursor", "1", code=2)


def test_a_part_of_the_list_is_not_what_seen_means(api, brain):
    brain("catchup")
    make(api, "Not in this part", tags=["elsewhere"])
    assert "does not count for --seen" in brain("catchup", "--tag", word())
    brain("catchup", "--seen")
    assert "Not in this part" in brain("catchup")


def test_an_agents_token_is_told_who_may(api, brain):
    make(api, word())
    brain("catchup", token="agents")
    refused = brain("catchup", "--seen", token="agents", code=1)
    assert "only the owner" in refused and "brain login" in refused and "brain --owner catchup --seen" in refused


def test_ready_answers_blocked_and_names_the_record(api, brain):
    task = make(api, "Built thing", kind="task", identifiers=[{"scheme": "project", "value": "thing"}])
    # As src/guide.md tells an agent to.
    record = json.loads(brain("--json", "add", "note", "The thing is built", "-t", CLOSING, "--link",
                              "about:project:thing", token="agents"))
    assert brain("task", "ready", task["number"], token="agents", code=3).strip() == (
        "Built thing finished, not read yet: The thing is built")
    assert json.loads(brain("--json", "task", "ready", task["number"], token="agents", code=3))["unread"]
    brain("catchup")
    brain("catchup", "--ack", record["id"])
    assert brain("task", "ready", task["number"], token="agents").strip() == "Built thing may start"


# --- the upgrade ----------------------------------------------------------------------

def test_the_upgrade_leaves_nothing_new_and_nothing_held(cluster, service_config, tmp_path):
    db = "brain_catchup_upgrade"
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    old = tmp_path / "migrations"
    old.mkdir()
    for file in (SRC / "migrations").glob("*.sql"):
        if file.name < "020":
            (old / file.name).write_text(file.read_text())
    config = {**service_config, "database": f"host={cluster['sockets']} dbname={db} user=brain", "migrations": str(old)}
    brain_server.migrate(config)
    # What a service of before wrote: a closing record about a task, and a hidden one.
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, SYSTEM, list(HIDING), "owner", "test")
        cur.execute("INSERT INTO node (kind, title, tags, trust) VALUES ('task', 'old task', '{}', 'agent') RETURNING id")
        task = cur.fetchone()["id"]
        for title, tags in (("old record", ["closing-record"]), ("old record", ["closing-record", "prv"]),
                            ("deleted record", ["closing-record"])):
            cur.execute("INSERT INTO node (kind, title, tags, trust) VALUES ('note', %s, %s, 'agent')"
                        " RETURNING id", (title, tags))
            cur.execute("INSERT INTO edge (src, dst, type, method, trust) VALUES (%s, %s, 'about', 'manual', 'agent')",
                        (cur.fetchone()["id"], task))
        cur.execute("UPDATE node SET deleted_at = now() WHERE title = 'deleted record' RETURNING id")
        deleted = {"id": cur.fetchone()["id"]}
    config["migrations"] = str(SRC / "migrations")
    brain_server.migrate(config)
    listening = dict(brain_server.LISTEN_DATABASE)
    try:
        with brain_server.make_server(config) as server, serving(server) as url:
            api = client(url, config)
            assert listing(api, new=1)["changes"] == [] and listing(api)["seen"] is not None
            held = look(api, {"id": task}, "owner")
            assert held["may"] == "go" and held["unread"] == []
            closing(api, held)
            assert look(api, held)["may"] == "wait" and len(listing(api, new=1)["changes"]) == 1
            # One that was deleted then was not there to be read.
            patch(api, deleted, deleted=False)
            assert [u["title"] for u in look(api, held)["unread"]][:1] == ["deleted record"]
    finally:
        brain_server.LISTEN_DATABASE.clear()
        brain_server.LISTEN_DATABASE.update(listening)
