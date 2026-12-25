"""Retry keys (docs/API.md §3): a write that sends the key of a record hidden
from its writer is answered as one that sends a free key, on every route that
takes one, the first time and on a retry."""

import json
import re
import shutil
import uuid

import psycopg
import pytest

import brain_server
from conftest import HIDING, SRC

VARIES = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9]{8}-[0-9]{6}"
                    r"|[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9:.]+(Z|[+-][0-9:]+)|\b[0-9a-f]{8}\b")


def new_key():
    return f"key-{uuid.uuid4().hex}"


def add(api, token="owner", **fields):
    return api.ok("POST", "/v1/nodes", token=token, body={"kind": "note", "title": "A record", **fields})


def client_id(key):
    return [{"scheme": "client", "value": key}]


def tool(name, **args):
    return "POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": name, "arguments": args}}


# Each write path that takes a retry key: the request, given the key and an open task and note to change.
PATHS = {
    "task": lambda key, task, note: ("POST", "/v1/tasks", {"title": "Sent", "client_id": key}),
    "task as a node": lambda key, task, note: ("POST", "/v1/nodes", {"kind": "task", "title": "Sent", "client_id": key}),
    "task's identifier": lambda key, task, note: ("POST", "/v1/tasks", {"title": "Sent", "identifiers": client_id(key)}),
    "note's identifier": lambda key, task, note: (
        "POST", "/v1/nodes", {"kind": "note", "title": "Sent", "identifiers": client_id(key)}),
    "node change": lambda key, task, note: ("PATCH", f"/v1/nodes/{note}", {"title": "Renamed", "identifiers": client_id(key)}),
    "task change": lambda key, task, note: ("PATCH", f"/v1/tasks/{task}", {"identifiers": client_id(key)}),
    "batch add": lambda key, task, note: (
        "POST", "/v1/tasks/batch", {"operations": [{"op": "add", "title": "Sent", "client_id": key}]}),
    "batch preview": lambda key, task, note: (
        "POST", "/v1/tasks/batch", {"dry_run": True, "operations": [{"op": "add", "title": "Sent", "client_id": key}]}),
    "batch change": lambda key, task, note: (
        "POST", "/v1/tasks/batch", {"operations": [{"op": "set", "ref": task, "identifiers": client_id(key)}]}),
    "MCP add": lambda key, task, note: tool("brain_add", kind="note", title="Sent", identifiers=[f"client:{key}"]),
    "MCP batch": lambda key, task, note: tool(
        "brain_task_batch", operations=[{"op": "add", "title": "Sent", "client_id": key}]),
}


def answers(api, path, key, token="chatbots"):
    """What the same request answers twice, without what differs between any two requests."""
    task, note = (add(api, token, kind=kind, title="Changed")["id"] for kind in ("task", "note"))
    method, route, body = PATHS[path](key, task, note)
    replies = [api(method, route, token=token, body=body) for _ in range(2)]
    return [(r.status, VARIES.sub("*", r.body.decode().replace(key, "KEY"))) for r in replies]


@pytest.mark.parametrize("holder", ["task", "note"])
@pytest.mark.parametrize("path", PATHS)
def test_a_hidden_records_key_is_answered_as_a_free_one(api, path, holder):
    key = new_key()
    hidden = add(api, kind=holder, title="Hidden", tags=["own"], identifiers=client_id(key))
    got = answers(api, path, key)
    assert got[0][0] == 200 and '"isError": true' not in got[0][1], got
    free = new_key()
    assert got == answers(api, path, free)
    # The key still names the hidden record to those who see it, and only to them.
    assert api.ok("GET", f"/v1/nodes/client:{key}")["id"] == hidden["id"]
    for named in (key, free):
        seen = api("GET", f"/v1/nodes/client:{named}", token="chatbots")
        assert seen.status == (404 if path == "batch preview" else 200)
        assert seen.status == 404 or seen.json()["id"] != hidden["id"]


def test_a_batch_prefix_tells_nothing_of_a_task_hidden_since(api):
    def replies(prefix):
        body = {"client_id": prefix, "operations": [{"op": "add", "title": "From the batch"}]}
        return [api.ok("POST", "/v1/tasks/batch", token="chatbots", body=body)["results"][0] for _ in range(2)]

    prefix = new_key()
    hidden = replies(prefix)[0]
    api.ok("PATCH", f"/v1/tasks/task:{hidden['number']}", body={"add_tags": ["own"]})
    first, again = replies(prefix)
    assert (first["status"], again["status"]) == ("created", "existing")
    assert first["number"] == again["number"] != hidden["number"]


def test_each_writer_keeps_its_own_record_under_a_shared_key(api):
    """Two records under one key are both seen by the owner: a retry and a
    reference find the caller's own, and the oldest for anyone else."""
    key = new_key()

    def create(token, title, **fields):
        return api.ok("POST", "/v1/tasks", token=token, body={"title": title, "client_id": key, **fields})

    hidden = create("agents", "The agents' task", tags=["prv"])
    opened = create("chatbots", "The chatbot's task")
    assert "existing" not in opened and opened["id"] != hidden["id"]
    for token, own in (("agents", hidden), ("chatbots", opened), ("owner", hidden), ("tasks", hidden)):
        if token != "tasks":
            retry = create(token, "Sent again")
            assert retry["existing"] and retry["id"] == own["id"], token
            linking = add(api, token, body=f"[it](client:{key})")
            assert [link["id"] for link in linking["links"]] == [own["id"]], token
        done = api.ok("PATCH", f"/v1/tasks/client:{key}", token=token, body={"priority": "B"})
        assert done["id"] == own["id"], token
    # A key its writer sees in use is still refused to another record.
    refused = api("POST", "/v1/nodes", token="chatbots",
                  body={"kind": "note", "title": "Taken", "identifiers": client_id(key)})
    assert (refused.status, refused.json()) == (409, {"error": f"identifier already exists: client:{key}"})
    # Once the first is open to the chatbot too, its retry still finds the task it made.
    api.ok("PATCH", f"/v1/tasks/{hidden['id']}", body={"remove_tags": ["prv"]})
    assert create("chatbots", "Sent again")["id"] == opened["id"]


def test_a_review_id_tells_nothing_of_a_card_hidden_since(api):
    cards = [add(api, "chatbots", kind="flashcard", title=title, props={"front": "f", "back": "b"})
             for title in ("Reviewed first", "Reviewed next", "Reviewed last")]
    rid = str(uuid.uuid4())
    made = {card["id"]: f"2026-12-0{day}T10:00:00Z" for day, card in enumerate(cards, 1)}

    def send(card, token="chatbots", grade=3):
        return api("POST", "/v1/reviews", token=token, body={"reviews": [
            {"id": rid, "card": card["id"], "grade": grade, "reviewed_at": made[card["id"]]}]})

    def over_mcp(card):
        """The same review without its time, which brain knows from the first one."""
        result = api.ok("POST", "/mcp", token="chatbots", body=tool(
            "brain_review", id=rid, card=card["id"], grade=3)[2])["result"]
        assert not result["isError"], result
        return json.loads(result["content"][0]["text"])["review"]

    assert send(cards[0]).status == 200 and send(cards[1]).status == 409
    api.ok("PATCH", f"/v1/nodes/{cards[0]['id']}", body={"add_tags": ["own"]})
    first, again = send(cards[1]), send(cards[1])
    assert "existing" not in first.json()["reviews"][0] and again.json()["reviews"][0]["existing"] is True
    assert send(cards[2]).status == 409 and send(cards[1], grade=1).status == 409
    assert over_mcp(cards[1])["cursor"] == first.json()["reviews"][0]["cursor"]
    # Both are the writer's reviews once it sees both cards again.
    api.ok("PATCH", f"/v1/nodes/{cards[0]['id']}", body={"remove_tags": ["own"]})
    for card in cards[:2]:
        saved, = send(card).json()["reviews"]
        assert saved["existing"] is True and saved["card"] == card["id"]
        assert over_mcp(card) == saved


def test_migration_016_keeps_keys_and_every_other_name_unique(cluster, service_config, tmp_path, monkeypatch):
    # The service of now on tables of then, which have no closing records to ask for (020).
    monkeypatch.setattr(brain_server, "unread_records", lambda cur, caller, ids: {})
    db = "brain_before_retry_keys"
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    for path in (SRC / "migrations").glob("*.sql"):
        if path.name < "016-":
            shutil.copy(path, tmp_path)
    config = {**service_config, "database": f"host={cluster['sockets']} dbname={db} user=brain",
              "migrations": str(tmp_path)}
    brain_server.migrate(config)
    owner = brain_server.Caller("owner", brain_server.SYSTEM_ACTOR, list(HIDING), "owner")

    def create(cur, title, **fields):
        return brain_server.create_task(cur, owner, {}, {"title": title, "client_id": "before", **fields})

    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, owner.actor, owner.clearance, owner.trust, "test")
        before = create(cur, "Made before", tags=["own"])
    shutil.copy(SRC / "migrations" / "016-retry-keys.sql", tmp_path)
    brain_server.migrate(config)
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, owner.actor, owner.clearance, owner.trust, "test")
        again = create(cur, "Made before")
        assert again["existing"] and again["id"] == before["id"]
        # Two tasks of one transaction start from one second: the second id is moved on.
        numbers = [brain_server.create_task(cur, owner, {}, {"title": "New"})["number"] for _ in range(2)]
        assert len(set(numbers)) == 2
        with pytest.raises(psycopg.errors.UniqueViolation):
            cur.execute("INSERT INTO identifier (scheme, value, node_id) SELECT 'task', %s, id FROM node"
                        " WHERE title = 'brain service'", (numbers[0],))
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, owner.actor, [], owner.trust, "test")
        opened = create(cur, "Made after")
        assert "existing" not in opened and opened["id"] != before["id"]
