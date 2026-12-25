"""Faults that a hunt through the database and the hiding rules found (0.25.0)."""

import urllib.parse

import brain_server
import psycopg
from conftest import HIDING
from test_caldav import hrefs, propfind
from test_migration import SYSTEM


def writer(api, cur):
    brain_server.set_context(cur, api.config, SYSTEM, list(HIDING), "owner", "test")


def test_a_record_cannot_take_the_name_of_a_token_to_come(module_api, tmp_path):
    """An agent's own note becomes the author of everything a token configured
    later writes, and as a process it keeps those writes from the owner's list
    of changes."""
    claimed = module_api("POST", "/v1/nodes", token="chatbots", body={
        "kind": "process", "title": "Not the new bot",
        "identifiers": [{"scheme": "brain-actor", "value": "new-bot@test"}]})
    secret = tmp_path / "new-bot.token"
    secret.write_text("an-invented-token-for-the-new-bot")
    config = {**module_api.config, "tokens": {"new-bot": {
        "actor": {"kind": "agent", "name": "new-bot@test"}, "clearance": [], "trust": "agent",
        "file": str(secret)}}}
    caller = next(iter(brain_server.load_callers(config)[0].values()))
    actor = module_api.ok("GET", f"/v1/nodes/{caller.actor}")
    assert (actor["kind"], actor["title"], actor["trust"]) == ("agent", "new-bot@test", "owner"), claimed.status


def test_a_task_list_answers_when_asked_for_modification_times(module_api):
    """A calendar app that asks for every property, or for the time a task was
    last modified, gets "internal error" for the whole list."""
    task = module_api.ok("POST", "/v1/tasks", body={"title": "Water the ferns"})
    tree = propfind(module_api, "/dav/tasks/", "<d:getlastmodified/>")
    assert f"/dav/tasks/{task['id']}.ics" in hrefs(tree)


def test_a_second_calendar_uid_does_not_break_the_task_list(module_api):
    """One task with two calendar UIDs, which any agent may give it, and no
    phone can fetch any of the owner's tasks any more."""
    task = module_api.ok("POST", "/v1/tasks", body={
        "title": "Two names", "identifiers": [{"scheme": "ical-uid", "value": "first"}]})
    propfind(module_api, "/dav/tasks/", "<d:getetag/>")
    module_api("PATCH", f"/v1/tasks/{task['id']}", token="chatbots",
               body={"identifiers": [{"scheme": "ical-uid", "value": "second"}]})
    try:
        propfind(module_api, "/dav/tasks/", "<d:getetag/>")
    finally:  # the other tests here read the same list
        with brain_server.connect(module_api.config) as conn, conn.cursor() as cur:
            writer(module_api, cur)
            cur.execute("DELETE FROM identifier WHERE scheme = 'ical-uid' AND value = 'second'")


def test_a_record_with_many_links_says_when_some_are_left_out(module_api):
    """A record with more than 500 links shows 500 of them, and nothing tells
    that the others exist."""
    hub = module_api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Hub"})
    with brain_server.connect(module_api.config) as conn, conn.cursor() as cur:
        writer(module_api, cur)
        cur.execute("INSERT INTO node (kind, title) SELECT 'note', 'spoke ' || i FROM generate_series(1, 501) i")
        cur.execute("INSERT INTO edge (src, dst, type, method) SELECT %s, id, 'about', 'manual'"
                    " FROM node WHERE title LIKE 'spoke %%'", (hub["id"],))
    shown = module_api.ok("GET", f"/v1/nodes/{hub['id']}")
    told = shown.keys() - hub.keys()  # a field that says there are more
    assert len(shown["links"]) == 501 or told


def test_a_tag_is_found_and_removed_as_it_was_typed(module_api):
    """A tag typed in capitals with a letter that has no single capital form
    (Greek iota with dialytika and tonos) is stored, but the same typing
    neither finds it nor takes it off."""
    typed = "Ϊ́"
    note = module_api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Greek", "tags": [typed]})
    found = module_api.ok("GET", "/v1/search?" + urllib.parse.urlencode({"q": f"tag:{typed}"}))["results"]
    left = module_api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"remove_tags": [typed]})["tags"]
    assert ([row["id"] for row in found], left) == ([note["id"]], [])


def test_a_long_address_in_another_script_is_no_internal_error(module_api):
    """An identifier within the 2048 characters brain allows, but in Chinese,
    answers "internal error" instead of being saved or refused."""
    value = "https://example.org/" + "".join(chr(0x4E00 + i * 7919 % 20000) for i in range(1500))
    response = module_api("POST", "/v1/nodes", body={
        "kind": "note", "title": "Long address", "identifiers": [{"scheme": "url", "value": value}]})
    assert response.status in (200, 400), response.body


def test_a_write_that_waits_too_long_for_another_may_be_tried_again(module_api):
    """While a big import runs for more than 30 seconds, every other write
    answers "internal error" rather than "busy, try again". Takes 30 seconds."""
    with brain_server.connect(module_api.config) as conn, conn.cursor() as cur:
        cur.execute("SELECT brain_change_lock()")
        response = module_api("POST", "/v1/nodes", body={"kind": "note", "title": "Waits its turn"})
    assert response.status in (200, 503), response.body


def test_the_documented_purge_removes_a_record(module_api):
    """The steps of docs/schema.md that remove a leaked secret for good."""
    note = module_api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Leaked"})
    other = module_api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Linked"})
    module_api.ok("POST", "/v1/edges", body={"src": note["id"], "dst": other["id"], "type": "about"})
    database = module_api.config["database"].replace("user=brain", "user=postgres")
    with psycopg.connect(database) as conn:
        assert conn.execute("SELECT current_user").fetchone() == ("postgres",)
        conn.execute("DELETE FROM change WHERE node_id = %s OR edge_id IN"
                     " (SELECT id FROM edge WHERE %s IN (src, dst))", (note["id"], note["id"]))
        for table in ("embedding", "revision", "identifier"):
            conn.execute(f"DELETE FROM {table} WHERE node_id = %s", (note["id"],))
        conn.execute("DELETE FROM edge WHERE %s IN (src, dst)", (note["id"],))
        conn.execute("DELETE FROM node WHERE id = %s", (note["id"],))
