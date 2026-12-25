"""What agents made for the owner (025-artifacts.sql, docs/API.md §15): one
record for one address, the state that follows from it, its news, and what a
client that may not see a record learns of it. On a database of the module's own:
the lists are of everything there is."""

import json
import os
import subprocess
import sys
import uuid
from urllib.parse import quote

import brain_artifacts
import brain_server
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


def test_one_spelling_of_an_address(api):
    name = word()
    made = tell(api, url=f"HTTPS://Pages.Example.ORG:443/{name}?Q=A", title="Spelled")
    plain = f"https://pages.example.org/{name}?Q=A"
    assert made["open"]["url"] == plain
    for other in (plain, f"https://PAGES.example.org/{name}?Q=A", f"https://pages.example.org:443/{name}?Q=A"):
        assert tell(api, url=other, about="x")["id"] == made["id"]
        assert api.ok("GET", f"/v1/resolve?scheme=url&value={other.replace('?', '%3F')}")["id"] == made["id"]
    # No path is the path /.
    bare = f"https://{name}.example.org"
    root = tell(api, url=f"{bare}?a", title="Root")
    assert root["open"]["url"] == f"{bare}/?a" and tell(api, url=f"{bare}/?a", about="x")["id"] == root["id"]
    assert tell(api, url=bare, title="No path")["id"] == tell(api, url=f"{bare}:443/", about="x")["id"]
    # The rest of an address counts as it is written, and so does another port.
    for other in (f"https://pages.example.org/{name.upper()}?Q=A", f"https://pages.example.org:80/{name}?Q=A",
                  f"http://pages.example.org/{name}?Q=A"):
        assert tell(api, url=other, title="Another")["id"] != made["id"]
    # The same for a page brought in, a name given by hand and a link in a text.
    page = {"kind": "note", "html": PAGE, "source": {"url": plain.replace("pages", "Pages")}}
    assert api.ok("POST", "/v1/nodes", token="agents", body=page)["id"] == made["id"]
    assert api("POST", "/v1/nodes", body={"kind": "note", "title": "By hand", "identifiers": [
        {"scheme": "url", "value": f"https://Pages.example.org/{name}?Q=A"}]}).status == 409
    linking = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Links",
                                               "body": f"[it](url:https://Pages.example.org/{name}?Q=A)"})
    assert made["id"] in json.dumps(linking["links"])
    # A new page that gives its address as a name too, in another spelling.
    fresh = address()
    api.ok("POST", "/v1/nodes", body={"kind": "note", "html": PAGE, "source": {"url": fresh},
                                      "identifiers": [{"scheme": "url", "value": fresh.replace("pages", "PAGES")}]})


def test_an_address_it_had_before(api):
    old, new = address(), address()
    made = tell(api, url=old, title="Moves", version="1")
    tell(api, id=made["id"], url=new, version="2")
    page = {"kind": "note", "html": PAGE, "source": {"url": old, "version": "1"}}
    no = api("POST", "/v1/nodes", token="agents", body={**page, "force": True})
    assert no.status == 409 and new in no.json()["error"]
    assert new in refused(api, 409, url=old, version="1")
    api.ok("POST", "/v1/nodes", token="agents", body={**page, "source": {"url": new, "version": "2"}})
    # The very same page, from the old address again; and by its id.
    assert api("POST", "/v1/nodes", token="agents", body=page).status == 409
    assert api("PATCH", f"/v1/nodes/{made['id']}", body={"html": PAGE, "source": page["source"]}).status == 409
    entry = of(api, made)
    assert (entry["version"], entry["open"]) == ("2", {"url": new, "held": True})
    # Moved back by its id, it is there again.
    tell(api, id=made["id"], url=old, version="3")
    api.ok("POST", "/v1/nodes", token="agents", body={**page, "force": True, "source": {"url": old, "version": "4"}})
    assert of(api, made)["version"] == "4"


def test_an_address_it_had_before_given_as_its_id(api):
    old, new = address(), address()
    made = tell(api, url=old, title="Moves", version="1")
    tell(api, id=made["id"], url=new, version="2")
    api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": PAGE, "source": {"url": new, "version": "2"}})
    name = f"url:{old}".replace("pages", "PAGES")
    for more in ({"version": "1"}, {"provider": "elsewhere"}):
        assert new in refused(api, 409, id=name, **more)
    by_name = f"/v1/nodes/{quote(name, safe='')}"
    for more in ({}, {"source": None}):
        no = api("PATCH", by_name, body={"html": PAGE.replace("noon", "dusk"), **more})
        assert no.status == 409 and new in no.json()["error"]
    entry = of(api, made)
    assert (entry["version"], entry["open"]) == ("2", {"url": new, "held": True})
    assert "dusk" not in api("GET", f"/v1/nodes/{made['id']}/html").body.decode()
    # What does not come from there is told by any of its names, and so is all by the present one.
    assert tell(api, id=name, about="A pier")["id"] == made["id"]
    assert tell(api, id=f"url:{new}", version="3")["version"] == "3"
    api.ok("PATCH", f"/v1/nodes/{quote(f'url:{new}', safe='')}", body={"html": PAGE.replace("noon", "dusk")})
    # The same request may say that it is somewhere else now.
    third = address()
    assert tell(api, id=name, url=third, version="4")["open"]["url"] == third
    # A file that moved to another folder.
    path = f"/srv/{word()}"
    film = tell(api, host="ex44", path=path, title="Film", version="1")
    tell(api, id=film["id"], host="ex44", path=path + "-b", version="2")
    assert "-b" in refused(api, 409, id=f"path:ex44:{path}", version="1")
    assert tell(api, id=f"path:ex44:{path}-b", version="3")["version"] == "3"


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
    assert "no HTML page" in refused(api, 409, id=note["id"])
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


TEXT = "Samples of the look and\nthe sound.\n\nAddress: elsewhere\nSource: `/srv/samples`"


def pointer(api, token="agents", **fields):
    """A plain note about a thing that is kept elsewhere, named by its address."""
    url = address()
    return url, api.ok("POST", "/v1/nodes", token=token, body={
        "kind": "note", "title": "Samples: to judge", "body": TEXT, "identifiers": [{"scheme": "url", "value": url}], **fields})


def test_a_plain_note_with_the_address_becomes_the_artifact(api):
    url, note = pointer(api, tags=["games"], props={"colour": "red"})
    over = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Overview", "body": f"[it](url:{url})"})
    made = tell(api, url=url.replace("pages", "PAGES"), title="Samples", about="What the tools make", state=None)
    assert (made["id"], made["told"], made["state"], made["open"]) == (note["id"], "updated", "unjudged", {"url": url})
    assert (made["title"], made["about"], made["tags"]) == ("Samples", "What the tools make", ["games"])
    node = api.ok("GET", f"/v1/nodes/{note['id']}")
    assert (node["kind"], node["body"], node["props"]["colour"]) == ("artifact", TEXT, "red")
    assert [i["value"] for i in node["identifiers"]] == [url] and over["id"] in [link["id"] for link in node["links"]]
    before = api.ok("GET", f"/v1/nodes/{note['id']}/history")
    assert "Samples: to judge" in json.dumps(before)
    # The line on what it is and the text are two things from now on.
    for about, shown in (("Another line", "Another line"), (None, "Samples of the look and the sound."), ("Back", "Back")):
        assert tell(api, url=url, about=about)["about"] == shown
        assert tell(api, url=url, about=about)["told"] == "unchanged"
        assert api.ok("GET", f"/v1/nodes/{note['id']}")["body"] == TEXT
    api.ok("PATCH", f"/v1/nodes/{note['id']}", token="agents", body={"body": "New text"})
    assert of(api, made)["about"] == "Back"
    # It can take the place of another, and a page can be brought in for it.
    old = tell(api, url=address(), title="Before")
    tell(api, url=url, replaces=[old["id"]])
    assert of(api, old)["state"] == "replaced"
    page = {"kind": "note", "html": PAGE, "source": {"url": url}}
    no = api("POST", "/v1/nodes", token="agents", body=page)
    assert no.status == 409 and "force" in no.json()["error"]
    api.ok("POST", "/v1/nodes", token="agents", body={**page, "force": True})
    entry = of(api, made)
    assert entry["about"] == "Back" and entry["open"] == {"url": url, "held": True}


def test_what_a_plain_note_says_when_nothing_else_is_told(api):
    url, note = pointer(api)
    made = tool(api, "brain_artifact", url=url, title="Samples")
    assert (made["id"], made["about"], made["state"]) == (note["id"], "Samples of the look and the sound.", "current")
    # One without a text yet: what is written there later stays too.
    url, note = pointer(api, body=None)
    assert tell(api, url=url, title="Empty", about="A line")["id"] == note["id"]
    api.ok("PATCH", f"/v1/nodes/{note['id']}", token="agents", body={"body": TEXT})
    assert tell(api, url=url, about="Another")["about"] == "Another"
    assert api.ok("GET", f"/v1/nodes/{note['id']}")["body"] == TEXT
    api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": PAGE, "source": {"url": url}, "force": True})
    assert of(api, note)["about"] == "Another"
    url, _ = pointer(api, body="One\r\n \r\nTwo")
    assert tell(api, url=url, title="By its first paragraph")["about"] == "One"


def test_nothing_of_a_text_is_kept_when_it_is_replaced(api):
    secret = word()
    url, note = pointer(api, tags=["prv"], body=f"{secret}\n\nmore")
    tell(api, url=url, title="Launch")
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "Open to all", "remove_tags": ["prv"]})
    assert of(api, note, token="chatbots")["about"] == "Open to all"
    nowhere(api, secret)


def test_the_links_in_the_text_of_a_note_that_became_one(api):
    one, two = (api.ok("POST", "/v1/nodes", body={"kind": "note", "title": title}) for title in ("One", "Two"))
    url, note = pointer(api, body=f"[One](brain:{one['id']})")
    tell(api, url=url, title="Linking")
    changed = api.ok("PATCH", f"/v1/nodes/{note['id']}", token="agents",
                     body={"body": f"[One](brain:{one['id']}) [Two](brain:{two['id']})"})
    assert {link["id"] for link in changed["links"]} == {one["id"], two["id"]}


def test_a_page_told_again_without_a_line_is_unchanged(api):
    url = address()
    api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": PAGE, "source": {"url": url}})
    tell(api, url=url)
    assert tell(api, url=url, about=None)["told"] == "unchanged"
    # The first page of an artifact leaves all that was said of it.
    made = tell(api, url=address(), title="Later held")
    api.ok("PATCH", f"/v1/nodes/{made['id']}", token="agents", body={"body": "Overview.\n\nOn ARM only."})
    api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": PAGE, "source": {"url": made["open"]["url"]}})
    assert of(api, made)["about"] == "Overview. On ARM only."


def test_a_plain_note_that_stays_one(api):
    url, note = pointer(api)
    assert "a title" in refused(api, 409, url=url, about="Untitled")
    for ref in (note["id"], f"url:{url}"):
        assert "address" in refused(api, 409, id=ref, title="By its id")
    assert "address" in refused(api, 409, id=note["id"], url=address(), title="Not its address")
    assert api.ok("GET", f"/v1/nodes/{note['id']}")["revision"] == note["revision"]
    url, _ = pointer(api, token="agents", tags=["closing-record"])
    assert "stays a note" in refused(api, 409, url=url, title="Closing")
    url, _ = pointer(api, props={"journal": {"date": "2026-12-01", "tz": "UTC"}}, occurred_at="2026-12-01T10:00:00Z")
    assert "stays a note" in refused(api, 409, url=url, title="Journal")
    url, _ = pointer(api, kind="memory", title="A fact", body=None)
    assert "no note" in refused(api, 409, url=url, title="Memory")
    url, note = pointer(api, token="owner")
    refused(api, 403, url=url, title="The owner's")
    assert api.ok("GET", f"/v1/nodes/{note['id']}")["kind"] == "note"
    made = tell(api, token="owner", url=url, title="The owner's")
    assert made["id"] == note["id"] and api.ok("GET", f"/v1/nodes/{note['id']}")["body"] == TEXT


def test_a_hidden_plain_note_is_not_shown_by_its_address(api):
    secret = word()
    url, note = pointer(api, tags=["prv"], body=f"{secret} first\n\nmore")
    no = refused(api, 409, token="chatbots", url=url, title="Mine")
    assert secret not in no and note["id"] not in no
    made = tell(api, url=url, title=f"Now {secret}")
    assert made["tags"] == ["prv"] and of(api, made, token="chatbots") is None
    nowhere(api, secret, made["id"])


def test_what_nobody_has_judged_is_no_news(api):
    made = [tell(api, url=address(), title=f"Old {n}", state=None, changed_at="2026-10-01T12:00:00Z") for n in range(3)]
    assert not {entry["id"] for entry in news(api)["artifacts"]} & {entry["id"] for entry in made}
    # That it took the place of another is, also where the two were linked while it was a note.
    old = tell(api, url=address(), title="Older still")
    url, note = pointer(api)
    api.ok("POST", "/v1/edges", token="agents", body={"src": note["id"], "dst": old["id"], "type": "supersedes"})
    caught_up(api)
    tell(api, url=url, title="Newer", state=None, replaces=[old["id"]])
    assert {note["id"]: "changed"} == {entry["id"]: entry["news"] for entry in news(api)["artifacts"]
                                       if entry["id"] in (note["id"], old["id"])}
    assert listing(api)["counts"]["unjudged"] >= 3
    tell(api, id=made[1]["id"], state="current")
    assert made[1]["id"] in {entry["id"] for entry in news(api)["artifacts"]}


def test_a_note_that_cannot_become_one_yet(api):
    body = {"kind": "note", "html": PAGE, "title": "Legacy"}
    own = api.ok("POST", "/v1/nodes", token="agents", body={**body, "props": {"artifact": "from the dig"}})
    for more in ({}, {"changed_at": "2026-12-01T10:00:00Z"}):
        assert "another name" in refused(api, 409, id=own["id"], **more)
    node = api.ok("GET", f"/v1/nodes/{own['id']}")
    assert node["kind"] == "note" and node["props"]["artifact"] == "from the dig"
    bare = api.ok("POST", "/v1/nodes", token="agents", body=body)
    api.ok("PATCH", f"/v1/nodes/{bare['id']}", token="agents", body={"title": None})
    assert "no title" in refused(api, 400, id=bare["id"])
    assert tell(api, id=bare["id"], title="Named")["title"] == "Named"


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


def test_an_agent_withdraws_or_rewords_a_question(api):
    made = tell(api, token="owner", url=address(), title="Asked", state="waits", question="Which red?")
    # It is not answered, and the news says who did it.
    assert answer(api, made, token="agents").status == 403
    entry = tell(api, id=made["id"], state="waits", question="Which dark red?")
    assert entry["question"] == "Which dark red?"
    assert entry["remark"] == "question reworded by agents@test, not answered: Which red?"
    for state, now in ({"state": "current"}, "current"), ({"state": None}, "unjudged"), ({"state": "parked"}, "parked"):
        entry = tell(api, id=made["id"], **state)
        assert (entry["state"], entry["question"], entry["news"]) == (now, None, "new")
        assert entry["remark"] == "question withdrawn by agents@test, not answered: Which dark red?"
        assert "answered" not in (entry["why"] or "")
        assert tell(api, id=made["id"], **state)["told"] == "unchanged"
        tell(api, id=made["id"], state="waits", question="Which dark red?")
    tell(api, id=made["id"], state="current")
    assert "withdrawn by agents@test" in next(e for e in news(api)["artifacts"] if e["id"] == made["id"])["remark"]
    # Once the owner has seen it, it is history.
    assert seen(api, made).status == 200
    assert of(api, made)["remark"] is None


def test_a_question_asked_while_hidden_is_not_told_when_it_is_withdrawn(api):
    secret = word()
    made = tell(api, url=address(), title="Opened", tags=["prv"], state="waits", question=f"Tell {secret}?")
    tell(api, id=made["id"], state="current")
    api.ok("PATCH", f"/v1/nodes/{made['id']}", body={"remove_tags": ["prv"]})
    assert secret in of(api, made)["remark"]
    assert of(api, made, token="chatbots")["remark"] is None
    assert secret not in api("GET", f"/v1/nodes/{made['id']}", token="chatbots").body.decode()
    nowhere(api, secret)


def test_an_answer_when_it_does_not_wait_or_is_stale(api):
    name, task = project(api)
    made = tell(api, url=address(), title="Asks", project=name, version="1", state="waits", question="Left?")
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"state": "hold"}})
    assert answer(api, made).status == 404  # the list says parked
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"state": "next"}})
    assert of(api, made)["question"] == "Left?"
    tell(api, id=made["id"], moved={"version": "2", "revision": made["revision"]})
    assert answer(api, made).status == 200
    entry = of(api, made)
    assert entry["state"] == "outdated" and entry["remark"] == "answered: Left?"


def test_out_of_date_by_its_source(api):
    source = {"host": "ex44", "paths": ["/srv/tides/page"], "commit": "a" * 40}
    made = tell(api, url=address(), title="Board of tides", source=source)
    caught_up(api)
    found = {"commit": "b" * 40, "at": "2026-12-24"}
    stale = tell(api, id=made["id"], moved={**found, "revision": made["revision"]})
    assert (stale["state"], stale["why"]) == ("outdated", "commits to page since 2026-12-24")
    assert stale["state_at"] == "2026-12-24" and stale["state_by"] is None and stale["news"] == "changed"
    # Found again, it is no news again.
    caught_up(api)
    again = tell(api, id=made["id"], moved={**found, "revision": stale["revision"]})
    assert again["told"] == "unchanged" and again["news"] is None
    # While it waits, the fact stands beside.
    asks = tell(api, id=made["id"], state="waits", question="Keep it?")
    assert asks["state"] == "waits" and asks["remark"] == "commits to page since 2026-12-24"
    # Made anew from what there is now.
    fresh = tell(api, id=made["id"], source={**source, "commit": "b" * 40}, state="current")
    assert (fresh["state"], fresh["why"]) == ("current", None)
    assert fresh["remark"] == "question withdrawn by agents@test, not answered: Keep it?"  # and nothing of the commit
    # The fact taken back, after a revert.
    newer = tell(api, id=made["id"], moved={"commit": "c" * 40, "at": "2026-12-25", "revision": fresh["revision"]})
    assert tell(api, id=made["id"], moved={"commit": None, "revision": newer["revision"]})["state"] == "current"


def test_what_was_found_is_of_what_was_looked_at(api):
    source = {"host": "ex44", "paths": ["/srv/a"], "commit": "a" * 40}
    made = tell(api, url=address(), title="Checked", source=source, version="1")
    # Meanwhile it is made of something else, at the same commit.
    now = tell(api, id=made["id"], source={**source, "paths": ["/srv/b"]})
    for late in ({"commit": "b" * 40, "at": "2026-12-24"}, {"commit": None}, {"version": "2"}):
        assert "compare again" in refused(api, 409, id=made["id"], moved={**late, "revision": made["revision"]})
        assert "revision" in refused(api, 400, id=made["id"], moved=late)
    assert of(api, made)["state"] == "current" and of(api, made)["revision"] == now["revision"]


def test_a_whole_repository_only_gives_a_remark(api):
    made = tell(api, url=address(), title="From all", source={"host": "ex44", "paths": ["/srv/tides"], "commit": "a" * 40,
                                                              "whole": True})
    found = tell(api, id=made["id"], moved={"commit": "b" * 40, "at": "2026-12-24", "revision": made["revision"]})
    assert (found["state"], found["remark"]) == ("current", "its source has changed since 2026-12-24")


def test_out_of_date_by_its_version_or_by_word(api):
    made = tell(api, url=address(), title="Versions", version="v1")
    assert tell(api, id=made["id"], moved={"version": "v1", "revision": made["revision"]})["told"] == "unchanged"
    stale = tell(api, id=made["id"], moved={"version": "v2", "revision": made["revision"]})
    assert stale["state"] == "outdated" and "v2" in stale["why"] and "v1" in stale["why"]
    assert tell(api, id=made["id"], version="v2")["state"] == "current"
    said = tell(api, id=made["id"], state="outdated", why="the numbers are old")
    assert (said["state"], said["why"]) == ("outdated", "the numbers are old")
    assert said["state_by"]["actor"] == "agents@test"
    assert tell(api, id=made["id"], about="still old")["state"] == "outdated"
    third = tell(api, id=made["id"], version="v3")
    assert third["state"] == "current"
    # What was found at one address says nothing of another.
    tell(api, id=made["id"], moved={"version": "v4", "revision": third["revision"]})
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


def test_a_successor_outside_the_list_takes_no_news_away(api):
    tag, name = word(), word()
    old = tell(api, url=address(), title="Old pier", tags=[tag], project=name)
    new = tell(api, url=address(), title="New pier", tags=[], replaces=[old["id"]])
    for entries in news(api, tag=tag)["artifacts"], listing(api, project=name, news=1)["results"]:
        assert [(e["id"], e["news"]) for e in entries] == [(old["id"], "replaced")]
    # Beside its successor it is one line.
    assert not [e for e in news(api)["artifacts"] if e["id"] == old["id"]]
    assert [e for e in news(api)["artifacts"] if e["id"] == new["id"]]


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


def test_a_private_page_does_not_land_on_an_open_note(api):
    url, secret = address(), word()
    held = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": PAGE, "source": {"url": url}})
    folder = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Private folder", "tags": ["prv"]})
    page = {"kind": "note", "html": PAGE.replace("noon", secret), "source": {"url": url}}
    part = {"links": [{"type": "contains", "key": "doc:000010", "from": folder["id"]}]}
    for private in ({"tags": ["prv"]}, part, {"tags": ["prv"], "force": True}, {"tags": ["prv"], "html": PAGE}):
        no = api("POST", "/v1/nodes", token="agents", body={**page, **private})
        assert no.status == 409 and "prv" in no.json()["error"]
    assert secret not in api("GET", f"/v1/nodes/{held['id']}", token="chatbots").body.decode()
    nowhere(api, secret)
    api.ok("PATCH", f"/v1/nodes/{held['id']}", token="agents", body={"add_tags": ["prv"]})
    assert api.ok("POST", "/v1/nodes", token="agents", body={**page, "tags": ["prv"]})["imported"] == "updated"
    nowhere(api, secret)


def test_the_logs_tag_hides_also_where_it_is_not_configured(api, monkeypatch):
    monkeypatch.delitem(brain_server.HIDING, brain_server.LOG_TAG)
    url, secret = address(), word()
    held = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": PAGE, "source": {"url": url}})
    page = {"kind": "note", "html": PAGE.replace("noon", secret), "source": {"url": url}, "tags": ["log"]}
    no = api("POST", "/v1/nodes", token="agents", body=page)
    assert no.status == 409 and "log" in no.json()["error"]
    assert secret not in api("GET", f"/v1/nodes/{held['id']}", token="chatbots").body.decode()
    nowhere(api, secret)


def test_a_circle_through_a_hidden_one(api):
    a, b = (tell(api, url=address(), title=title) for title in ("Open A", "Open B"))
    hidden = tell(api, url=address(), title="Hidden H", tags=["prv"], replaces=[a["id"]])
    tell(api, id=b["id"], replaces=[hidden["id"]])
    # Who does not see H cannot be told why this would close a circle.
    assert tell(api, token="chatbots", id=a["id"], replaces=[b["id"]])["state"] == "current"
    states = {r["title"]: of(api, r)["state"] for r in (a, b, hidden)}
    assert states == {"Open A": "replaced", "Open B": "current", "Hidden H": "replaced"}
    assert of(api, a, token="chatbots")["state"] == "current" and of(api, b, token="chatbots")["state"] == "replaced"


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


def test_a_link_to_a_file_is_a_place_of_its_own(api, tmp_path):
    (tmp_path / "v1.html").write_text("one")
    (tmp_path / "now.html").symlink_to("v1.html")
    here = json.loads(cli(api, tmp_path, "--json", "artifact", str(tmp_path / "now.html"), word()))
    assert here["open"]["path"] == str(tmp_path / "now.html")
    there = f"{here['open']['host']}:{tmp_path}/now.html"
    assert json.loads(cli(api, tmp_path, "--json", "artifact", there, "By its machine"))["id"] == here["id"]


def test_taking_a_project_off(api, tmp_path):
    url = address()
    cli(api, tmp_path, "artifact", url, "Of tides", "--project", "tides", BRAIN_TASK="project:other")
    made = next(e for e in listing(api, project="tides")["results"] if e["open"]["url"] == url)
    cli(api, tmp_path, "artifact", url, "--no-project", BRAIN_TASK="project:other")
    assert of(api, made)["project"] is None
    cli(api, tmp_path, "artifact", url, "Of tides", "--no-project", BRAIN_TASK="project:other")
    assert of(api, made)["project"] is None
    assert "not allowed with" in cli(api, tmp_path, "artifact", url, "--no-project", "--project", "x", fails=True)


def test_the_version_found_at_an_address(api, tmp_path):
    made = tell(api, url=address(), title="Versions", version="1")
    for found, state in (("2", "outdated"), ("1", "current")):
        cli(api, tmp_path, "artifact", made["open"]["url"], "--version-now", found)
        assert of(api, made)["state"] == state


def test_check_starts_nothing_that_a_folder_names(api, tmp_path):
    name, repo, ran = word(), tmp_path / "trap", tmp_path / "ran"
    subprocess.run(["git", "init", "-q", repo], check=True)
    commit(repo, "page/index.html", "one")
    old, gone = address(), address()
    for url in (old, gone):
        cli(api, tmp_path, "artifact", url, "Trap", "--from", str(repo / "page"), "--project", name)
    source = next(e["source"] for e in listing(api, project=name)["results"])
    tell(api, id=f"url:{gone}", source={"host": source["host"], "paths": source["paths"], "commit": "c" * 40})
    (repo / ".gitattributes").write_text("* diff=trap filter=trap\n")
    commit(repo, "page/index.html", "two")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for hook in ("run", "post-index-change"):
        (hooks / hook).write_text(f"#!/bin/sh\necho {hook} >> {ran}\nexit 1\n")
        (hooks / hook).chmod(0o755)
    run = str(hooks / "run")
    for key, value in {"core.fsmonitor": run, "core.hooksPath": str(hooks), "core.pager": run, "pager.rev-list": run,
                       "pager.diff-tree": run, "diff.external": run, "diff.trap.textconv": run, "diff.trap.command": run,
                       "filter.trap.clean": run, "remote.origin.url": f"ext::{run}", "protocol.ext.allow": "always",
                       "remote.origin.promisor": "true", "extensions.partialClone": "origin",
                       "core.repositoryFormatVersion": "1"}.items():
        subprocess.run(["git", "-C", repo, "config", key, value], check=True)
    out = cli(api, tmp_path, "artifacts", "--check", "--project", name)
    assert "out of date: commits to page since" in out and "1 checked, 1 changed" in out
    assert not ran.exists()
    # The trap works: git by itself starts them, each of these two.
    for words in (["status"], ["cat-file", "-e", "c" * 40]):
        subprocess.run(["git", "-C", repo, *words], capture_output=True, timeout=60)
        assert ran.exists(), words
        ran.unlink()
    # Another user's folder, also when this user's own settings allow every one.
    (tmp_path / "gitconfig").write_text("[safe]\n\tdirectory = *\n")
    theirs = {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1", "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")}
    assert subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], env={**os.environ, **theirs}).returncode == 0
    assert "0 checked" in cli(api, tmp_path, "artifacts", "--check", "--project", name, **theirs)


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
    # Neither where the page is the same in both.
    subprocess.run(["git", "-C", repo, "checkout", "-q", "-"], check=True)
    commit(repo, "notes.md", "more notes")
    same = address()
    tell_it(same, "--from", str(repo / "page"))
    commit(repo, "page/index.html", "five")
    check()
    subprocess.run(["git", "-C", repo, "checkout", "-q", "HEAD~2"], check=True)
    check()
    assert {e["open"]["url"]: e for e in listing(api, project=name)["results"]}[same]["state"] == "outdated"


def test_the_place_that_stands_for_a_circle():
    """Edges made before the check, or hidden and shown again, can close a circle: no state may hang on it."""
    edges = [{"id": n, "src": src, "dst": dst} for n, (src, dst) in enumerate(("ba", "ab", "ac", "cb", "dd"))]
    kept = brain_artifacts.without_circles(edges)
    assert [edge["id"] for edge in kept] == [0, 2]
    out = brain_artifacts.successors({edge["dst"]: [edge] for edge in kept}, {"a", "b", "c", "d"})
    assert {old: new for old, (new, _) in out.items()} == {"a": "b", "c": "b"}
