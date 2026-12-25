"""A second reading of the repairs to the search (0.26.0): first what they
left open, then what a repair must not break, then the migration."""

import json
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from urllib.parse import urlencode

import psycopg
import pytest

import brain_format
import brain_query
import brain_server
from conftest import HIDING, SRC
from test_meaning import add, ids, search
from test_notes import mcp
from test_search_faults import dry, meaning, word  # noqa: F401  (meaning is a fixture)


def by_words(api, q, **params):
    """The records that hold all the words: not those that stand in when there are none."""
    return ids(search(api, q, by="words", **params), "words")


def status(api, q, path="/v1/search"):
    return api("GET", f"{path}?" + urlencode({"q": q})).status


def in_title(api, q):
    return [row["id"] for row in api.ok("GET", "/v1/titles?" + urlencode({"q": q}))["results"]]


# === Faults =================================================================

# --- words that say nothing (finds 4 and 5) ---------------------------------

def test_or_not_at_all_does_not_find_everything(module_api):
    """A question that ends in "or not at all" is answered with every record of the store, marked as holding the words."""
    api, w = module_api, word()
    wanted, unrelated = add(api, f"{w} upgrade is worth it"), add(api, "Flour")
    found = by_words(api, f"is the {w} upgrade worth it or not at all", limit=200)
    assert (wanted in found, unrelated in found) == (True, False)


def test_or_not_at_all_does_not_tag_everything(module_api):
    """`brain tag +x -- disk or not to be` tags every record the caller may change; before the repairs it tagged one."""
    api, w = module_api, word()
    add(api, f"{w} disk")
    assert dry(api, f"{w} or not to be") == 1


@pytest.mark.parametrize("bracket", ["(this or that)", "-(not to be)"])
def test_a_bracket_of_words_that_say_nothing_excludes_nothing(module_api, bracket):
    """"backup (this or that)" finds nothing at all, though full text passes over "this" and "that"."""
    api, w = module_api, word()
    nid = add(api, f"{w} backup")
    assert by_words(api, f"{w} {bracket}") == [nid]


# --- a second reading by PostgreSQL that is still there (finds 1 and 2) ------

@pytest.mark.parametrize("excluded", ["10:30", "std::vector", "https://example.org/a", "localhost:8080"])
def test_an_exclusion_with_a_colon_does_not_demand_the_rest(module_api, excluded):
    """A user excludes an address or a time, and gets only records that hold the second half of it."""
    api, w = module_api, word()
    wanted = add(api, f"{w} plain")
    add(api, f"{w} {excluded}")
    assert by_words(api, f"{w} -{excluded}") == [wanted]


@pytest.mark.parametrize("address", ["https://example.org/moss", "example.org:8080"])
def test_an_address_finds_the_record_that_holds_it(module_api, address):
    """A user pastes a web address into the search by words and is told that nothing holds it. Not new with the repairs."""
    api, w = module_api, word()
    nid = add(api, w, f"See {address} for more.")
    assert by_words(api, f"{w} {address}") == [nid]


def test_a_phrase_after_a_colon_stays_a_phrase(module_api):
    """`title:"growth cone"`, as other search programs have it, found the phrase before the repairs."""
    api, w = module_api, word()
    phrase = add(api, f"{w} title: the growth cone")
    add(api, f"{w} title: growth of the cone")
    assert by_words(api, f'{w} title:"growth cone"') == [phrase]


def test_an_excluded_phrase_after_a_colon_excludes_the_phrase(module_api):
    """`brain tag 'moss -title:"growth cone"'` marked records it was told to leave out."""
    api, w = module_api, word()
    add(api, f"{w} title: the growth cone")
    apart, other = add(api, f"{w} title: growth of the cone"), add(api, f"{w} cone")
    assert set(by_words(api, f'{w} -title:"growth cone"')) == {apart, other}
    assert dry(api, f'{w} -title:"growth cone"') == 2


# --- the limit of a query (find 10) -----------------------------------------

def test_a_long_list_of_ors_is_refused_and_not_read_as_ands(module_api):
    """A program asks for any of 700 names; the query is too long, and brain drops every "or" and says "nothing found"."""
    api, w = module_api, word()
    add(api, f"{w} one")
    query = " or ".join([w, *(f"n{i:03}" for i in range(530))])
    assert len(query) > brain_query.QUERY_CHARS > len(query.replace(" or ", " "))
    answer = api("GET", "/v1/search?" + urlencode({"q": query, "by": "words"}))
    assert answer.status == 400, answer.json()


# --- names in other words (finds 8 and 9) -----------------------------------

@pytest.mark.parametrize("asked", ["cafe\u0301", "caf\u00e9"], ids=["the same letters", "typed normally"])
def test_the_title_finder_finds_a_title_whose_accents_are_typed_apart(module_api, asked):
    """A note named after a Mac's file cannot be found by its title any more, not even by the very same letters."""
    api, w = module_api, word()
    nid = add(api, f"{w} cafe\u0301")
    assert in_title(api, f"{w} {asked}") == [nid]
    exactly = api.ok("GET", "/v1/titles?" + urlencode({"title": f"{w} {asked}"}))["results"]
    assert [row["id"] for row in exactly] == [nid]


def test_a_memory_whose_accents_are_typed_apart_is_a_near_duplicate(module_api):
    """The check for close duplicates takes the same sentence for another one. By reading, the hunter said so too."""
    api, w = module_api, word()
    title = f"Zoé préfère le café crème à Orléans {w}"
    first = api("POST", "/v1/nodes", body={"kind": "memory", "title": title})
    again = api("POST", "/v1/nodes", body={"kind": "memory", "title": unicodedata.normalize("NFD", title)})
    assert (first.status, again.status) == (200, 409)


# --- authors (migration 022) ------------------------------------------------

def test_the_last_of_many_authors_is_found(module_api):
    """Only 20,000 characters of the authors are read, and doi.org's other fields use most of them up."""
    api, w = module_api, word()
    people = [{"given": f"Ana{i}", "family": f"Fern{i}", "sequence": "additional",
               "affiliation": [{"name": "Institute of Lichen Studies, Example Town"}]} for i in range(400)]
    paper = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": f"On {w}", "props": {
        "type": "article-journal", "author": people}})["id"]
    assert by_words(api, f"{w} fern1") == [paper]
    assert by_words(api, f"{w} fern399") == [paper]


def test_only_an_authors_names_are_words_of_a_reference(module_api):
    """The authors as doi.org gives them say "sequence": "first" too: a search for "first" finds every paper."""
    api, w = module_api, word()
    paper = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": f"On {w}", "props": {
        "type": "article-journal", "author": [
            {"given": "Ana", "family": "Fern", "sequence": "first", "affiliation": []},
            {"given": "Bo", "family": "Moss", "sequence": "additional", "authenticated-orcid": False,
             "ORCID": "https://orcid.org/0000-0000-0000-0000", "affiliation": [{"name": "Lichen Institute"}]}]}})["id"]
    assert by_words(api, f"{w} fern moss") == [paper]
    assert [q for q in ("first", "additional", "false") if by_words(api, f"{w} {q}")] == []


# --- time (find 10 again, by another door) -----------------------------------

MARKS = "\u0315\u0300"  # two marks in the wrong order: to put n of them right takes n * n steps


def test_a_heap_of_accents_in_a_text_does_not_hold_the_other_writers(module_api):
    """One note of 100,000 characters keeps the database at work for half a minute, past its own limit of 30 seconds
    where the machine is busy, and nobody else can write meanwhile."""
    heap = {"kind": "note", "title": word(), "body": "a" + MARKS * 49_999}
    writing = threading.Thread(target=module_api, args=("POST", "/v1/nodes"), kwargs={"body": heap})
    writing.start()
    time.sleep(1)
    began = time.monotonic()
    other = module_api("POST", "/v1/nodes", body={"kind": "note", "title": word()})
    waited = time.monotonic() - began
    writing.join()
    assert (other.status, waited < 5) == (200, True), f"{other.status} after {waited:.0f} s"


@pytest.mark.parametrize("fields", [{"body": "a" + MARKS * 200}, {"title": "a" + MARKS * 200},
                                    {"set_props": {"author": [{"family": "a" + MARKS * 200}]}},
                                    {"body": "\u0f40" + "\u0f73" * 150}])  # one letter that is two accents
def test_a_heap_of_accents_is_refused_before_it_is_written(module_api, monkeypatch, fields):
    """An edit is looked at whole only after the write, which would be too late."""
    note = add(module_api, word())
    monkeypatch.setattr(brain_server, "check_content", None)
    refused = module_api("PATCH", f"/v1/nodes/{note}", body=fields)
    assert refused.status == 400 and "accents in a row" in refused.json()["error"]


def test_a_heap_of_accents_in_a_new_memory_is_refused_before_it_is_compared(module_api, monkeypatch):
    monkeypatch.setattr(brain_server, "similar_memories", None)
    refused = module_api("POST", "/v1/nodes", body={"kind": "memory", "title": "a" + MARKS * 200})
    assert refused.status == 400 and "accents in a row" in refused.json()["error"]


def test_a_record_that_held_a_heap_before_can_still_be_changed(module_api, monkeypatch):
    with monkeypatch.context() as before:
        before.setattr(brain_server, "check_marks", lambda fields: None)
        note = add(module_api, word(), body="a" + MARKS * 200)
    for fields in ({"add_tags": ["old"]}, {"deleted": True}):
        module_api.ok("PATCH", f"/v1/nodes/{note}", body=fields)


def test_ordinary_accents_are_kept(module_api):
    """Vietnamese typed apart, Hebrew with points, and a word that is played with."""
    for text in (unicodedata.normalize("NFD", "Tiếng Việt " * 500), "בְּרֵאשִׁית " * 500, "Z" + MARKS * 30 + "algo"):
        module_api.ok("POST", "/v1/nodes", body={"kind": "note", "title": word(), "body": text})


# === Guards =================================================================

@pytest.mark.parametrize("query,finds", [
    ('W "growth cone"', "phrase"), ('W -"growth cone"', "apart other"), ("W growth cone", "phrase apart"),
    ("W -growth", "other"), ("W not growth", "other"), ("W (growth or tea)", "phrase apart other"),
    ("W -(growth or tea)", ""), ("W - growth", "phrase apart"), ("W “growth cone”", "phrase"),
    ("W tag:T", "other"), ("W -tag:T", "phrase apart"), ('W not (tag:T or "growth cone")', "apart"),
    ("W the growth", "phrase apart"), ("W -the growth", "phrase apart"), ("W growth or the", "phrase apart"),
    ("W not not growth", "phrase apart"), ("W growth or W tea", "phrase apart other"),
    ("W (growth -cone or tea)", "other"), ("W not -growth", "phrase apart"), ("W R&D growth", ""),
])
def test_what_a_query_finds(module_api, query, finds):
    """The language as docs/API.md §4 has it, on three records."""
    api, w, t = module_api, word(), word()
    made = {"phrase": add(api, f"{w} the growth cone"), "apart": add(api, f"{w} growth of the cone"),
            "other": add(api, f"{w} tea", tags=[t])}
    asked = query.replace("W", w).replace("T", t)
    assert set(by_words(api, asked)) == {made[name] for name in finds.split()}
    assert dry(api, asked) == len(finds.split())


@pytest.mark.parametrize("held,asked", [
    ("Σωκράτης", "ΣΩΚΡΆΤΗς"), ("обучение", "ОБУЧЕНИЕ"), ("東京", "東京"), ("\u0958िला", "क\u093cिला"),
    ("Zürich", "zu\u0308rich"), ("e\u0301te\u0301", "ÉTÉ"), ("שלום", "שלום"),
])
def test_words_of_other_scripts(module_api, held, asked):
    api, w = module_api, word()
    nid = add(api, f"{w} {held}")
    assert by_words(api, f"{w} {asked}") == [nid]
    other = add(api, f"{w} x")
    assert by_words(api, f"{w} -{asked}") == [other]


def test_a_query_of_nothing_finds_everything_and_an_empty_one_is_refused(module_api):
    nid = add(module_api, word())
    assert nid in by_words(module_api, "the", limit=200)
    assert [status(module_api, q) for q in ("", " ", "()", "a" * 4001, "(" * 51 + "a" + ")" * 51)] == [400] * 5
    assert [status(module_api, q) for q in ("a" * 4000, "(" * 50 + "a" + ")" * 50, "a or " * 799 + "a")] == [200] * 3


def test_a_change_of_the_authors_changes_what_is_found_and_the_history_stays(module_api):
    api, w = module_api, word()
    made = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "On moss", "tags": ["prv"], "props": {
        "type": "book", "author": [{"family": w}]}})
    assert by_words(api, w) == [made["id"]] and by_words(api, w, token="laptop") == []
    api.ok("PATCH", f"/v1/nodes/{made['id']}", body={"props": {"type": "book", "author": [{"family": "Other"}]}})
    assert by_words(api, w) == []
    # Only a reference is found by the field.
    add(api, "Not a paper", props={"author": [{"family": w}]})
    assert by_words(api, w) == []


def test_a_heap_of_accents_in_a_query_costs_little(module_api):
    """Python puts accents in order quickly (3.14.10): a long query is refused at once."""
    began = time.monotonic()
    mcp(module_api, "brain_search", query="a" + MARKS * 80_000)
    assert time.monotonic() - began < 5


def test_a_kind_under_a_not_still_asks_for_none(module_api):
    api, w = module_api, word()
    api.ok("POST", "/v1/log/lines", body={"text": f"{w} said in passing"})
    note = add(api, f"{w} note")
    assert by_words(api, f"{w} -kind:task -kind:message") == [note]
    assert len(by_words(api, f"{w} kind:line")) == 1 and len(by_words(api, f"{w} not not kind:line")) == 1


def test_like_says_why_there_is_nothing():
    said, = brain_format.like_lines({"embedded": False, "results": []})
    assert "within about a minute" not in said and "no model" in said


# --- the migration itself ---------------------------------------------------

def old_database(cluster, tmp_path, db, records):
    """A database as 021 left it, with RECORDS records, and the settings of the service that starts on it."""
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir(), after.mkdir()
    for path in (SRC / "migrations").glob("*.sql"):
        for folder, last in ((before, "022"), (after, "023")):
            if path.name < last:
                shutil.copy(path, folder)
    config = {"database": f"host={cluster['sockets']} dbname={db} user=brain", "hiding": HIDING}
    brain_server.migrate({**config, "migrations": str(before)})
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
        cur.execute("INSERT INTO node (kind, title, body, tags, props) SELECT"
                    " (ARRAY['note', 'reference', 'task', 'message'])[g %% 4 + 1], 'café ' || g,"
                    " (SELECT string_agg(md5((g * 1000 + k)::text), ' ') FROM generate_series(1, 150) k),"
                    " CASE WHEN g %% 3 = 0 THEN '{prv}'::text[] ELSE '{open}' END,"
                    " jsonb_build_object('author', jsonb_build_array(jsonb_build_object('family', 'Fern' || g)))"
                    " FROM generate_series(1, %s) g", (records,))
        cur.execute("UPDATE node SET title = title || ' again' WHERE kind = 'note'")
        cur.execute("UPDATE node SET deleted_at = now() WHERE title LIKE '%%7'")
        cur.execute("INSERT INTO embedding (node_id, model, part, vec) SELECT id, 'm', 0, '[1,2]' FROM node")
        cur.execute("INSERT INTO edge (src, dst, type, method) SELECT id, id, 'links_to', 'manual' FROM node")
    return {**config, "migrations": str(after)}


def everything(cluster, db, searches=False):
    """Every row of every table, and every definition in the database, but the search column of node."""
    with psycopg.connect(host=str(cluster["sockets"]), user="postgres", dbname=db) as conn:
        def rows(sql):
            return conn.execute(sql).fetchall()
        out = {}
        for table, in rows("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"):
            columns = [name for name, in rows(f"SELECT attname FROM pg_attribute WHERE attrelid = '{table}'::regclass"
                                              " AND attnum > 0 AND NOT attisdropped")]
            if table == "node" and not searches:
                columns.remove("search")
            if table == "schema_migrations":
                columns = ["name"]
            out[table] = rows(f"SELECT count(*), md5(string_agg(t, '|' ORDER BY t)) FROM"
                              f" (SELECT ROW({', '.join(columns)})::text AS t FROM {table}) x")
        out["policies"] = rows("SELECT polrelid::regclass::text, polname, polcmd, pg_get_expr(polqual, polrelid),"
                               " pg_get_expr(polwithcheck, polrelid) FROM pg_policy ORDER BY 1, 2")
        out["tables"] = rows("SELECT relname, relowner, relacl::text, relrowsecurity, relforcerowsecurity FROM pg_class"
                             " WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'v', 'i', 'S') ORDER BY 1")
        out["triggers"] = rows("SELECT tgrelid::regclass::text, pg_get_triggerdef(oid), tgenabled FROM pg_trigger"
                               " WHERE NOT tgisinternal ORDER BY 1, 2")
        out["indexes"] = rows("SELECT pg_get_indexdef(indexrelid), indisvalid FROM pg_index ORDER BY 1")
        out["constraints"] = rows("SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated"
                                  " FROM pg_constraint WHERE conrelid <> 0 ORDER BY 1, 2")
        out["defaults"] = rows("SELECT adrelid::regclass::text, adnum, pg_get_expr(adbin, adrelid) FROM pg_attrdef"
                               " WHERE pg_get_expr(adbin, adrelid) NOT LIKE '%%to_tsvector%%' ORDER BY 1, 2")
        return out


def test_the_migration_changes_the_search_and_nothing_else(cluster, tmp_path):
    """No revision, no change in the feed, no lost vector, and every policy, trigger and index as it was, but for the
    one over the titles of memories. It runs again on a database that had it from 0.26.0 under another name."""
    config = old_database(cluster, tmp_path, "brain_022_all", 400)
    before = everything(cluster, "brain_022_all")
    brain_server.migrate(config)
    after = everything(cluster, "brain_022_all")
    assert before.pop("schema_migrations") != after.pop("schema_migrations")
    changed = {definition for definition, _ in {*before.pop("indexes")} ^ {*after["indexes"]}}
    assert len(changed) == 2 and all("node_memory_title_trgm" in definition for definition in changed)
    indexes = after.pop("indexes")
    assert after == before
    cluster["psql"]("UPDATE schema_migrations SET name = '022-search-authors.sql' WHERE name LIKE '022-%'",
                    db="brain_022_all")
    brain_server.migrate(config)
    again = everything(cluster, "brain_022_all")
    assert again.pop("schema_migrations") and again.pop("indexes") == indexes and again == before


def test_a_migration_that_is_stopped_leaves_all_as_it_was(cluster, tmp_path):
    """The service is killed while 022 rewrites the table: nothing has changed, and the next start does it."""
    db = "brain_022_stopped"
    config = old_database(cluster, tmp_path, db, 3000)
    before = everything(cluster, db, searches=True)
    start = [sys.executable, "-c", "import sys, json; sys.path.insert(0, sys.argv[2]); import brain_server;"
             " brain_server.migrate(json.loads(sys.argv[1]))", json.dumps(config), str(SRC)]
    at_work = ("SELECT pid FROM pg_stat_activity WHERE datname = %s AND query LIKE '%%SET EXPRESSION%%'"
               " AND state = 'active' AND pid IN (SELECT pid FROM pg_locks WHERE mode = 'AccessExclusiveLock' AND granted)")
    with psycopg.connect(host=str(cluster["sockets"]), user="postgres", dbname="postgres", autocommit=True) as conn:
        for how in (signal.SIGTERM, signal.SIGKILL):
            running = subprocess.Popen(start)
            while not conn.execute(at_work, (db,)).fetchone():
                assert running.poll() is None, "it ended before it was seen"
                time.sleep(0.005)
            running.send_signal(how)
            assert running.wait() == -how
            while conn.execute("SELECT 1 FROM pg_stat_activity WHERE datname = %s", (db,)).fetchone():
                time.sleep(0.02)
            assert everything(cluster, db, searches=True) == before
    subprocess.run(start, check=True)
    after = everything(cluster, db)
    assert after.pop("schema_migrations") != before.pop("schema_migrations")
    assert {**before, "node": None, "indexes": None} == {**after, "node": None, "indexes": None}
