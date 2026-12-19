"""The memory log's tree (docs/API.md §13): one-line summaries of aligned
blocks of lines, written by agents from the prompts the log's writes hand
out, redone on request, and as hidden as the lines. These tests run on a
database of their own (module_api), in order: each starts where the one
before left the log."""

import shutil
import uuid

import psycopg
import pytest
from psycopg.types.json import Jsonb

import brain_server
from conftest import HIDING, SRC
from test_memory_log import cli


def add(api, n, token="owner"):
    """N new lines; the answer to the last."""
    out = None
    for _ in range(n):
        out = api.ok("POST", "/v1/log/lines", token=token, body={"text": f"line {uuid.uuid4().hex[:8]}"})
    return out


def answer(api, lo, hi, text=None, generation=0, token="owner"):
    return api("POST", "/v1/log/blocks", token=token,
               body={"lo": lo, "hi": hi, "generation": generation, "text": text or f"summary of #{lo}-{hi}"})


def settle(api, lo, hi, text=None, generation=0):
    response = answer(api, lo, hi, text, generation)
    assert response.status == 200, (response.status, response.body)
    return response.json()


def due(api):
    return api.ok("GET", "/v1/log/blocks")


def settle_all(api):
    """Answer every prompt in the order they come; the (width, lo) of each."""
    order = []
    while (prompt := due(api)["next"]) is not None:
        order.append((prompt["hi"] - prompt["lo"] + 1, prompt["lo"]))
        settle(api, prompt["lo"], prompt["hi"], generation=prompt["generation"])
    return order


def summarized(api, block):
    return sorted(link["id"] for link in block["links"] if link["rel"] == "summarizes")


def line_ids(api, *positions):
    return sorted(api.ok("GET", f"/v1/nodes/line:{pos}")["id"] for pos in positions)


def test_blocks_come_due_as_lines_complete_them(module_api):
    api = module_api
    assert due(api) == {"lines": 0, "due": 0, "next": None}
    first = add(api, 1)
    assert (first["props"]["pos"], first["due"], first["next"]) == (0, 0, None)
    second = add(api, 1)
    assert second["due"] == 1
    assert second["next"] == {"lo": 0, "hi": 1, "generation": 0, "remaining": 0, "bytes": 280, "inputs": [
        {"pos": 0, "date": first["occurred_at"][:10], "text": first["title"]},
        {"pos": 1, "date": second["occurred_at"][:10], "text": second["title"]}]}
    add(api, 2)
    state = due(api)
    assert (state["lines"], state["due"]) == (4, 3)
    assert (state["next"]["lo"], state["next"]["hi"], state["next"]["remaining"]) == (0, 1, 2)


def test_an_answer_settles_a_block_whose_halves_are_settled(module_api):
    api = module_api
    # Out of order is fine when the halves are lines.
    later = settle(api, 2, 3)
    assert summarized(api, later) == line_ids(api, 2, 3)
    assert (later["due"], later["next"]["lo"], later["next"]["hi"]) == (2, 0, 1)
    # Not when a half waits; the refusal says what is due.
    refused = answer(api, 0, 3)
    assert refused.status == 409
    assert refused.json() == {"error": "#0-3 is not ready: its halves are not compressed yet", "due": 2,
                              "next": later["next"]}
    block = settle(api, 0, 1, "the first two lines")
    assert (block["kind"], block["title"], block["tags"], block["trust"]) == ("block", "the first two lines",
                                                                               ["log"], "agent")
    assert block["props"] == {"lo": 0, "hi": 1, "generation": 0} and block["body"] is None
    assert [i["value"] for i in block["identifiers"] if i["scheme"] == "block"] == ["0-1:0"]
    assert summarized(api, block) == line_ids(api, 0, 1)
    # The same answer again is a retry; another is refused.
    again = settle(api, 0, 1, "the first two lines")
    assert (again["id"], again["existing"]) == (block["id"], True)
    refused = answer(api, 0, 1, "another summary")
    assert refused.status == 409 and refused.json()["error"] == "#0-1 is already settled"
    top = settle(api, 0, 3)
    assert summarized(api, top) == sorted([block["id"], later["id"]])
    assert (top["due"], top["next"]) == (0, None)


def test_prompts_come_narrowest_then_oldest_with_lines_up_to_16(module_api):
    api = module_api
    add(api, 28)  # 32 lines
    state = due(api)
    assert state["due"] == 14 + 7 + 4 + 2 + 1
    order = []
    while (prompt := due(api)["next"]) is not None:
        width = prompt["hi"] - prompt["lo"] + 1
        order.append((width, prompt["lo"]))
        assert prompt["remaining"] == due(api)["due"] - 1
        if width <= 16:
            assert [row["pos"] for row in prompt["inputs"]] == list(range(prompt["lo"], prompt["hi"] + 1))
        else:
            half = width // 2
            assert [(row["lo"], row["hi"], row["text"]) for row in prompt["inputs"]] == [
                (lo, lo + half - 1, f"summary of #{lo}-{lo + half - 1}") for lo in (prompt["lo"], prompt["lo"] + half)]
        settle(api, prompt["lo"], prompt["hi"])
    assert order == sorted(order) and order[-1] == (32, 0) and len(order) == 28


def test_a_redo_drops_a_block_and_those_above_it(module_api):
    api = module_api
    add(api, 32)  # 64 lines: #32-63 and #0-63 come due
    assert (64, 0) not in settle_all_upto(api, 32)
    assert (due(api)["next"]["lo"], due(api)["next"]["hi"]) == (0, 63)
    before = {f"{lo}-{hi}": api.ok("GET", f"/v1/nodes/block:{lo}-{hi}:0")["id"]
              for lo, hi in ((0, 3), (4, 5), (4, 7), (0, 7), (0, 15), (0, 31), (8, 15))}
    out = api.ok("POST", "/v1/log/redo", body={"lo": 4, "hi": 7, "generation": 0})
    assert out["dropped"] == 4 and out["next"]["lo"] == 4 and out["next"]["hi"] == 7
    assert out["next"]["generation"] == 1
    for name in ("4-7", "0-7", "0-15", "0-31"):
        shown = api.ok("GET", f"/v1/nodes/block:{name}:0")
        assert shown["deleted_at"] is not None and shown["id"] == before[name], name
    for name in ("0-3", "4-5", "8-15"):
        assert api.ok("GET", f"/v1/nodes/block:{name}:0")["deleted_at"] is None, name
    # A second redo has nothing to drop.
    refused = api("POST", "/v1/log/redo", body={"lo": 4, "hi": 7})
    assert refused.status == 409 and refused.json()["error"] == "#4-7 is not compressed: nothing to redo"
    assert refused.json()["next"] == out["next"]
    # Answers to the prompts from before are refused, an ancestor never settled (#0-63) included.
    for lo, hi in ((4, 7), (0, 7), (0, 63)):
        refused = answer(api, lo, hi)
        assert refused.status == 409, (lo, hi, refused.body)
        assert refused.json()["error"] == f"#{lo}-{hi} changed since its prompt: discard that answer"
    redone = settle(api, 4, 7, generation=1)
    assert [i["value"] for i in redone["identifiers"] if i["scheme"] == "block"] == ["4-7:1"]
    assert summarized(api, redone) == sorted([before["4-5"], api.ok("GET", "/v1/nodes/block:6-7:0")["id"]])
    # A redo naming a generation the block no longer has is refused, and changes nothing.
    stale = api("POST", "/v1/log/redo", body={"lo": 4, "hi": 7, "generation": 0})
    assert stale.status == 409 and "changed since its prompt" in stale.json()["error"]
    out = api.ok("POST", "/v1/log/redo", body={"lo": 4, "hi": 7, "generation": 1})
    assert out["dropped"] == 1
    assert [i["value"] for i in settle(api, 4, 7, generation=2)["identifiers"] if i["scheme"] == "block"] == ["4-7:2"]
    assert settle_all(api) == [(8, 0), (16, 0), (32, 0), (64, 0)]
    assert api.ok("GET", "/v1/nodes/block:0-63:2")["props"] == {"lo": 0, "hi": 63, "generation": 2}


def settle_all_upto(api, width):
    """Answer prompts while they are narrower than WIDTH."""
    order = []
    while (prompt := due(api)["next"]) is not None and prompt["hi"] - prompt["lo"] + 1 <= width:
        order.append((prompt["hi"] - prompt["lo"] + 1, prompt["lo"]))
        settle(api, prompt["lo"], prompt["hi"], generation=prompt["generation"])
    return order


def test_a_block_is_named_by_its_aligned_range(module_api):
    api = module_api
    for lo, hi in ((0, 0), (1, 2), (2, 5), (0, 2), (-2, -1)):
        refused = answer(api, lo, hi)
        assert refused.status == 400 and "is not a block" in refused.json()["error"], (lo, hi)
    refused = answer(api, 64, 65)
    assert (refused.status, refused.json()["error"]) == (404, "#64-65 is not in the log yet: it holds 64 lines")
    for body in ({"lo": 0, "hi": 1, "text": "x"}, {"lo": 0, "hi": 1, "generation": "0", "text": "x"},
                 {"lo": "0", "hi": 1, "generation": 0, "text": "x"}, {"lo": 0, "hi": 1, "generation": 0},
                 {"lo": 0, "hi": 1, "generation": 0, "text": "two\nlines"},
                 {"lo": 0, "hi": 1, "generation": 0, "text": "x", "tags": ["prv"]}):
        assert api("POST", "/v1/log/blocks", body=body).status == 400, body
    assert answer(api, 0, 1, "é" * 141).status == 400


def test_the_tree_is_hidden_from_a_caller_not_cleared_for_the_log(module_api):
    api = module_api
    # A summary settled now, with a title of its own, and the feed from just before.
    api.ok("POST", "/v1/log/redo", body={"lo": 62, "hi": 63})
    prompt = due(api)["next"]
    assert (prompt["lo"], prompt["hi"]) == (62, 63)
    cursor = api.ok("GET", "/v1/changes?after=now")["cursor"]
    block = settle(api, 62, 63, "Quokkas of Zanzibar sum up two lines", generation=prompt["generation"])
    ref = f"block:62-63:{prompt['generation']}"
    edges = {link["edge_id"] for link in block["links"] if link["rel"] == "summarizes"}
    assert len(edges) == 2
    feed = api.ok("GET", f"/v1/changes?after={cursor}&limit=200", token="agents")["changes"]
    assert {c["node"]["id"] for c in feed if "node" in c} == {block["id"]}
    assert {c["edge"]["id"] for c in feed if "edge" in c} == edges
    reads = ("/v1/search?q=kind:block%20quokkas", "/v1/recent?kind=block", "/v1/titles?q=quokkas&kind=block")
    for path in (f"/v1/nodes/{block['id']}", f"/v1/nodes/{ref}", f"/v1/resolve?scheme=block&value={ref[6:]}"):
        assert api.ok("GET", path, token="agents")["id"] == block["id"], path
    for path in reads:
        assert block["id"] in [r["id"] for r in api.ok("GET", path, token="agents")["results"]], path
    for token in ("chatbots", "laptop"):
        for method, path in (("GET", "/v1/log/blocks"), ("POST", "/v1/log/blocks"), ("POST", "/v1/log/redo"),
                             ("POST", "/v1/log/lines")):
            refused = api(method, path, token=token, body={} if method == "POST" else None)
            assert (refused.status, refused.json()) == (404, {"error": "no memory log within your clearance"}), path
        for path in (f"/v1/nodes/{block['id']}", f"/v1/nodes/{ref}", f"/v1/resolve?scheme=block&value={ref[6:]}"):
            assert api(path=path, method="GET", token=token).status == 404, (token, path)
        for path in reads:
            assert api.ok("GET", path, token=token)["results"] == [], (token, path)
        assert api.ok("GET", f"/v1/changes?after={cursor}&limit=200", token=token)["changes"] == [], token
        # A block: identifier is refused alike, taken or not, to every writer.
        for value in (ref[6:], "1000-1001:0"):
            refused = api("POST", "/v1/nodes", token=token, body={
                "kind": "note", "title": "Claims a block", "identifiers": [{"scheme": "block", "value": value}]})
            assert (refused.status, refused.json()["error"]) == (400, "block: identifiers are assigned by brain, not written")
    with brain_server.connect(api.config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, api.config, brain_server.SYSTEM_ACTOR, ["prv", "own", "roam"], "owner", "t")
        cur.execute("SELECT count(*) AS n FROM log_block")
        assert cur.fetchone()["n"] == 0
        brain_server.set_context(cur, api.config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "t")
        cur.execute("SELECT count(*) AS n FROM log_block")
        assert cur.fetchone()["n"] == 63
    # The blocks above it, dropped by the redo, settled again for the tests that follow.
    assert settle_all(api) == [(4, 60), (8, 56), (16, 48), (32, 32), (64, 0)]


def test_a_read_only_token_reads_what_is_due_and_writes_nothing(module_api):
    api = module_api
    assert api.ok("GET", "/v1/log/blocks", token="reader")["lines"] == 64
    for path in ("/v1/log/blocks", "/v1/log/redo", "/v1/log/lines"):
        assert api("POST", path, token="reader", body={"lo": 0, "hi": 1, "text": "x"}).status == 403, path
    for token in ("tasks", "notes", "projector", "reviews"):
        assert api("GET", "/v1/log/blocks", token=token).status == 403, token


def test_generic_routes_neither_write_nor_link_from_a_block(module_api):
    api = module_api
    block = api.ok("GET", "/v1/nodes/block:0-1:0")
    ref = f"/v1/nodes/{block['id']}"
    assert api("POST", "/v1/nodes", body={"kind": "block", "title": "a block by the back door"}).status == 400
    mcp = api.ok("POST", "/mcp", token="agents", body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "brain_add", "arguments": {"kind": "block", "title": "a block by MCP"}}})
    assert mcp["result"]["isError"] and "POST /v1/log/blocks" in mcp["result"]["content"][0]["text"]
    for change in ({"title": "changed"}, {"set_props": {"lo": 2}}, {"remove_tags": ["log"]}, {"tags": []},
                   {"deleted": True}, {"trust": "external"}, {"kind": "note"}):
        refused = api("PATCH", ref, body=change)
        assert refused.status == 403 and "summary of the memory log never changes" in refused.json()["error"], change
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Would become a block"})
    assert api("PATCH", f"/v1/nodes/{note['id']}", body={"kind": "block"}).status == 403
    out = api.ok("POST", "/v1/tag", body={"query": "kind:block", "add": ["x"]})
    assert out["matched"] == out["refused"] > 0 and out["changed"] == 0
    # No edge from a block, none retracted, and no summarizes edge to the log from elsewhere.
    [edge] = [link for link in block["links"] if link["rel"] == "summarizes"][:1]
    assert api("POST", f"/v1/edges/{edge['edge_id']}/retract").status == 403
    assert api("POST", "/v1/edges", body={"src": block["id"], "type": "about", "dst": note["id"]}).status == 403
    for dst in (block["id"], "line:5"):
        refused = api("POST", "/v1/edges", body={"src": note["id"], "type": "summarizes", "dst": dst})
        assert (refused.status, refused.json()["error"]) == (403, brain_server.SUMMARIES_ARE_COMPRESSED), dst
        assert api("POST", "/v1/nodes", body={"kind": "summary", "title": "Summarizes the log",
                                              "links": [{"type": "summarizes", "to": dst}]}).status == 403
    assert api("POST", "/v1/nodes", body={"kind": "note", "title": "Linked from a block",
                                          "links": [{"type": "about", "from": block["id"]}]}).status == 403
    card = api.ok("POST", "/v1/nodes", body={"kind": "flashcard", "title": "A card",
                                             "props": {"front": "f", "back": "b"}})
    assert api("POST", f"/v1/decks/{block['id']}/cards", body={"cards": [card["id"]]}).status == 403
    # Records may link to a block.
    api.ok("POST", "/v1/edges", body={"src": note["id"], "type": "about", "dst": block["id"]})
    api.ok("POST", "/v1/edges", body={"src": note["id"], "type": "links_to", "dst": "block:0-1:0"})
    shown = api.ok("GET", ref)
    assert (shown["title"], shown["tags"], shown["deleted_at"]) == (block["title"], ["log"], None)
    # Nor through the database: the kind is immutable.
    with brain_server.connect(api.config) as conn, conn.transaction(), conn.cursor() as cur:
        brain_server.set_context(cur, api.config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
        with pytest.raises(psycopg.errors.RaiseException, match="content cannot change"):
            cur.execute("UPDATE node SET title = 'changed' WHERE id = %s", (block["id"],))


def test_brain_compress(module_api, cluster, tmp_path):
    api = module_api
    run = cli(api.url, cluster, tmp_path)
    assert run("compress").stdout == "Nothing to compress.\n"
    assert run("compress", "--count").stdout == "0\n"
    saved = run("remember", "the first line of a new pair")
    assert saved.returncode == 0 and saved.stdout.startswith("Saved as #64.\n") and "Nothing" not in saved.stdout
    saved = run("remember", "-", input="the second line, with `quotes` and $dollars\n")
    lines = saved.stdout.split("\n")
    assert lines[:3] == ["Saved as #65.", "", "Compress memories #64-65 into one line of at most 280 bytes."], lines
    assert "  #65 " in saved.stdout and "the second line, with `quotes` and $dollars" in saved.stdout
    assert lines[-5:] == ["Answer with:", "brain compress 64-65 <<'EOF'", "<your line>", "EOF", ""], lines
    assert run("compress", "--count").stdout == "1\n"
    assert run("compress").stdout == "\n".join(lines[2:])
    for bad in ("64", "64-66", "65-66", "x-y", "64-65:x", ""):
        refused = run("compress", bad, "text")
        assert refused.returncode == 1 and "copy its id from the prompt or the wake" in refused.stderr, bad
    refused = run("compress", "--redo", "")
    assert refused.returncode == 1 and "'' is not a block" in refused.stderr
    done = run("compress", "64-65", input="a pair's summary\n")
    assert (done.returncode, done.stdout, done.stderr) == (0, "Saved #64-65.\n", "")
    assert api.ok("GET", "/v1/nodes/block:64-65:0")["title"] == "a pair's summary"
    # A refusal says why, then what is due, and fails.
    refused = run("compress", "64-65", "another summary")
    assert refused.returncode == 1 and "#64-65 is already settled (HTTP 409)" in refused.stderr
    assert refused.stdout == ""
    run("remember", "a third line")
    run("remember", "a fourth line")
    refused = run("compress", "64-67", "too soon")
    assert refused.returncode == 1 and "not ready" in refused.stderr
    assert refused.stdout.startswith("Compress memories #66-67 ")
    done = run("compress", "--redo", "64-65")
    assert done.returncode == 0 and done.stdout.startswith("Dropped 1 summary from #64-65 up.\n\nCompress memories #64-65")
    assert "brain compress 64-65:1 <<'EOF'" in done.stdout
    assert run("compress", "64-65", "stale answer").returncode == 1
    assert run("compress", "64-65:1", "fresh answer").stdout.startswith("Saved #64-65.\n\nCompress memories #66-67")
    assert run("compress", "--count").stdout == "2\n"
    assert run("compress", "--redo", "64-65:0").returncode == 1
    # Without a terminal and without text, the text comes from stdin: empty here, and refused.
    assert "a line needs text" in run("compress", "66-67").stderr
    assert run("remember", "x", token="chatbots").returncode == 1
    assert "no memory log within your clearance" in run("compress", token="chatbots").stderr


def database_at_014(cluster, service_config, tmp_path, db):
    """A database of its own, migrated up to 014, and its config; 015 is in
    its migrations directory once the test copies it there."""
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    for path in (SRC / "migrations").glob("*.sql"):
        if path.name < "015-":
            shutil.copy(path, tmp_path)
    config = {**service_config, "database": f"host={cluster['sockets']} dbname={db} user=brain",
              "migrations": str(tmp_path)}
    brain_server.migrate(config)
    return config


def test_migration_015_fills_the_rows_of_the_lines_already_written(cluster, service_config, tmp_path):
    config = database_at_014(cluster, service_config, tmp_path, "brain_before_tree")
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
        for pos in range(13):
            cur.execute("INSERT INTO node (kind, title, props, tags, trust, occurred_at)"
                        " VALUES ('line', %s, %s, '{log}', 'agent', now())", (f"old line {pos}", Jsonb({"pos": pos})))
    shutil.copy(SRC / "migrations" / "015-memory-tree.sql", tmp_path)
    brain_server.migrate(config)
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
        cur.execute("SELECT width, lo, generation, live_id FROM log_block ORDER BY width, lo")
        assert [(r["width"], r["lo"], r["generation"], r["live_id"]) for r in cur.fetchall()] == [
            *((2, lo, 0, None) for lo in range(0, 12, 2)), (4, 0, 0, None), (4, 4, 0, None), (4, 8, 0, None),
            (8, 0, 0, None)]
        with pytest.raises(psycopg.errors.CheckViolation):
            cur.execute("INSERT INTO log_block (width, lo) VALUES (4, 2)")


def test_the_migration_refuses_block_identifiers_held_already(cluster, service_config, tmp_path):
    config = database_at_014(cluster, service_config, tmp_path, "brain_block_held")
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
        cur.execute("INSERT INTO node (kind, title, trust) VALUES ('note', 'Holds a block identifier', 'owner')"
                    " RETURNING id")
        cur.execute("INSERT INTO identifier (scheme, value, node_id) VALUES ('block', '0-1:9', %s)",
                    (cur.fetchone()["id"],))
    shutil.copy(SRC / "migrations" / "015-memory-tree.sql", tmp_path)
    with pytest.raises(psycopg.errors.RaiseException, match="block: identifiers"):
        brain_server.migrate(config)
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        cur.execute("SELECT name FROM schema_migrations WHERE name LIKE '015-%'")
        assert cur.fetchall() == []
        # That identifier is what stopped it.
        brain_server.set_context(cur, config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
        cur.execute("DELETE FROM identifier WHERE scheme = 'block'")
    brain_server.migrate(config)
