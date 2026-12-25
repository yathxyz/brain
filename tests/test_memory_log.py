"""The memory log (docs/API.md §13): lines of at most
280 bytes at gap-free positions, never changed, seen only by the tokens
cleared for the tag log, and `brain remember`."""

import io
import json
import os
import subprocess
import sys
import urllib.error
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

import brain_cli
import brain_server
from conftest import HIDING, SRC
from test_cli import CLI


def remember(api, text, token="owner", **fields):
    return api("POST", "/v1/log/lines", token=token, body={"text": text, **fields})


def line(api, text, token="owner", **fields):
    response = remember(api, text, token, **fields)
    assert response.status == 200, (response.status, response.body)
    return response.json()


def next_position(api):
    """The position the next line takes: one past a line written now."""
    return line(api, f"position probe {uuid.uuid4()}")["props"]["pos"] + 1


def test_a_line_is_one_line_of_at_most_280_bytes(api):
    saved = line(api, "é" * 140)  # 280 bytes in 140 characters
    assert saved["kind"] == "line" and saved["tags"] == ["log"] and saved["title"] == "é" * 140
    assert saved["trust"] == "agent" and saved["occurred_at"] is not None
    assert {"scheme": "line", "value": str(saved["props"]["pos"]), "content_hash": None} in saved["identifiers"]
    refused = remember(api, "é" * 140 + "x")
    assert (refused.status, refused.json()["error"]) == (400, "a line is at most 280 bytes")
    for text in ("two\nlines", "two\r\nlines", "carriage\rreturn", "line separator", "a\ttab", "nul\x00"):
        refused = remember(api, text)
        assert refused.status == 400 and "one line" in refused.json()["error"], (text, refused.body)
    for text in ("", "   "):
        assert remember(api, text).status == 400
    assert remember(api, None).status == 400
    secret = remember(api, "the key is ghp_abcdefghijklmnopqrstuvwxyz0123456789AB")
    assert secret.status == 400 and "secret" in secret.json()["error"]


def test_a_request_names_no_tags_and_no_other_fields(api):
    for field, value in (("tags", ["prv"]), ("tags", []), ("add_tags", ["x"]), ("remove_tags", ["log"])):
        refused = remember(api, "a line that names tags", **{field: value})
        assert (refused.status, refused.json()["error"]) == (400, "a line carries the log's tag, log, and no other")
    for field, value in (("kind", "note"), ("props", {"pos": 0}), ("trust", "owner"), ("identifiers", [])):
        assert remember(api, "a line with another field", **{field: value}).status == 400, field
    for harness in ("Claude", "-omp", "a b", "x" * 33, "", 7):
        assert remember(api, "a line from a harness by another name", harness=harness).status == 400, harness
    saved = line(api, "a line with its project and harness", project="example", harness="omp")
    assert {k: saved["props"][k] for k in ("project", "harness")} == {"project": "example", "harness": "omp"}
    assert line(api, "a line from codex", harness="codex-1.2_x")["props"]["harness"] == "codex-1.2_x"


def test_positions_are_gap_free_under_concurrent_writers(api):
    start = next_position(api)
    with ThreadPoolExecutor(20) as pool:
        saved = list(pool.map(lambda n: line(api, f"concurrent line {n}", token=("owner", "agents")[n % 2]),
                              range(20)))
    assert sorted(s["props"]["pos"] for s in saved) == list(range(start, start + 20))
    assert len({s["id"] for s in saved}) == 20
    # A refused line takes no position.
    assert remember(api, "about nothing there", about=[str(uuid.uuid4())]).status == 404
    assert remember(api, "x" * 281).status == 400
    assert line(api, "after the refused ones")["props"]["pos"] == start + 20


def test_a_retried_save_with_the_same_key_stores_once(api):
    key = f"retry-{uuid.uuid4()}"
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Retry target"})
    first = line(api, "saved once though sent twice", client_id=key, about=[note["id"]])
    again = line(api, "saved once though sent twice", client_id=key, about=[note["id"][-8:]])
    assert again["existing"] is True and "existing" not in first
    assert (again["id"], again["props"]["pos"]) == (first["id"], first["props"]["pos"])
    assert [link["id"] for link in again["links"]] == [note["id"]]
    assert line(api, "the line after")["props"]["pos"] == first["props"]["pos"] + 1
    # The same key for another line or other links is a conflict.
    for text, about in (("another line", [note["id"]]), ("saved once though sent twice", [])):
        refused = remember(api, text, client_id=key, about=about)
        state = api.ok("GET", "/v1/log/blocks")
        assert refused.status == 409 and refused.json() == {
            "error": f"client_id {key} is another line's", "due": state["due"], "next": state["next"]}

    # The checks still run on a retry.
    assert remember(api, "x" * 281, client_id=key).status == 400
    assert remember(api, "a line", client_id="").status == 400


def test_a_line_never_changes(api, service_config):
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Never changes target"})
    saved = line(api, "a line nobody may change", about=[note["id"]])
    ref = f"/v1/nodes/{saved['id']}"
    for token in ("owner", "agents"):
        for change in ({"title": "changed"}, {"body": "added"}, {"set_props": {"pos": 0}},
                       {"remove_tags": ["log"]}, {"add_tags": ["prv"]}, {"tags": []}, {"deleted": True},
                       {"trust": "external"}, {"kind": "note"}, {"occurred_at": "2026-01-01T00:00:00Z"},
                       {"identifiers": [{"scheme": "doi", "value": f"10.1000/{uuid.uuid4()}"}]}):
            refused = api("PATCH", ref, token=token, body=change)
            assert refused.status == 403 and "never changes" in refused.json()["error"], (token, change)
    # Nor by retagging what a search finds (a search finds lines only when asked for them).
    out = api.ok("POST", "/v1/tag", body={"query": '"a line nobody may change"', "remove": ["log"], "add": ["x"]})
    assert out["matched"] == 0, out
    out = api.ok("POST", "/v1/tag", body={"query": 'kind:line and "a line nobody may change"',
                                          "remove": ["log"], "add": ["x"]})
    assert (out["matched"], out["changed"], out["refused"]) == (1, 0, 1), out
    # Nor its links: none added from it, none retracted.
    [about] = saved["links"]
    assert api("POST", f"/v1/edges/{about['edge_id']}/retract").status == 403
    other = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Another target"})
    assert api("POST", "/v1/edges", body={"src": saved["id"], "type": "about", "dst": other["id"]}).status == 403
    assert api("POST", "/v1/nodes", body={"kind": "note", "title": "Linked from a line",
                                          "links": [{"type": "about", "from": saved["id"]}]}).status == 403
    # A record may link to a line.
    api.ok("POST", "/v1/edges", body={"src": other["id"], "type": "about", "dst": f"line:{saved['props']['pos']}"})
    # Nor through the database: the kind is immutable.
    with brain_server.connect(service_config) as conn, conn.transaction(), conn.cursor() as cur:
        brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
        with pytest.raises(psycopg.errors.RaiseException, match="content cannot change"):
            cur.execute("UPDATE node SET title = 'changed' WHERE id = %s", (saved["id"],))
    shown = api.ok("GET", ref)
    assert (shown["title"], shown["tags"], shown["revision"], shown["deleted_at"]) == (
        "a line nobody may change", ["log"], 1, None)


def test_lines_are_written_only_through_the_log(api, cluster):
    assert api("POST", "/v1/nodes", body={"kind": "line", "title": "a line by the back door"}).status == 400
    out = api.ok("POST", "/mcp", token="agents", body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "brain_add", "arguments": {"kind": "line", "title": "a line by MCP"}}})
    assert out["result"]["isError"] and "POST /v1/log/lines" in out["result"]["content"][0]["text"]
    taken = api("POST", "/v1/nodes", body={"kind": "note", "title": "Claims a position",
                                           "identifiers": [{"scheme": "line", "value": "999999"}]})
    assert (taken.status, taken.json()["error"]) == (400, "line: identifiers are assigned by brain, not written")
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Would become a line"})
    assert api("PATCH", f"/v1/nodes/{note['id']}", body={"kind": "line"}).status == 403


def test_a_token_not_cleared_for_log_sees_no_line(api):
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Open note about logs"})
    cursor = api.ok("GET", "/v1/changes?after=now", token="chatbots")["cursor"]
    saved = line(api, "zebra crossings are logged here", about=[note["id"]])
    nid, pos = saved["id"], saved["props"]["pos"]
    for token in ("chatbots", "laptop"):
        for path in (f"/v1/nodes/{nid}", f"/v1/nodes/{nid[-8:]}", f"/v1/nodes/line:{pos}",
                     f"/v1/nodes/{nid}/history", f"/v1/resolve?scheme=line&value={pos}"):
            assert api("GET", path, token=token).status == 404, (token, path)
        for path in ("/v1/search?q=zebra+crossings", "/v1/search?q=kind:line", "/v1/titles?q=zebra",
                     "/v1/recent?kind=line", "/v1/recent?limit=200"):
            assert nid not in str(api.ok("GET", path, token=token)), (token, path)
        # Not as a backlink of the record it is about, nor in the change feed, node or edge.
        assert api.ok("GET", f"/v1/nodes/{note['id']}", token=token)["links"] == []
        feed = api.ok("GET", f"/v1/changes?after={cursor}&limit=200", token=token)["changes"]
        assert nid not in str(feed), feed
        assert api.ok("GET", "/v1/changes?after=0&kind=line&limit=200", token=token)["changes"] == []
        # Nor writes one: there is no log for it.
        refused = remember(api, "a line from outside", token=token)
        assert (refused.status, refused.json()["error"]) == (404, "no memory log within your clearance")
        # Nor links its own records to one.
        mine = api.ok("POST", "/v1/nodes", token=token, body={"kind": "note", "title": "A note of its own"})
        assert api("POST", "/v1/edges", token=token,
                   body={"src": mine["id"], "type": "about", "dst": nid}).status == 404
    # The agents see the line, its link and the backlink, in reads and in the feed.
    assert api.ok("GET", f"/v1/nodes/line:{pos}", token="agents")["id"] == nid
    assert [(link["rel"], link["id"]) for link in api.ok("GET", f"/v1/nodes/{note['id']}", token="agents")["links"]] \
        == [("subject of", nid)]
    assert nid in str(api.ok("GET", "/v1/search?q=zebra+crossings+kind:line", token="agents"))
    assert nid not in str(api.ok("GET", "/v1/search?q=zebra+crossings", token="agents"))
    feed = api.ok("GET", f"/v1/changes?after={cursor}&limit=200", token="agents")["changes"]
    assert {"created", "linked"} <= {change["op"] for change in feed if nid in str(change)}


@pytest.mark.parametrize("token", ["reader", "tasks", "notes", "projector"])
def test_narrow_tokens_write_no_line(api, token):
    assert remember(api, "a line from a narrow token", token=token).status == 403


def test_about_an_unknown_or_hidden_record_is_refused_alike(api):
    start = next_position(api)
    hidden = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Owner's own note", "tags": ["own"],
                                               "identifiers": [{"scheme": "doi", "value": "10.1000/log-held"}]})
    deleted = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "Deleted note"})
    api.ok("PATCH", f"/v1/nodes/{deleted['id']}", token="agents", body={"deleted": True})

    def refusal(ref):
        response = remember(api, "about something", token="agents", about=[ref])
        return response.status, response.json()["error"].replace(ref, "REF")

    assert refusal("doi:10.1000/log-held") == refusal("doi:10.1000/log-free") == (
        404, "no node with identifier REF within your clearance")
    unknown = str(uuid.uuid4())
    assert refusal(hidden["id"]) == refusal(unknown) == refusal(deleted["id"]) == (
        404, "links need two live records within your clearance")
    assert refusal(hidden["id"][-8:])[0] == 404
    for ref in ("not-an-id", "", 12, {"id": unknown}, "doi:"):
        assert remember(api, "about a malformed ref", token="agents", about=[ref]).status == 400, ref
    assert remember(api, "about not a list", token="agents", about="task:1").status == 400
    # The owner, cleared for own, links to the hidden note; the agents see the line but not the link.
    owned = line(api, "about the owner's own note", about=["doi:10.1000/log-held"])
    assert owned["props"]["pos"] == start and [link["id"] for link in owned["links"]] == [hidden["id"]]
    assert api.ok("GET", f"/v1/nodes/{owned['id']}", token="agents")["links"] == []


def test_a_line_is_about_at_most_four_records(api):
    notes = [api.ok("POST", "/v1/nodes", body={"kind": "note", "title": f"About target {n}"})["id"]
             for n in range(5)]
    refused = remember(api, "about five records", about=notes)
    assert (refused.status, refused.json()["error"]) == (400, "a line is about at most 4 records")
    saved = line(api, "about four records", about=notes[:4])
    assert sorted((link["rel"], link["id"]) for link in saved["links"]) == sorted(("about", n) for n in notes[:4])
    # The same record named twice is linked once.
    twice = line(api, "about one record twice", about=[notes[4], notes[4][-8:]])
    assert [link["id"] for link in twice["links"]] == [notes[4]]


@pytest.fixture
def remember_cli(service, cluster, tmp_path):
    return cli(service, cluster, tmp_path)


def cli(service, cluster, cwd):
    """run(*args, token=, input=, **env): the brain command against SERVICE, its stdin INPUT or empty."""
    def run(*args, token="owner", input=None, **env):
        environment = {key: value for key, value in os.environ.items()
                       if key not in ("CLAUDE_CODE_SESSION_ID", "OMP_BRAIN", "BRAIN_SESSION", "WB_SESSION",
                                      "BRAIN_HARNESS")}
        environment.update(BRAIN_URL=service, BRAIN_TOKEN_FILE=str(cluster["root"] / f"{token}.token"),
                           PYTHONPATH=str(SRC), BRAIN_PROJECT="example", **{"BRAIN_AGENT": "1", **env})
        return subprocess.run([sys.executable, "-I", "-c", CLI, *args], capture_output=True, text=True,
                              env=environment, cwd=cwd, input=input,
                              stdin=subprocess.DEVNULL if input is None else None)
    return run


def test_brain_remember(api, remember_cli):
    task = api.ok("POST", "/v1/tasks", body={"title": "Remembered task"})
    start = next_position(api)
    done = remember_cli("remember", "the CLI saves a line", "--about", f"task:{task['number']}",
                        token="agents", CLAUDE_CODE_SESSION_ID="s-1")
    # Then the next compression's prompt, when one is due.
    assert (done.returncode, done.stdout.split("\n")[0], done.stderr) == (0, f"Saved as #{start}.", "")
    shown = api.ok("GET", f"/v1/nodes/line:{start}")
    assert shown["props"] == {"pos": start, "project": "example", "harness": "claude"}
    assert shown["created_in"] == "claude-code:s-1" and shown["created_by_title"] == "agents@test"
    assert [(link["rel"], link["id"]) for link in shown["links"]] == [("about", task["id"])]
    done = remember_cli("remember", "a line from omp", OMP_BRAIN="1")
    assert done.returncode == 0 and api.ok("GET", f"/v1/nodes/line:{start + 1}")["props"]["harness"] == "omp"
    done = remember_cli("remember", "-", input="a line from codex, on stdin\n", OMP_BRAIN="1", BRAIN_HARNESS="codex")
    assert done.returncode == 0, done.stderr
    shown = api.ok("GET", f"/v1/nodes/line:{start + 2}")
    assert (shown["title"], shown["props"]["harness"]) == ("a line from codex, on stdin", "codex")
    start += 1
    done = remember_cli("remember", "too many", *(f"--about=task:{task['number']}" for _ in range(5)))
    assert done.returncode == 1 and "at most 4 records (HTTP 400)" in done.stderr
    # A key makes a retried save return the first line, not a second one.
    once = remember_cli("remember", "saved once though run twice", "--client-id", f"cli-{uuid.uuid4()}")
    key = once.args[once.args.index("--client-id") + 1]
    twice = remember_cli("remember", "saved once though run twice", "--client-id", key)
    assert (once.returncode, twice.returncode, twice.stdout) == (0, 0, once.stdout), (once, twice)
    assert once.stdout.split("\n")[0] == f"Saved as #{start + 2}."
    assert next_position(api) == start + 4
    done = remember_cli("remember", "an empty key is not a fresh one", "--client-id", "")
    assert done.returncode == 1 and "client_id cannot be empty (HTTP 400)" in done.stderr
    assert next_position(api) == start + 5
    done = remember_cli("remember", "from outside", token="chatbots")
    assert done.returncode == 1 and "no memory log within your clearance (HTTP 404)" in done.stderr


def test_a_line_retry_key_tells_nothing_outside_the_log(api):
    key = f"shared-{uuid.uuid4()}"
    line(api, "a line under a key", client_id=key)
    # A token not cleared for log makes records with the same key, as if the line were not there.
    assert api.ok("POST", "/v1/tasks", token="chatbots", body={"title": "Chatbot task", "client_id": key})["number"]
    other = f"shared-{uuid.uuid4()}"
    api.ok("POST", "/v1/nodes", token="chatbots", body={"kind": "note", "title": "Keyed note",
                                                        "identifiers": [{"scheme": "client", "value": other}]})
    # And the log's keys are its own: a line may take a key a record holds.
    assert line(api, "a line under a record's key", client_id=other)["props"]["pos"] >= 0


def test_log_hides_its_lines_where_it_is_not_declared(api, service_config, tmp_path):
    saved = line(api, "a line that log hides")
    declared = {tag: who for tag, who in HIDING.items() if tag != "log"}
    config = {**service_config, "hiding": declared, "tokens": {}}
    # brain starts without log declared, and then nobody is cleared for it.
    assert brain_server.load_callers(config) == ({}, None)
    token = tmp_path / "log.token"
    token.write_text("x" * 40)
    with pytest.raises(SystemExit, match="hide nothing"):
        brain_server.load_callers({**config, "tokens": {"log": {
            "file": str(token), "actor": {"kind": "agent", "name": "log@test"}, "clearance": ["log"],
            "trust": "agent"}}})
    # A caller cleared for every declared tag still sees no line.
    with brain_server.connect(config) as conn, conn.transaction(), conn.cursor() as cur:
        brain_server.set_context(cur, config, brain_server.SYSTEM_ACTOR, list(declared), "owner", "test")
        cur.execute("SELECT id FROM node WHERE kind = 'line'")
        assert cur.fetchall() == []
        cur.execute("SELECT FROM identifier WHERE node_id = %s", (saved["id"],))
        assert cur.fetchall() == []


def test_a_replay_is_the_writers_own_and_as_first_sent(api):
    key = f"writer-{uuid.uuid4()}"
    line(api, "the owner's line", client_id=key)
    refused = remember(api, "the owner's line", token="agents", client_id=key)
    assert refused.status == 409, refused.body
    # A target hidden since does not make a different request look like the first one.
    note = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "Hidden later"})
    key = f"about-{uuid.uuid4()}"
    line(api, "a line about a note hidden later", token="agents", client_id=key, about=[note["id"]])
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"add_tags": ["own"]})
    assert api("GET", f"/v1/nodes/{note['id']}", token="agents").status == 404
    refused = remember(api, "a line about a note hidden later", token="agents", client_id=key)
    assert refused.status == 409, refused.body


def test_about_must_be_a_list_and_text_valid_unicode(api):
    for about in (False, 0, "", None):
        assert remember(api, "about not a list", about=about).status == 400, about
    for raw in (b'{"text": "a\\ud800b"}', b'{"text": "a line", "client_id": "k\\ud800"}',
                b'{"text": "a line", "project": "p\\udfff"}', b'{"text": "a line", "about": ["doi:10.1/\\ud800"]}'):
        response = api("POST", "/v1/log/lines", raw=raw)
        assert response.status == 400, (raw, response.body)


def test_the_migration_refuses_line_identifiers_held_already(service_config):
    sql = (SRC / "migrations" / "013-memory-log.sql").read_text()
    with brain_server.connect(service_config) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.RaiseException, match="line: identifiers"), conn.transaction():
            brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
            cur.execute("INSERT INTO identifier (scheme, value, node_id)"
                        " SELECT 'line', '9999999', id FROM node WHERE kind = 'note' LIMIT 1")
            cur.execute(sql)


def test_brain_remember_sends_again_after_a_failure_whatever_its_body(monkeypatch):
    """A 5xx whose body is not a JSON object (null) is a failure like any
    other: sent again, once, with the same key."""
    sent = []

    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def open_(request, timeout):
        sent.append(json.loads(request.data))
        if len(sent) == 1:
            raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"null"))
        return Answer(b'{"props": {"pos": 7}}')

    client = brain_cli.Client.__new__(brain_cli.Client)
    client.url, client.token, client.login_config, client.open = "http://brain.test", "t", None, open_
    monkeypatch.setattr(brain_cli.time, "sleep", lambda seconds: None)
    body = {"text": "a line", "client_id": "k-1"}
    assert brain_cli.call_again(client, "POST", "/v1/log/lines", body) == {"props": {"pos": 7}}
    assert sent == [body, body]
    # A refusal (4xx) is not sent again, whatever its body.
    sent.clear()

    def refuse(request, timeout):
        sent.append(json.loads(request.data))
        raise urllib.error.HTTPError(request.full_url, 409, "Conflict", {}, io.BytesIO(b"[]"))

    client.open = refuse
    with pytest.raises(brain_cli.BrainError) as error:
        brain_cli.call_again(client, "POST", "/v1/log/lines", body)
    assert (error.value.status, error.value.payload, len(sent)) == (409, {}, 1)
