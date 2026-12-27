"""Schema upgrades on databases with records written before the upgrade."""

import re
import shutil
from datetime import timezone

import brain_format
import brain_location
import brain_server
import psycopg
import pytest
from conftest import HIDING, SRC, request, serving
from psycopg.types.json import Jsonb

SYSTEM = brain_server.SYSTEM_ACTOR
# title, kind, scope, props
OLD = [
    ("M open note", "note", "pub", {}),
    ("M open sub", "note", "pub.Garden", {}),
    ("M reference", "reference", "ref.zotero", {}),
    ("M card", "flashcard", "ref", {"front": "f", "back": "b", "tags": ["anki-tag"]}),
    ("M work memory", "memory", "work.thesis", {}),
    ("M infra memory", "memory", "infra", {}),
    ("M work task", "task", "work", {"state": "todo", "tags": ["Home", "two words", "a:b"]}),
    ("M own task", "task", "self", {"state": "next", "tags": ["errand", "ＥＲＲＡＮＤ"]}),
    ("M own memory", "memory", "self", {}),
    ("M own sub", "note", "self.journal", {}),
    ("M roam note", "note", "self.notes", {"sources": ["a.org"], "tags": ["neuro"]}),
    ("M roam sub", "note", "self.notes.deep", {"sources": ["b.org"]}),
    ("topic", "tag", "pub", {}),
    ("worktopic", "tag", "work", {}),
    ("secret", "tag", "self", {}),
]
# carrier, tag record: whether the tag's name may go on the carrier
TAGGED = [("M work memory", "topic"), ("M work memory", "worktopic"), ("M work memory", "secret"),
          ("M open note", "worktopic"), ("M own memory", "secret"), ("M roam note", "worktopic"),
          ("M roam note", "secret")]
EXPECTED = {
    "M open note": [], "M open sub": ["garden"], "M reference": ["ref", "zotero"], "M card": ["ref"],
    "M work memory": ["prv", "thesis", "topic", "work", "worktopic"], "M infra memory": ["infra", "prv"],
    "M work task": ["a_b", "home", "prv", "two_words", "work"], "M own task": ["errand", "own"],
    "M own memory": ["own", "secret"], "M own sub": ["journal", "own"],
    "M roam note": ["neuro", "roam"], "M roam sub": ["deep", "roam"],
}
# Who saw what before, by the scopes a token was cleared for; and the hiding tags that token gets now.
BEFORE = {
    (): {"M open note", "M open sub", "M reference", "M card"},
    ("prv",): {"M open note", "M open sub", "M reference", "M card", "M work memory", "M infra memory", "M work task"},
    ("prv", "roam"): {"M open note", "M open sub", "M reference", "M card", "M work memory", "M infra memory",
                      "M work task", "M roam note", "M roam sub"},
    ("prv", "own", "roam"): set(EXPECTED),
}


@pytest.fixture(scope="module")
def migrated(cluster, tmp_path_factory):
    cluster["psql"]("CREATE DATABASE brain_old OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db="brain_old")
    before = tmp_path_factory.mktemp("migrations")
    for path in sorted((SRC / "migrations").glob("00[1-5]-*.sql")):
        shutil.copy(path, before)
    config = {"database": f"host={cluster['sockets']} dbname=brain_old user=brain", "hiding": HIDING,
              "migrations": str(before)}
    brain_server.migrate(config)
    with psycopg.connect(config["database"]) as conn, conn.cursor() as cur:
        # As the service of before set its context.
        cur.execute("SELECT set_config('brain.actor', %s, true), set_config('brain.trust', 'owner', true),"
                    " set_config('brain.clearance', '{pub,ref,work,infra,self}', true),"
                    " set_config('brain.session', '', true)", (SYSTEM,))
        ids = {}
        for title, kind, scope, props in OLD:
            cur.execute("INSERT INTO node (kind, title, scope, props) VALUES (%s, %s, %s::ltree, %s) RETURNING id",
                        (kind, title, scope, Jsonb(props)))
            ids[title] = cur.fetchone()[0]
        for carrier, tag in TAGGED:
            cur.execute("INSERT INTO edge (src, dst, type, method) VALUES (%s, %s, 'tagged', 'asserted')", (ids[carrier], ids[tag]))
        # A task that moved from self to work: its old version stays as hidden as it was.
        cur.execute("UPDATE node SET scope = 'work', title = 'M work task' WHERE id = %s", (ids["M work task"],))
        cur.execute("UPDATE node SET scope = 'self', title = 'M moved task' WHERE id = %s", (ids["M work task"],))
        cur.execute("UPDATE node SET scope = 'work', title = 'M work task' WHERE id = %s", (ids["M work task"],))
    # A deployment that does not say own and roam hide a record is not migrated: they would be open.
    with pytest.raises(psycopg.errors.RaiseException, match="hiding setting"):
        brain_server.migrate({**config, "hiding": {"prv": "x"}, "migrations": str(SRC / "migrations")})
    shutil.copy(SRC / "migrations" / "006-tags.sql", before)
    brain_server.migrate(config)
    return config, ids


def rows(config, clearance, sql, params=(), trust="agent"):
    with psycopg.connect(config["database"]) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, SYSTEM, list(clearance), trust, "test")
        cur.execute(sql, params)
        return cur.fetchall()


def test_scopes_and_old_tags_become_tags(migrated):
    config, ids = migrated
    found = dict(rows(config, HIDING, "SELECT title, tags FROM node WHERE title LIKE 'M %%'"))
    assert found == EXPECTED
    props = dict(rows(config, HIDING, "SELECT title, props FROM node WHERE title LIKE 'M %%'"))
    assert props["M work task"] == {"state": "todo"} and props["M roam note"] == {"sources": ["a.org"]}
    assert props["M card"]["tags"] == ["anki-tag"], "a flashcard's Anki tags are not brain's"


def test_nobody_sees_more_than_before(migrated):
    config, ids = migrated
    for clearance, before in BEFORE.items():
        now = {title for title, in rows(config, clearance, "SELECT title FROM node WHERE title LIKE 'M %%'")}
        assert now == before, clearance
    # An old version is as hidden as it was: the task's time in self is the owner's to see.
    versions = "SELECT title, tags FROM revision WHERE node_id = %s ORDER BY revision"
    assert rows(config, HIDING, versions, (ids["M work task"],)) == [
        ("M work task", ["a_b", "home", "prv", "two_words", "work"]),
        ("M moved task", ["a_b", "home", "own", "two_words"])]
    assert [title for title, _ in rows(config, ["prv"], versions, (ids["M work task"],))] == ["M work task"]


def test_tag_records_and_their_edges_are_history(migrated):
    config, ids = migrated
    assert rows(config, HIDING, "SELECT count(*) FROM node WHERE kind = 'tag' AND deleted_at IS NULL") == [(0,)]
    assert rows(config, HIDING, "SELECT count(*) FROM edge WHERE type = 'tagged' AND retracted_at IS NULL") == [(0,)]
    # They are kept, so the kind and the relation are; a database that never had any has neither (test_core).
    assert rows(config, HIDING, "SELECT count(*) FROM kind WHERE name = 'tag'") == [(1,)]


def test_the_rules_hold_on_what_was_migrated(migrated):
    config, ids = migrated
    with pytest.raises(psycopg.errors.RaiseException, match="owner trust"):
        rows(config, ["prv"], "UPDATE node SET tags = '{work}' WHERE id = %s RETURNING id", (ids["M work task"],))
    assert rows(config, ["prv"], "UPDATE node SET tags = tags || '{New}' WHERE id = %s RETURNING tags",
                (ids["M work task"],)) == [(["a_b", "home", "new", "prv", "two_words", "work"],)]
    assert rows(config, ["prv"], "UPDATE node SET tags = '{}' WHERE id = %s RETURNING id", (ids["M own task"],)) == []
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        rows(config, ["prv"], "UPDATE node SET tags = '{own}' WHERE id = %s RETURNING id", (ids["M open note"],),
             trust="owner")


def test_own_and_roam_fold_into_prv(migrated):
    """Migration 007, on what the tests above left: this one runs last."""
    config, ids = migrated
    titles = "SELECT title, tags FROM node WHERE title LIKE 'M %%'"
    before = dict(rows(config, HIDING, titles))
    revisions = dict(rows(config, HIDING, "SELECT title, revision FROM node WHERE title LIKE 'M %%'"))
    after = {**config, "migrations": str(SRC / "migrations")}
    # Without prv to hide them, they would be open.
    with pytest.raises(psycopg.errors.RaiseException, match="hiding setting"):
        brain_server.migrate({**after, "hiding": {"own": "x"}})
    after["hiding"] = {"prv": HIDING["prv"]}
    brain_server.migrate(after)
    folded = {title: sorted({*tags, "prv"} - {"own", "roam"}) if {"own", "roam"} & {*tags} else tags
              for title, tags in before.items()}
    assert dict(rows(after, ["prv"], titles)) == folded
    assert folded["M own task"] == ["errand", "prv"] and folded["M roam sub"] == ["deep", "prv"]
    # Whoever is cleared for nothing sees what they saw.
    assert {title for title, _ in rows(after, [], titles)} == BEFORE[()]
    # The change is a revision of its own, in the feed; a record with neither tag is as it was.
    now = dict(rows(after, ["prv"], "SELECT title, revision FROM node WHERE title LIKE 'M %%'"))
    assert now["M own task"] == revisions["M own task"] + 1 and now["M work task"] == revisions["M work task"]
    feed = "SELECT count(*) FROM change WHERE node_id = %s AND revision = %s"
    assert rows(after, ["prv"], feed, (ids["M own task"], now["M own task"])) == [(1,)]


def test_reserving_date_list_exhaustion_does_not_trust_legacy_props(cluster, tmp_path):
    cluster["psql"]("CREATE DATABASE brain_before_exhaustion OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm",
                    db="brain_before_exhaustion")
    for path in (SRC / "migrations").glob("00[1-9]-*.sql"):
        shutil.copy(path, tmp_path)
    config = {"database": f"host={cluster['sockets']} dbname=brain_before_exhaustion user=brain", "hiding": HIDING}
    brain_server.migrate({**config, "migrations": str(tmp_path)})
    key, final, stamp = "date_list_exhausted_through", "2027-01-09", "2027-02-01T00:00:00Z"
    closed = {"state": "done", "recur": f"dates:{final}", "scheduled": final, "closed": stamp, "last_done": stamp}
    with psycopg.connect(config["database"]) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, SYSTEM, list(HIDING), "owner", "test")
        for title, kind, props in [("coincident stamps", "task", closed),
                                   ("colliding extra", "task", {**closed, key: final}),
                                   ("deleted task", "task", {**closed, key: final}),
                                   ("not a task", "note", {key: "user's own value"})]:
            cur.execute("INSERT INTO node (title, kind, tags, props) VALUES (%s, %s, '{prv}', %s)",
                        (title, kind, Jsonb(props)))
        cur.execute("UPDATE node SET deleted_at = now() WHERE title = 'deleted task'")
    brain_server.migrate({**config, "migrations": str(SRC / "migrations")})
    titles = ["coincident stamps", "colliding extra", "deleted task", "not a task"]
    assert dict(rows(config, HIDING, "SELECT title, props FROM node WHERE title = ANY(%s)", (titles,))) == {
        "coincident stamps": closed, "colliding extra": closed, "deleted task": closed,
        "not a task": {key: "user's own value"},
    }


def test_time_ids_backfill_in_creation_order_and_keep_aliases(cluster, tmp_path, monkeypatch):
    # The service of now on tables of then, which have no closing records to ask for (020).
    monkeypatch.setattr(brain_server, "unread_records", lambda cur, caller, ids: {})
    db = "brain_before_time_ids"
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    migrations = SRC / "migrations"
    for path in sorted(migrations.glob("*.sql")):
        if path.name.startswith("012-"):
            break
        shutil.copy(path, tmp_path)
    config = {"database": f"host={cluster['sockets']} dbname={db} user=brain", "hiding": HIDING}
    brain_server.migrate({**config, "migrations": str(tmp_path)})
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, SYSTEM, list(HIDING), "owner", "test")
        # Insert out of creation order, with two creations in the same UTC second
        # and a third in the second that the collision will occupy.
        cur.execute("INSERT INTO node (kind, title, tags, trust) VALUES"
                    " ('task', 'third', '{}', 'owner'), ('task', 'second', '{}', 'owner'),"
                    " ('task', 'first', '{prv}', 'owner'), ('note', 'convert me', '{}', 'agent')")
        cur.execute("UPDATE node SET deleted_at = now() WHERE title = 'third'")
        cur.execute("ALTER TABLE node DISABLE TRIGGER node_write")
        cur.execute("UPDATE node SET created_at = (timestamp '2026-12-01 10:12:07' + CASE title"
                    " WHEN 'third' THEN interval '1 second' WHEN 'second' THEN interval '0.5 seconds'"
                    " ELSE interval '0 seconds' END) AT TIME ZONE 'America/New_York'"
                    " WHERE title IN ('first', 'second', 'third', 'convert me')")
        cur.execute("ALTER TABLE node ENABLE TRIGGER node_write")
        cur.execute("SELECT n.title, n.id, i.value FROM identifier i JOIN node n ON n.id = i.node_id"
                    " WHERE i.scheme = 'task'")
        old = {r["title"]: (r["id"], r["value"]) for r in cur.fetchall()}

    shutil.copy(migrations / "012-task-time-ids.sql", tmp_path)
    brain_server.migrate({**config, "migrations": str(tmp_path)})
    owner = brain_server.Caller("owner", SYSTEM, list(HIDING), "owner")
    agent = brain_server.Caller("agent", SYSTEM, [], "agent")
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, SYSTEM, owner.clearance, owner.trust, "test")
        cur.execute("SELECT to_regclass('task_number') AS seq")
        assert cur.fetchone()["seq"] is None
        for title, second in [("first", "07"), ("second", "08"), ("third", "09")]:
            nid, alias = old[title]
            expected = "20261201-1512" + second
            node = brain_server.show(cur, owner, {}, {}, f"task:{alias}")
            assert (node["id"], node["number"]) == (nid, expected)
            assert node["identifiers"] == [{"scheme": "task", "value": expected, "content_hash": None}]
            assert f"task:{expected}" in brain_format.node(node)
            assert brain_server.resolve(cur, owner, {"scheme": ["task"], "value": [alias]}, {}) == {"id": str(nid)}
            assert brain_server.find_task_token_ref(cur, f"task:{alias}") == str(nid)

        # Text naming only the old number still creates an edge. Searches
        # by either spelling return the canonical one, never the number.
        nid, alias = old["second"]
        note = brain_server.add_node(cur, owner, {}, {"kind": "note", "title": "Old task link",
                                                       "body": f"[errand](task:{alias})"})
        link, = note["links"]
        assert (link["id"], link["number"]) == (nid, "20261201-151208")
        for value in (alias, link["number"]):
            hit, = brain_server.search(cur, owner, {"q": [f"task:{value}"]}, {})["results"]
            assert (hit["id"], hit["number"]) == (nid, link["number"])
        fresh = brain_server.create_task(cur, owner, {}, {"title": "New after migration"})
        assert fresh["number"] == fresh["created_at"].astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S")

    # Conversion uses the original creation time, not the time of the
    # update, and skips occupied seconds even when RLS hides their owners.
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, SYSTEM, agent.clearance, agent.trust, "test")
        cur.execute("SET LOCAL TIME ZONE 'America/Los_Angeles'")
        cur.execute("UPDATE node SET kind = 'task' WHERE title = 'convert me' RETURNING id")
        converted = brain_server.fetch_task(cur, cur.fetchone()["id"])
        assert converted["number"] == "20261201-151210"



ADDRESSES = ("HTTPS://Me@Old.Example:443/Page?To=A@b:443#c", "http://Old.example:80", "http://Old.example:443/x",
             "https://Old.example:/a", "https://old.example/plain", "https://[2001:DB8::1]:443/", "mailto:Me@Old.example",
             "https://Bare.example", "https://Bare.example?A=/b", "http://Bare.example:80#c")


def test_a_deployment_on_change_clearance_upgrades_to_time_ids(cluster, service_config, tmp_path):
    """The deployed database's path: 001-010 and 011-change-clearance, its
    tasks numbered by the sequence of 003, then the service started on the
    full set. Only 012 and later apply, and the numbers stay usable as aliases."""
    db = "brain_deployed"
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    migrations = SRC / "migrations"
    for path in migrations.glob("*.sql"):
        if path.name < "011-":
            shutil.copy(path, tmp_path)
    config = {**service_config, "database": f"host={cluster['sockets']} dbname={db} user=brain",
              "migrations": str(tmp_path)}
    brain_server.migrate(config)
    numbered = "SELECT n.title, i.value FROM identifier i JOIN node n ON n.id = i.node_id WHERE i.scheme = 'task'"
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, SYSTEM, list(HIDING), "owner", "test")
        cur.execute("INSERT INTO node (kind, title, tags, trust) VALUES ('task', 'open task', '{}', 'owner'),"
                    " ('task', 'hidden task', '{prv}', 'owner'), ('note', 'old note', '{}', 'owner') RETURNING id")
        open_id, hidden_id, note_id = (r["id"] for r in cur.fetchall())
        # A link written before 011: its feed event has no endpoint tags.
        cur.execute("INSERT INTO edge (src, dst, type, method) VALUES (%s, %s, 'links_to', 'asserted')",
                    (note_id, hidden_id))
        # Addresses in other spellings; the last two would get one name, and the first writer's has it.
        cur.executemany("INSERT INTO identifier (scheme, value, node_id) VALUES ('url', %s, %s)",
                        [(value, note_id) for value in ADDRESSES] + [("https://Twice.example/", note_id)])
        conn.commit()
        brain_server.set_context(cur, config, SYSTEM, list(HIDING), "owner", "test")
        cur.execute("INSERT INTO identifier (scheme, value, node_id) VALUES ('url', 'https://TWICE.example/', %s)", (open_id,))
    shutil.copy(migrations / "011-change-clearance.sql", tmp_path)
    brain_server.migrate(config)
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, SYSTEM, list(HIDING), "owner", "test")
        cur.execute("INSERT INTO node (kind, title, tags, trust) VALUES ('task', 'later task', '{}', 'owner')")
        cur.execute(numbered)
        aliases = {r["title"]: r["value"] for r in cur.fetchall()}
        cur.execute("SELECT name FROM schema_migrations ORDER BY name")
        before = [r["name"] for r in cur.fetchall()]
    assert set(aliases) == {"open task", "hidden task", "later task"}
    assert all(value.isdigit() for value in aliases.values())
    assert before[-1] == "011-change-clearance.sql" and len(before) == 11

    # As brain_server.main() starts: migrate the full set, then serve.
    config["migrations"] = str(migrations)
    brain_server.migrate(config)
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        cur.execute("SELECT name FROM schema_migrations ORDER BY name")
        assert [r["name"] for r in cur.fetchall()] == before + ["012-task-time-ids.sql", "013-memory-log.sql",
                                                                  "014-card-reviews.sql", "015-memory-tree.sql",
                                                                  "016-retry-keys.sql", "017-embeddings.sql",
                                                                  "018-html-pages.sql", "019-task-waits.sql",
                                                                  "020-catching-up.sql", "021-log-block-clearance.sql",
                                                                  "022-search-names.sql", "023-wait-rule-after-all.sql",
                                                                  "024-held-files.sql", "025-artifacts.sql", "026-pool-links.sql"]
        brain_server.set_context(cur, config, SYSTEM, list(HIDING), "owner", "test")
        cur.execute("SELECT value, node_id FROM identifier WHERE scheme = 'url'")
        held = {r["value"]: r["node_id"] for r in cur.fetchall()}
        assert {*ADDRESSES, *map(brain_location.one_spelling, ADDRESSES)} <= held.keys()
        assert "https://Me@old.example/Page?To=A@b:443#c" in held and "http://old.example:443/x" in held
        assert {"https://bare.example/", "https://bare.example/?A=/b", "http://bare.example/#c"} <= held.keys()
        assert held["https://twice.example/"] == note_id and held["https://TWICE.example/"] == open_id
        cur.execute("SELECT to_regclass('task_number') AS seq")
        assert cur.fetchone()["seq"] is None
    with brain_server.make_server(config) as server, serving(server) as url:
        def ok(method, path, token="owner", **kwargs):
            response = request(url, method, path, token=token, **kwargs)
            assert 200 <= response.status < 300, (response.status, response.body)
            return response.json()

        assert request(url, "GET", "/v1/health", token=None).status == 200
        numbers = {}
        for title, alias in aliases.items():
            task = ok("GET", f"/v1/nodes/task:{alias}")
            assert task["title"] == title and re.fullmatch(r"[0-9]{8}-[0-9]{6}", task["number"])
            assert [i["value"] for i in task["identifiers"] if i["scheme"] == "task"] == [task["number"]]
            assert ok("GET", f"/v1/nodes/task:{task['number']}")["id"] == task["id"]
            numbers[title] = task["number"]
        assert len(set(numbers.values())) == 3
        # Backfilled in creation order, from the creation second on.
        assert numbers["open task"] < numbers["hidden task"] < numbers["later task"]

        # The hidden task stays hidden by either spelling.
        for ref in (aliases["hidden task"], numbers["hidden task"]):
            assert request(url, "GET", f"/v1/nodes/task:{ref}", token="laptop").status == 404
        # An old number still links, and a write through it works.
        note = ok("POST", "/v1/nodes", body={"kind": "note", "title": "New note",
                                             "body": f"[later](task:{aliases['later task']})"})
        link, = note["links"]
        assert (link["title"], link["number"]) == ("later task", numbers["later task"])
        changed = ok("PATCH", f"/v1/tasks/task:{aliases['open task']}", body={"state": "next"})
        assert changed["number"] == numbers["open task"] and changed["props"]["state"] == "next"
        hit, = ok("GET", "/v1/search?q=task:" + aliases["open task"])["results"]
        assert hit["number"] == numbers["open task"]

        fresh = ok("POST", "/v1/tasks", body={"title": "New after upgrade"})
        assert re.fullmatch(r"[0-9]{8}-[0-9]{6}", fresh["number"]) and fresh["number"] > numbers["later task"]
        batch = ok("POST", "/v1/tasks/batch", body={"operations": [
            {"op": "add", "title": "Batched", "client_id": "deployed-batch"},
            {"op": "done", "ref": f"task:{aliases['later task']}"}]})
        added, done = batch["results"]
        assert re.fullmatch(r"[0-9]{8}-[0-9]{6}", added["number"]) and done["number"] == numbers["later task"]

    # The pre-011 link event keeps the clearance 011 gave it: only readers
    # cleared for every hiding tag see it.
    edge_changes = "SELECT c.seq FROM change c JOIN edge e ON c.edge_id = e.id WHERE e.src = %s AND e.dst = %s"
    assert len(rows(config, HIDING, edge_changes, (note_id, hidden_id))) == 1
    assert rows(config, ["prv"], edge_changes, (note_id, hidden_id)) == []
