"""What agents made for the owner (025-artifacts.sql, docs/API.md §15): one
record for one address, the state that follows from it, its news, and what a
client that may not see a record learns of it. On a database of the module's own:
the lists are of everything there is."""

import json
import os
import subprocess
import sys
import uuid

import brain_artifacts
import pytest
from test_cli import CLI

PAGE = "<!DOCTYPE html><title>Tide table</title><h1>Tides</h1><p>High water at noon.</p>"


@pytest.fixture
def api(module_api):
    return module_api


def word():
    return f"w{uuid.uuid4().hex[:10]}"


def address():
    return f"https://pages.example.org/{word()}"


def tell(api, token="agents", **fields):
    return api.ok("POST", "/v1/artifacts", token=token, body=fields)


def refused(api, status, token="agents", **fields):
    answer = api("POST", "/v1/artifacts", token=token, body=fields)
    assert answer.status == status, answer.body
    return answer.json()["error"]


def listing(api, token="owner", **query):
    out, query = [], {"limit": 200, **query}
    while True:
        page = api.ok("GET", "/v1/artifacts?" + "&".join(f"{k}={v}" for k, v in {**query, "offset": len(out)}.items()),
                      token=token)
        out += page["results"]
        if not page["more"]:
            return {**page, "results": out}


def of(api, record, token="owner", **query):
    return next((e for e in listing(api, token, **query)["results"] if e["id"] == record["id"]), None)


def caught_up(api):
    api.ok("POST", "/v1/catchup/seen", body={"cursor": listing(api)["cursor"]})


def seen(api, record, token="owner", cursor=None):
    return api("POST", "/v1/catchup/acknowledged", token=token,
               body={"id": record["id"], "cursor": cursor or listing(api)["cursor"]})


def answer(api, record, token="owner", cursor=None, **more):
    return api("POST", "/v1/artifacts/answered", token=token,
               body={"id": record["id"], "cursor": cursor or listing(api)["cursor"], **more})


def project(api, state="next", **fields):
    name = word()
    task = api.ok("POST", "/v1/tasks", body={"title": f"Project {name}", "state": state, **fields})
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"identifiers": [{"scheme": "project", "value": name}]})
    return name, task


def tool(api, name, token="agents", **args):
    result = api.ok("POST", "/mcp", token=token, body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": name, "arguments": args}})["result"]
    text = result["content"][0]["text"]
    return text if result.get("isError") else json.loads(text)


# --- one record for one address -------------------------------------------------

def test_the_same_address_is_the_same_record(api):
    url = address()
    made = tell(api, url=url, title="Tide board", about="High and low water", project="tides", version="v1",
                changed_at="2026-11-01T10:00:00+00:00")
    assert made["told"] == "new" and made["state"] == "current" and made["type"] == "page"
    assert made["open"] == {"url": url} and made["provider"] == "pages.example.org"
    assert made["state_by"] == {"actor": "agents@test", "owner": False} and made["state_at"]
    again = tell(api, url=url, title="Tide board", version="v1")
    assert (again["id"], again["told"]) == (made["id"], "unchanged")
    assert again["about"] == "High and low water" and again["changed_at"] == made["changed_at"]
    newer = tell(api, url=url, version="v2")
    assert (newer["id"], newer["told"], newer["version"]) == (made["id"], "updated", "v2")
    assert newer["changed_at"] > made["changed_at"]
    # Another agent keeps it true, the owner's program too.
    assert tell(api, token="chatbots", url=url, about="Tides")["about"] == "Tides"
    assert tell(api, token="owner", url=url, about="Tides, today")["id"] == made["id"]
    assert tell(api, url=url, state="current")["about"] == "Tides, today"


def test_a_file_on_a_machine(api):
    film = tell(api, host="ex44", path="/srv/films/launch.mp4", title="Launch film")
    assert film["type"] == "film" and film["open"] == {"host": "ex44", "path": "/srv/films/launch.mp4"}
    assert tell(api, host="ex44", path="/srv/films/launch.mp4", type="trailer")["id"] == film["id"]
    assert tell(api, host="nova", path="/srv/films/launch.mp4", title="Copy")["id"] != film["id"]
    # It moves: the record goes with it, and the old address still names it.
    moved = tell(api, id=film["id"], host="nova", path="/films/launch.mp4")
    assert moved["id"] == film["id"] and moved["open"]["host"] == "nova"
    again = tell(api, host="ex44", path="/srv/films/launch.mp4", about="x")
    assert again["id"] == film["id"] and again["open"]["host"] == "nova"


def test_what_is_refused(api):
    url = address()
    assert "title" in refused(api, 400, url=url)
    assert "say where" in refused(api, 400, title="Nowhere")
    for bad in ("ftp://x.org/a", "https://x.org/a#part", "javascript:alert(1)", "https://", 7):
        refused(api, 400, url=bad, title="x")
    for bad in ({"path": "/a"}, {"host": "ex44"}, {"host": "ex44", "path": "a/b"}, {"host": "ex44", "path": "/a/../b"},
                {"host": "Ex44!", "path": "/a"}, {"host": "ex44", "path": "/a", "url": url}):
        refused(api, 400, title="x", **bad)
    for bad in ({"state": "waits"}, {"state": "outdated"}, {"state": "replaced"}, {"state": "current", "question": "?"},
                {"why": "so"}, {"state": None, "why": "so"}, {"colour": "red"}, {"about": "two\nlines"},
                {"project": "project:x"}, {"moved": {"version": "2"}}, {"moved": {}}, {"replaces": "x"},
                {"source": {"host": "ex44", "paths": []}}, {"source": {"host": "ex44", "paths": [f"/{n}{'a' * 4000}" for n in range(3)]}}, {"source": {"host": "ex44", "paths": ["/a"], "commit": "HEAD"}}):
        refused(api, 400, url=url, title="x", **bad)
    assert of(api, {"id": None}) is None and not api.ok("GET", f"/v1/search?q={url.rpartition('/')[2]}")["results"]
    # The record is told of, not written by hand.
    made = tell(api, url=url, title="Board")
    ref = f"/v1/nodes/{made['id']}"
    assert api("POST", "/v1/nodes", body={"kind": "artifact", "title": "x"}).status == 400
    for bad in ({"set_props": {"type": "film"}}, {"props": {}}, {"unset_props": ["judged"]}, {"kind": "note"}, {"title": None}, {"title": " "}):
        assert api("PATCH", ref, body=bad).status == 400
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Plain"})
    assert api("PATCH", f"/v1/nodes/{note['id']}", body={"kind": "artifact"}).status == 400
    assert "no artifact" in refused(api, 409, id=note["id"])
    # Its title, words and tags are, and it can be deleted; then its address says so.
    assert api.ok("PATCH", ref, body={"title": "Our board", "add_tags": ["boards"], "deleted": True})["title"] == "Our board"
    assert "restore" in refused(api, 409, url=url, title="Board")
    assert of(api, made) is None


def test_a_page_brain_holds_becomes_the_artifact(api):
    url = address()
    held = api.ok("POST", "/v1/nodes", body={"kind": "note", "html": PAGE, "tags": ["sea"],
                                            "source": {"url": url, "version": "v1"}})
    refused(api, 403, url=url, about="An agent's word")  # the owner's note is not an agent's to change
    made = tell(api, token="owner", url=url, about="When to swim", project="tides")
    assert made["id"] == held["id"] and made["title"] == "Tide table" and made["about"] == "When to swim"
    assert made["open"] == {"url": url, "held": True} and made["version"] == "v1" and made["tags"] == ["sea"]
    node = api.ok("GET", f"/v1/nodes/{held['id']}")
    assert node["kind"] == "artifact" and "High water" in node["body"] and node["trust"] == "agent"
    assert api("GET", f"/v1/nodes/{held['id']}/html").body == PAGE.encode()
    # The page is brought in anew: the version the artifact tells of goes with it.
    api.ok("POST", "/v1/nodes", body={"kind": "note", "html": PAGE.replace("noon", "one"),
                                      "source": {"url": url, "version": "v2"}})
    now = of(api, held)
    assert now["version"] == "v2" and now["state"] == "current" and now["about"] == "When to swim"
    api.ok("POST", "/v1/nodes", body={"kind": "note", "html": PAGE.replace("noon", "one"),
                                      "source": {"url": url, "version": "v3"}})
    assert of(api, held)["version"] == "v3"
    assert api("PATCH", f"/v1/nodes/{held['id']}", body={"html": PAGE}).status == 200
    # An artifact told of first takes the page in.
    other = address()
    first = tell(api, url=other, title="Later held", about="Told first", version="a")
    api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": PAGE, "source": {"url": other, "version": "b"}})
    entry = of(api, first)
    assert entry["open"] == {"url": other, "held": True} and entry["about"] == "Told first" and entry["version"] == "b"
    # A page without an address of its own is opened from brain.
    bare = api.ok("POST", "/v1/nodes", body={"kind": "note", "html": PAGE, "title": "Bare"})
    assert tell(api, token="owner", id=bare["id"])["open"] == {"held": True}
    closing = api.ok("POST", "/v1/nodes", body={"kind": "note", "html": PAGE, "tags": ["closing-record"]})
    assert "stays a note" in refused(api, 409, id=closing["id"])


def test_a_note_keeps_what_it_had(api):
    name = word()
    linked = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": f"Linked {name}"})
    note = api.ok("POST", "/v1/nodes", body={
        "kind": "note", "html": PAGE + f'<a href="brain:{linked["id"]}">x</a>', "title": "Worksheet", "tags": ["sea"],
        "props": {"type": "worksheet", "about": "mine", "custom": {}}})
    parent = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Folder", "links": [
        {"type": "contains", "key": "doc:000010", "to": note["id"]}]})
    file = api.ok("POST", "/v1/nodes", body={"kind": "file", "title": "Hidden sheet", "tags": ["own"], "props": {
        "filename": "a.pdf"}, "links": [{"type": "attached", "to": note["id"]}]})
    tell(api, token="laptop", id=note["id"], project=name)
    node = api.ok("GET", f"/v1/nodes/{note['id']}")
    assert node["props"]["type"] == "worksheet" and node["props"]["about"] == "mine" and node["props"]["custom"] == {}
    assert linked["id"] in json.dumps(node["links"])
    # It stays an item with its parts, and a part of one.
    assert [p["id"] for p in api.ok("GET", f"/v1/items/{note['id']}")["parts"]] == [file["id"]]
    assert [p["id"] for p in api.ok("GET", f"/v1/items/{parent['id']}")["parts"]] == [note["id"]]


def test_notes_that_replace_each_other(api):
    one, two = (api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": PAGE, "title": t}) for t in "12")
    for src, dst in ((one, two), (two, one)):
        api.ok("POST", "/v1/edges", token="agents", body={"src": src["id"], "type": "supersedes", "dst": dst["id"]})
    tell(api, id=one["id"])
    assert "cannot replace" in refused(api, 409, id=two["id"])
    assert api.ok("GET", f"/v1/nodes/{two['id']}")["kind"] == "note"


# --- the state ------------------------------------------------------------------

def test_waiting_and_answered(api):
    made = tell(api, url=address(), title="Colours", state="waits", question="Which blue?")
    assert (made["state"], made["question"]) == ("waits", "Which blue?")
    assert listing(api)["results"][0]["state"] == "waits"
    cursor = listing(api)["cursor"]
    tell(api, url=made["open"]["url"], state="waits", question="Which green?")
    assert answer(api, made, cursor=cursor).status == 409  # not the question the owner was shown
    assert answer(api, made, answer="maybe").status == 400
    done = answer(api, made, token="acknowledge")
    assert done.status == 200 and done.json().keys() == {"id", "at"}
    entry = of(api, made)
    assert (entry["state"], entry["question"], entry["why"]) == ("current", None, "answered: Which green?")
    assert entry["state_by"] == {"actor": "Yanni", "owner": True} and entry["news"] is None
    assert answer(api, made).status == 404
    # The next one asks again; what is told as current ends it too.
    tell(api, id=made["id"], state="waits", question="And now?")
    assert answer(api, made, answer="not needed").status == 200
    assert of(api, made)["why"] == "not needed: And now?"
    asked = [r["props"]["artifact"]["judged"].get("question") for r in
             api.ok("GET", f"/v1/nodes/{made['id']}/history")["revisions"]]
    assert "Which blue?" in asked and "Which green?" in asked


def test_an_answer_when_it_does_not_wait_or_is_stale(api):
    name, task = project(api)
    made = tell(api, url=address(), title="Asks", project=name, version="1", state="waits", question="Left?")
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"state": "hold"}})
    assert answer(api, made).status == 404  # the list says parked
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"state": "next"}})
    assert of(api, made)["question"] == "Left?"
    tell(api, id=made["id"], moved={"version": "2"})
    assert answer(api, made).status == 200
    entry = of(api, made)
    assert entry["state"] == "outdated" and entry["remark"] == "answered: Left?"


def test_out_of_date_by_its_source(api):
    source = {"host": "ex44", "paths": ["/srv/tides/page"], "commit": "a" * 40}
    made = tell(api, url=address(), title="Board of tides", source=source)
    caught_up(api)
    stale = tell(api, id=made["id"], moved={"commit": "b" * 40, "at": "2026-12-24", "since": "a" * 40})
    assert (stale["state"], stale["why"]) == ("outdated", "commits to page since 2026-12-24")
    assert stale["state_at"] == "2026-12-24" and stale["state_by"] is None and stale["news"] == "changed"
    # Found again, it is no news again.
    caught_up(api)
    again = tell(api, id=made["id"], moved={"commit": "b" * 40, "at": "2026-12-24", "since": "a" * 40})
    assert again["told"] == "unchanged" and again["news"] is None
    # While it waits, the fact stands beside.
    asks = tell(api, id=made["id"], state="waits", question="Keep it?")
    assert asks["state"] == "waits" and asks["remark"] == "commits to page since 2026-12-24"
    # Made anew from what there is now.
    fresh = tell(api, id=made["id"], source={**source, "commit": "b" * 40}, state="current")
    assert (fresh["state"], fresh["why"], fresh["remark"]) == ("current", None, None)
    # The fact taken back, after a revert.
    tell(api, id=made["id"], moved={"commit": "c" * 40, "at": "2026-12-25", "since": "b" * 40})
    # What was found of the commit before says nothing of this one.
    for late in ({"commit": "b" * 40, "at": "2026-12-24"}, {"commit": None}):
        assert "made anew" in refused(api, 409, id=made["id"], moved={**late, "since": "a" * 40})
    assert tell(api, id=made["id"], moved={"commit": None, "since": "b" * 40})["state"] == "current"


def test_a_whole_repository_only_gives_a_remark(api):
    made = tell(api, url=address(), title="From all", source={"host": "ex44", "paths": ["/srv/tides"], "commit": "a" * 40,
                                                              "whole": True})
    found = tell(api, id=made["id"], moved={"commit": "b" * 40, "at": "2026-12-24", "since": "a" * 40})
    assert (found["state"], found["remark"]) == ("current", "its source has changed since 2026-12-24")


def test_out_of_date_by_its_version_or_by_word(api):
    made = tell(api, url=address(), title="Versions", version="v1")
    assert tell(api, id=made["id"], moved={"version": "v1"})["told"] == "unchanged"
    stale = tell(api, id=made["id"], moved={"version": "v2"})
    assert stale["state"] == "outdated" and "v2" in stale["why"] and "v1" in stale["why"]
    assert tell(api, id=made["id"], version="v2")["state"] == "current"
    said = tell(api, id=made["id"], state="outdated", why="the numbers are old")
    assert (said["state"], said["why"]) == ("outdated", "the numbers are old")
    assert said["state_by"]["actor"] == "agents@test"
    assert tell(api, id=made["id"], about="still old")["state"] == "outdated"
    assert tell(api, id=made["id"], version="v3")["state"] == "current"
    # What was found at one address says nothing of another.
    tell(api, id=made["id"], moved={"version": "v4"})
    assert tell(api, id=made["id"], url=address())["state"] == "current"


def test_replaced(api):
    one, two = (tell(api, url=address(), title=f"Old {n}", tags=["sounds"]) for n in (1, 2))
    # One thing takes the place of two older ones.
    new = tell(api, url=address(), title="New sounds", replaces=[one["id"], two["id"]])
    assert new["inherited_tags"] == ["sounds"] and new["tags"] == ["sounds"]
    assert {r["title"] for r in new["replaces"]} == {"Old 1", "Old 2"}
    for old in (one, two):
        entry = of(api, old)
        assert (entry["state"], entry["why"]) == ("replaced", "replaced by New sounds")
        assert entry["replaced_by"] == {"id": new["id"], "title": "New sounds"}
        assert entry["state_by"]["actor"] == "agents@test" and entry["state_at"]
        assert entry["news"] is None  # its successor has the line
    # What is said of it does not bring it back.
    assert tell(api, id=one["id"], state="waits", question="Still?")["state"] == "replaced"
    newest = tell(api, url=address(), title="Newest sounds", replaces=[new["id"]])
    assert of(api, one)["replaced_by"]["title"] == "Newest sounds"
    assert "cannot replace" in refused(api, 409, id=one["id"], replaces=[newest["id"]])
    assert "cannot replace" in refused(api, 409, id=one["id"], replaces=[one["id"]])
    assert api("POST", "/v1/edges", body={"src": one["id"], "type": "supersedes", "dst": newest["id"]}).status == 409
    # A deleted one replaces nothing itself, but what replaced it does.
    api.ok("PATCH", f"/v1/nodes/{new['id']}", body={"deleted": True})
    assert of(api, one)["replaced_by"]["title"] == "Newest sounds"
    api.ok("PATCH", f"/v1/nodes/{newest['id']}", body={"deleted": True})
    assert of(api, one)["state"] == "waits" and of(api, two)["state"] == "current"
    # Through a deleted one to what replaced it, before an older replacement.
    a, b, c, d = (tell(api, url=address(), title=title)["id"] for title in ("A", "B", "C", "D"))
    for new, old in ((b, a), (c, a), (d, c)):
        tell(api, id=new, replaces=[old])
    api.ok("PATCH", f"/v1/nodes/{c}", body={"deleted": True})
    assert of(api, {"id": a})["replaced_by"]["title"] == "D"
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Plain"})
    assert "replaces artifacts" in refused(api, 400, id=one["id"], replaces=[note["id"]])


def test_parked_with_its_project(api):
    name, task = project(api)
    made = tell(api, url=address(), title="Of a project", project=name, state="waits", question="Go on?")
    alone = tell(api, url=address(), title="Of none", project=word())  # no such task: as its maker said
    for state, why in (("hold", "its project is on hold"), ("cancelled", "its project was cancelled")):
        api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"state": state}})
        entry = of(api, made)
        assert (entry["state"], entry["why"], entry["state_by"], entry["question"]) == ("parked", why, None, None)
    for state in ("done", "waiting", "next"):
        api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"state": state}})
        assert of(api, made)["state"] == "waits"
    assert of(api, alone)["state"] == "current"
    put = tell(api, id=made["id"], state="parked", why="no replacement yet")
    assert (put["state"], put["why"]) == ("parked", "no replacement yet")
    assert tell(api, id=made["id"], state=None)["state"] == "unjudged"
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"deleted": True})
    assert of(api, made)["state"] == "unjudged"


def test_the_order_and_the_counts(api):
    name = word()
    tell(api, url=address(), title="d", project=name, state="parked")
    old = tell(api, url=address(), title="c", project=name)
    tell(api, url=address(), title="b", project=name, replaces=[old["id"]], changed_at="2026-11-01T10:00:00+00:00")
    tell(api, url=address(), title="a", project=name, state="outdated", why="old", changed_at="2026-11-02T10:00:00+00:00")
    tell(api, url=address(), title="q", project=name, state="waits", question="?", changed_at="2026-10-02T10:00:00+00:00")
    out = listing(api, project=name)
    assert [e["title"] for e in out["results"]] == ["q", "a", "b", "c", "d"]
    assert out["counts"] == {"waits": 1, "current": 1, "outdated": 1, "unjudged": 0, "replaced": 1, "parked": 1}
    assert [e["title"] for e in listing(api, project=name, state="parked,waits")["results"]] == ["q", "d"]
    assert api("GET", "/v1/artifacts?state=stale").status == 400
    page = api.ok("GET", f"/v1/artifacts?project={name}&limit=2")
    assert len(page["results"]) == 2 and page["more"]


# --- the news -------------------------------------------------------------------

def news(api, token="owner", **query):
    query = "&".join(f"{k}={v}" for k, v in {"new": 1, "limit": 200, **query}.items())
    return api.ok("GET", f"/v1/catchup?{query}", token=token)


def test_news_and_what_the_owner_has_seen(api):
    made, other = (tell(api, url=address(), title=title) for title in ("Seen alone", "Not seen"))
    tell(api, id=made["id"], version="v2")
    entries = [e for e in news(api)["artifacts"] if e["id"] == made["id"]]
    assert [(e["news"], e["version"]) for e in entries] == [("new", "v2")]  # one line for both writes
    cursor = listing(api)["cursor"]
    done = seen(api, made, token="acknowledge")
    assert done.status == 200 and done.json().keys() == {"id", "at"}
    assert of(api, made)["news"] is None and of(api, other)["news"] == "new"
    assert not [c for c in news(api)["changes"] if c["node"]["id"] == made["id"]]
    tell(api, id=made["id"], version="v3")
    assert of(api, made)["news"] == "changed"
    assert seen(api, made, cursor=cursor).status == 409
    caught_up(api)
    assert of(api, made)["news"] is None and of(api, other)["news"] is None
    asks = tell(api, url=address(), title="Asks", state="waits", question="Yes?")
    caught_up(api)
    # What waits stays on the list though it is no news.
    entry = next(e for e in news(api)["artifacts"] if e["id"] == asks["id"])
    assert entry["news"] is None and entry["state"] == "waits"
    assert not [e for e in listing(api, news=1)["results"] if e["id"] == other["id"]]


def test_the_group_goes_with_the_first_page_of_what_is_new(api):
    tell(api, url=address(), title="Tagged", tags=["harbour"])
    assert [e["title"] for e in news(api, tag="harbour")["artifacts"]] == ["Tagged"]
    assert "artifacts" in news(api, kind="artifact") and "artifacts" not in news(api, kind="note")
    assert "artifacts" not in api.ok("GET", "/v1/catchup")
    assert "artifacts" not in news(api, before=listing(api)["cursor"])
    # Tags that are too many to show still count.
    many = tell(api, url=address(), title="Many tags", tags=["pier", *(f"t{n}" for n in range(130))])
    assert [e["id"] for e in news(api, tag="PIER")["artifacts"]] == [many["id"]]
    assert [e["id"] for e in listing(api, tag="pier")["results"]] == [many["id"]]


# --- who sees what --------------------------------------------------------------

def nowhere(api, *words, token="chatbots"):
    for path in ("/v1/artifacts?limit=200", "/v1/artifacts?news=1", "/v1/catchup?new=1", "/v1/catchup", "/v1/changes",
                 "/v1/recent?limit=100"):
        text = api("GET", path, token=token).body.decode()
        assert not [w for w in words if w in text], path
    for name in ("brain_artifacts", "brain_changes"):
        text = json.dumps(tool(api, name, token))
        assert not [w for w in words if w in text], name


def test_a_hidden_artifact_is_nowhere(api):
    secret, url = word(), address()
    before = listing(api, "chatbots")["counts"]
    made = tell(api, url=url, title=f"Hidden {secret}", state="waits", question=f"Q{secret}", tags=["prv"])
    nowhere(api, secret, url, made["id"])
    assert listing(api, "chatbots")["counts"] == before
    assert of(api, made, token="agents")["state"] == "waits"
    for token, status in (("chatbots", 404), ("acknowledge", 200)):
        if token == "chatbots":
            assert refused(api, 404, token, id=made["id"], about="x")
            assert answer(api, made, token="laptop").status == 404
        else:
            assert answer(api, made, token=token).status == status
    # Hidden from the button's token: the answer is that of a record that is not there.
    own = tell(api, token="owner", url=address(), title="Own", state="waits", question="?", tags=["own"])
    missing = {"id": str(uuid.uuid4())}
    for act in (answer, seen):
        there, not_there = act(api, own, token="acknowledge"), act(api, missing, token="acknowledge")
        assert there.status == not_there.status == 404
        assert there.body.replace(own["id"].encode(), b"") == not_there.body.replace(missing["id"].encode(), b"")


def test_a_hidden_successor_or_project_does_not_show(api):
    secret = word()
    old = tell(api, url=address(), title="Open one", tags=[])
    new = tell(api, url=address(), title=f"Closed {secret}", tags=["prv"], replaces=[old["id"]])
    assert of(api, old)["state"] == "replaced"
    entry = of(api, old, token="chatbots")
    assert (entry["state"], entry["replaced_by"], entry["why"]) == ("current", None, None)
    nowhere(api, secret, new["id"])
    # The other way round: what it replaces is not named to whom it is hidden from.
    hidden = tell(api, url=address(), title=f"Was {secret}", tags=["prv"])
    opened = tell(api, url=address(), title="Opened", tags=[], replaces=[hidden["id"]])
    assert of(api, opened, token="chatbots")["replaces"] == []
    nowhere(api, secret, hidden["id"])
    # Without tags of its own it takes those of what it replaces, so it is not opened by forgetting them.
    assert tell(api, url=address(), title="Next", replaces=[hidden["id"]])["tags"] == ["prv"]
    name, _ = project(api, "hold", tags=["prv"])
    made = tell(api, url=address(), title="Project's", project=name)
    assert of(api, made)["state"] == "parked" and of(api, made, token="chatbots")["state"] == "current"


def test_a_private_page_does_not_land_on_an_open_record(api):
    url, secret = address(), word()
    made = tell(api, url=url, title="Open record")
    page = {"kind": "note", "html": PAGE.replace("noon", secret), "source": {"url": url}}
    no = api("POST", "/v1/nodes", token="agents", body={**page, "tags": ["prv"]})
    assert no.status == 409 and "prv" in no.json()["error"]
    nowhere(api, secret)
    api.ok("PATCH", f"/v1/nodes/{made['id']}", body={"add_tags": ["prv"]})
    api.ok("POST", "/v1/nodes", token="agents", body={**page, "tags": ["prv"]})
    assert of(api, made)["open"]["held"]
    nowhere(api, secret, made["id"])


def test_a_link_made_while_hidden_names_nobody(api):
    old = tell(api, url=address(), title="Was open")
    new = tell(api, url=address(), title="Was hidden", tags=["prv"], replaces=[old["id"]])
    api.ok("PATCH", f"/v1/nodes/{new['id']}", body={"remove_tags": ["prv"]})
    entry = of(api, old, token="chatbots")
    assert entry["state"] == "replaced" and entry["state_by"] is None and entry["state_at"] is None
    assert of(api, old)["state_by"]["actor"] == "agents@test"


def test_what_was_hidden_is_no_news_to_others(api):
    secret = word()
    made = tell(api, url=address(), title=f"First {secret}", tags=["prv"], state="waits", question="?")
    api.ok("PATCH", f"/v1/nodes/{made['id']}", body={"title": "Now open", "remove_tags": ["prv"]})
    entry = of(api, made, token="chatbots")
    assert entry["title"] == "Now open" and entry["state_by"] is None and entry["state_at"] is None
    nowhere(api, secret)


def test_tokens_that_may_not(api):
    made = tell(api, url=address(), title="Tokens", state="waits", question="?")
    for token in ("reader", "tasks", "notes", "reviews", "acknowledge"):
        assert api("POST", "/v1/artifacts", token=token, body={"id": made["id"], "about": "x"}).status == 403, token
    for token in ("reader", "tasks", "notes", "reviews", "agents", "chatbots"):
        assert answer(api, made, token=token).status == 403, token
    for token in ("tasks", "notes", "reviews", "acknowledge"):
        assert api("GET", "/v1/artifacts", token=token).status == 403, token
    assert api("GET", "/v1/artifacts", token="reader").status == 200
    assert seen(api, made, token="agents").status == 403


# --- MCP and the command line -----------------------------------------------------

def test_the_tools(api):
    url = address()
    made = tool(api, "brain_artifact", url=url, title="By tool", project="tides", state="waits", question="Good?")
    assert made["told"] == "new" and made["state"] == "waits"
    listed = tool(api, "brain_artifacts", state="waits")
    assert made["id"] in [e["id"] for e in listed["results"]]
    assert "waits needs question" in tool(api, "brain_artifact", url=url, state="waits")
    assert tool(api, "brain_artifact", url=url, state="current")["told"] == "updated"
    assert "artifacts" in tool(api, "brain_changes", new=True)


def cli(api, tmp_path, *args, token="agents", fails=False, **env):
    env = {**os.environ, "BRAIN_URL": api.url, "BRAIN_AGENT": "1", "XDG_STATE_HOME": str(tmp_path / "state"),
           "BRAIN_TOKEN_FILE": api.config["tokens"][token]["file"], "BRAIN_TASK": "", **env}
    done = subprocess.run([sys.executable, "-c", CLI, *args], capture_output=True, text=True, env=env, timeout=60)
    assert (done.returncode != 0) == fails, done.stderr
    return done.stderr if fails else done.stdout


def commit(repo, name, text):
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text(text)
    who = ["-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(["git", "-C", repo, *who, "commit", "-qm", name], check=True)


def test_the_commands(api, tmp_path):
    name, url = word(), address()
    out = cli(api, tmp_path, "artifact", url, "Harbour film", "--about", "A minute", BRAIN_TASK=f"project:{name}")
    assert out.startswith("new\n") and "Harbour film" in out and url in out and f"({name})" in out
    ref = json.loads(cli(api, tmp_path, "--json", "artifact", url))["id"]
    assert "needs a title" in cli(api, tmp_path, "artifact", address(), fails=True)
    out = cli(api, tmp_path, "artifact", ref[-8:], "--waits", "Louder?")
    assert "waits for the owner: Louder?" in out
    assert "listed" in cli(api, tmp_path, "artifacts", "--answered", ref[-8:], token="owner", fails=True)
    assert "Louder?" in cli(api, tmp_path, "artifacts", token="owner")
    assert "no longer waits" in cli(api, tmp_path, "artifacts", "--not-needed", ref[-8:], token="owner")
    assert "not needed: Louder?" in cli(api, tmp_path, "artifacts", "--project", name)
    new = cli(api, tmp_path, "artifact", address(), "Harbour film 2", "--project", name, "--replaces", ref[-8:])
    assert "Harbour film 2" in new
    old, newer = address(), address()
    assert "not judged" in cli(api, tmp_path, "artifact", old, "Old pier", "--unjudged")
    cli(api, tmp_path, "artifact", newer, "New pier", "--replaces", old)
    assert of(api, {"id": json.loads(cli(api, tmp_path, "--json", "artifact", old))["id"]})["state"] == "replaced"
    listed = cli(api, tmp_path, "artifacts", "--project", name)
    assert "1 replaced: brain artifacts --all" in listed and url not in listed
    assert "replaced by Harbour film 2" in cli(api, tmp_path, "artifacts", "--project", name, "--all")
    group = cli(api, tmp_path, "catchup", token="owner")
    assert group.index("pages and builds") < group.index("Harbour film 2")
    assert group.count("Harbour film 2") == 1  # not in its day as well
    api.ok("PATCH", f"/v1/nodes/{ref}", body={"deleted": True})
    assert "deleted" in next(row for row in cli(api, tmp_path, "catchup", token="owner").splitlines() if ref[-8:] in row)
    assert json.loads(cli(api, tmp_path, "--json", "artifact", f"url:{newer}"))["title"] == "New pier"


def test_a_source_that_moves_on(api, tmp_path):
    repo, name = tmp_path / "repo", word()
    repo.mkdir()
    subprocess.run(["git", "init", "-q", repo], check=True)
    commit(repo, "page/index.html", "one")
    tell_it = lambda url, *words: json.loads(cli(api, tmp_path, "--json", "artifact", url, "Made", "--project", name, *words))
    page, whole = address(), address()
    made = tell_it(page, "--from", str(repo / "page"))
    assert made["source"]["paths"] == [str((repo / "page").resolve())] and not made["source"]["whole"]
    assert tell_it(whole, "--from", str(repo))["source"]["whole"]
    check = lambda: cli(api, tmp_path, "artifacts", "--check", "--project", name)
    assert "2 checked, 0 changed" in check()
    # Notes and tests beside the page are not the page.
    commit(repo, "notes.md", "a note")
    assert "2 checked, 1 changed" in check()
    states = {e["open"]["url"]: e for e in listing(api, project=name)["results"]}
    assert states[page]["state"] == "current" and states[page]["remark"] is None
    assert states[whole]["state"] == "current" and states[whole]["remark"]
    commit(repo, "page/index.html", "two")
    assert "out of date: commits to page since" in check()
    assert "2 checked, 0 changed" in check()
    # As it was again: nothing of the page differs from what it was made of.
    commit(repo, "page/index.html", "one")
    check()
    assert {e["open"]["url"]: e for e in listing(api, project=name)["results"]}[page]["state"] == "current"
    # A checkout from before the noted commit says nothing of it, and takes back nothing.
    commit(repo, "page/index.html", "three")
    late = address()
    tell_it(late, "--from", str(repo / "page"))
    commit(repo, "page/index.html", "four")
    check()
    subprocess.run(["git", "-C", repo, "checkout", "-q", "HEAD~2"], check=True)
    check()
    assert {e["open"]["url"]: e for e in listing(api, project=name)["results"]}[late]["state"] == "outdated"


def test_the_place_that_stands_for_a_circle():
    """Edges made before the check, or hidden and shown again, can close a circle: no state may hang on it."""
    edge = lambda src: {"id": src, "src": src}
    out = brain_artifacts.successors({"a": [edge("b")], "b": [edge("a")], "c": [edge("a")]}, {"a", "b", "c"})
    assert out["a"][0] == "b" and out["b"][0] == "a" and out["c"][0] == "b"
