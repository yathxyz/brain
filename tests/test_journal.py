"""Dated held notes, through the same HTTP service used by both clients."""

import json
from datetime import datetime, timedelta
from urllib.parse import urlencode

import pytest

import brain_server
from test_cli import brain  # noqa: F401 - CLI fixture
from test_notes import mcp
from test_projection import note, project


JOURNAL = "/v1/journal"


def add(api, day, text, **fields):
    return api.ok("POST", JOURNAL, body={"date": day, "body": text, "tags": [], **fields})


def entries(api, day, *, token="owner", **params):
    return api.ok("GET", JOURNAL + "?" + urlencode({"date": day, **params}), token=token)["entries"]


def test_journal_pages_only_visible_live_held_dated_notes(api, service_config):
    day = "2147-06-11"
    instant = day + "T19:00:00Z"
    link = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Journal source", "occurred_at": instant})
    api.ok("POST", "/v1/nodes", body={"kind": "note", "occurred_at": instant, "body": "An evening note"})
    api.ok("POST", "/v1/nodes", body={"kind": "note", "title": day, "body": "Undated"})
    api.ok("POST", "/v1/tasks", body={"title": "Journal reminder", "state": "done", "due": day, "scheduled": day})
    gone = add(api, day, "Removed")
    api.ok("PATCH", "/v1/nodes/" + gone["id"], body={"deleted": True, "expect_revision": gone["revision"]})

    # Even an old dated projection with a journal-shaped prop is not held here.
    projected = project(api, "journal/day.org", note("journal-day-heading", "In a file"), tags=())["notes"]
    with brain_server.connect(service_config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR, list(service_config["hiding"]),
                                 "owner", "journal-test")
        cur.execute("UPDATE node SET occurred_at = %s, props = props || %s::jsonb WHERE id = %s",
                    (instant, json.dumps({"journal": {"date": day, "tz": "UTC"}}), projected["journal-day-heading"]))

    private = add(api, day, "Owner only text", title="Owner only title", tags=["own"])
    text = f"A **dated** [source](brain:{link['id']})\n"
    first = add(api, day, text)
    second = add(api, day, "Another entry", title="Afternoon reflections")
    assert (first["kind"], first["title"], first["body"], first["tags"]) == ("note", day, text, [])
    assert [row["id"] for row in first["links"]] == [link["id"]]
    assert datetime.fromisoformat(first["occurred_at"]) == datetime.fromisoformat(day + "T00:00:00+00:00")
    assert first["id"] != second["id"]

    public_ids = sorted([first["id"], second["id"]])
    page = entries(api, day, token="laptop")
    assert [row["id"] for row in page] == public_ids
    assert "Owner only" not in str(page)
    first_page = api.ok("GET", JOURNAL + "?" + urlencode({"date": day, "limit": 1}), token="laptop")
    assert [row["id"] for row in entries(api, day, token="laptop", limit=1, after=first_page["next_cursor"])] == public_ids[1:]
    assert {row["id"] for row in entries(api, day)} == {*public_ids, private["id"]}

    edited = api.ok("PATCH", "/v1/nodes/" + first["id"], body={"body": "Revised entry", "expect_revision": 1})
    summary = next(row for row in entries(api, day) if row["id"] == first["id"])
    assert (summary["revision"], summary["snippet"]) == (edited["revision"], "Revised entry")


@pytest.mark.parametrize(("day", "start", "stop"), [
    ("2024-03-10", "2024-03-10T05:00:00+00:00", "2024-03-11T04:00:00+00:00"),  # 23 hours
    ("2024-11-03", "2024-11-03T04:00:00+00:00", "2024-11-04T05:00:00+00:00"),  # 25 hours
])
def test_local_day_is_half_open_at_both_ends(api, day, start, stop):
    zone = "America/New_York"
    early, late = datetime.fromisoformat(start), datetime.fromisoformat(stop)
    ids = []
    for authored, instant in ((early.date() - timedelta(days=1), early - timedelta(microseconds=1)),
                              (early.date(), early), (early.date(), late - timedelta(microseconds=1)), (late.date(), late)):
        row = add(api, authored.isoformat(), "A clock edge", tz=zone, occurred_at=instant.isoformat())
        ids.append(row["id"])
    chosen = [r for r in entries(api, day, tz=zone) if r["id"] in ids]
    assert [r["id"] for r in chosen] == ids[1:3]
    assert all(datetime.fromisoformat(r["occurred_at"]).date().isoformat() == day for r in chosen)
    tomorrow = late.date().isoformat()
    assert [r["id"] for r in entries(api, day, to=tomorrow, tz=zone) if r["id"] in ids] == ids[1:]


@pytest.mark.parametrize(("zone", "day", "expected"), [
    ("America/Havana", "2020-11-01", "2020-11-01T04:00:00+00:00"),     # midnight occurs twice
    ("Asia/Kathmandu", "1986-01-01", "1985-12-31T18:30:00+00:00"),    # starts at 00:15
    ("America/Toronto", "1919-03-31", "1919-03-31T04:30:00+00:00"),    # jumps from 23:30 to 00:30
])
def test_creation_uses_first_real_instant(api, zone, day, expected):
    row = add(api, day, "At the start of the day", tz=zone)
    assert datetime.fromisoformat(row["occurred_at"]) == datetime.fromisoformat(expected)
    assert row["id"] in {r["id"] for r in entries(api, day, tz=zone)}


def test_skipped_date_is_empty_not_an_entry_on_its_neighbor(api):
    zone = "Pacific/Apia"
    before = add(api, "2011-12-29", "Before the date-line shift", tz=zone)
    after = add(api, "2011-12-31", "After the date-line shift", tz=zone)
    skipped = "2011-12-30"
    response = api("POST", JOURNAL, body={"date": skipped, "tz": zone, "body": "No such day", "tags": []})
    assert response.status == 400
    assert entries(api, skipped, tz=zone) == []
    ids = {r["id"] for r in entries(api, "2011-12-29", to=skipped, tz=zone)}
    assert before["id"] in ids and after["id"] not in ids
    assert after["id"] in {r["id"] for r in entries(api, skipped, to="2011-12-31", tz=zone)}


def test_malformed_and_oversize_journal_requests_do_not_write(api):
    day = "2147-06-16"
    valid = {"date": day, "body": "Synthetic entry", "tags": []}
    for field in valid:
        assert api("POST", JOURNAL, body={k: v for k, v in valid.items() if k != field}).status == 400
    for bad in ({"body": " \t\n"}, {"body": 7}, {"tags": None}, {"tags": ""}, {"tags": [""]},
                {"title": "a" * 1001}, {"date": "2026-02-29"}, {"date": []}, {"date": "9" * 5000},
                {"date": "0001-01-01", "tz": "Asia/Tokyo"},
                {"tz": "/etc/localtime"}, {"tz": "localtime"}, {"tz": None}, {"tz": "America/Nowhere"},
                {"body": "-----BEGIN PRIVATE KEY-----"}):
        assert api("POST", JOURNAL, body={**valid, **bad}).status == 400, bad.keys()
    # The wire limit is checked before reading the body, even if its JSON might be valid.
    assert api("POST", JOURNAL, raw=b"", headers={"Content-Length": str(brain_server.MAX_REQUEST + 1)}).status == 413
    assert entries(api, day) == []

    for query in ("", "date=", "date=20260101", "date=" + "9" * 1000,
                  *(f"date={day}&{suffix}" for suffix in ("to=", "tz=", "to=2147-06-15", "tz=Unknown/City",
                                                          "limit=", "limit=-1", "limit=201", "offset=0",
                                                          "after=", "date=" + day, "after=a&after=b"))):
        assert api("GET", JOURNAL + "?" + query).status == 400, query


def test_journal_token_limits(api):
    day = "2147-07-26"
    valid = {"date": day, "body": "Synthetic private note", "tags": ["own"]}
    for token in ("notes", "tasks", "projector"):
        assert api("GET", JOURNAL + "?date=" + day, token=token).status == 403
        assert api("POST", JOURNAL, token=token, body=valid).status == 403
    assert api("POST", JOURNAL, token="reader", body=valid).status == 403
    assert api("POST", JOURNAL, token="agents", body=valid).status == 403
    assert entries(api, day, token="reader") == []


def test_journal_cli_requires_a_tag_choice_and_reads_markdown(brain, monkeypatch):
    day = "2148-04-04"
    args = ("--json", "journal", "add", day)
    monkeypatch.delenv("BRAIN_NOTE_TAGS", raising=False)
    refused = brain(*args, "--body", "Not public by default", check=False)
    assert refused.returncode and "--public" in refused.stderr
    monkeypatch.setenv("BRAIN_NOTE_TAGS", "own, notebook")
    markdown = "# A day in spring\n\nText with **emphasis**.\n"
    saved = json.loads(brain(*args, "--body-file", "-", "--tz", "Asia/Tokyo", input=markdown).stdout)
    assert (saved["tags"], saved["body"], saved["title"]) == (["notebook", "own"], markdown, day)
    assert datetime.fromisoformat(saved["occurred_at"]) == datetime.fromisoformat("2148-04-03T15:00:00+00:00")
    # Both explicit choices override BRAIN_NOTE_TAGS.
    opened = json.loads(brain(*args, "--body", "Public on purpose", "--public").stdout)
    tagged = json.loads(brain(*args, "--body", "Another note", "-t", "work", "--title", "Field notebook").stdout)
    assert (opened["tags"], tagged["tags"]) == ([], ["work"])
    listing = ("--json", "journal", "list", day, "--tz", "Asia/Tokyo", "--to", "2148-04-05", "--limit", "1")
    first_page = json.loads(brain(*listing).stdout)
    page = json.loads(brain(*listing, "--after", first_page["next_cursor"]).stdout)
    assert [r["id"] for r in page["entries"]] == sorted([opened["id"], tagged["id"]])[:1]
    seen = brain("journal", "list", day, "--tz", "Asia/Tokyo", token="laptop").stdout
    assert "Public on purpose" in seen and "Field notebook" in seen and "emphasis" not in seen


def test_journal_mcp_requires_explicit_tags_and_filters_before_formatting(api):
    day = "2149-03-05"
    tools = api.ok("POST", "/mcp", body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    schemas = {t["name"]: t for t in tools}
    assert "tags" in schemas["brain_journal_add"]["inputSchema"]["required"]
    assert schemas["brain_journal_list"]["annotations"]["readOnlyHint"]
    failed, text = mcp(api, "brain_journal_add", date=day, body="Not accidentally public")
    assert failed and "tags" in text
    failed, text = mcp(api, "brain_journal_add", date=day, body="Evening observation", tags=["prv"], tz="Pacific/Auckland")
    assert not failed and "Evening observation" in text
    add(api, day, "Hidden content", title="Hidden in MCP", tags=["own"], tz="Pacific/Auckland")
    failed, text = mcp(api, "brain_journal_list", date=day, to=day, tz="Pacific/Auckland")
    assert not failed and "Evening observation" in text and "Hidden" not in text
    failed, text = mcp(api, "brain_journal_list", date=day, tz="Pacific/Auckland", token="laptop")
    assert not failed and "Evening observation" not in text and "Hidden" not in text
    for malformed in ({"date": 1}, {"date": day, "to": None}, {"date": day, "limit": True}, {"date": day, "tz": []}):
        assert mcp(api, "brain_journal_list", **malformed)[0]


def test_st_johns_rollback_returns_to_previous_authored_date(api):
    # Local time went 00:01 -> 23:01 on October 29. This instant is *after*
    # the first midnight of October 29, but belongs to October 28.
    zone = "America/St_Johns"
    marker = {"date": "2006-10-28", "tz": zone}
    instant = "2006-10-29T03:00:00Z"
    entry = api.ok("POST", "/v1/nodes", body={"kind": "note", "body": "Back before midnight",
                                               "props": {"journal": marker}, "occurred_at": instant})
    for day, expected in (("2006-10-28", True), ("2006-10-29", False)):
        assert (entry["id"] in {r["id"] for r in entries(api, day, tz=zone)}) is expected
    # A display zone or the UTC occurrence search doesn't change the authored date.
    assert entry["id"] in {r["id"] for r in entries(api, marker["date"], tz="UTC")}
    matches = api.ok("GET", "/v1/search?" + urlencode({"q": "kind:note date:2006-10-29"}))["results"]
    assert entry["id"] in {r["id"] for r in matches}


def test_journal_api_records_authored_membership_and_supplied_instant(api):
    day, zone = "2157-04-04", "Asia/Tokyo"
    marker = {"date": day, "tz": zone}
    early = add(api, day, "Start", tz=zone)
    assert early["props"]["journal"] == marker
    assert datetime.fromisoformat(early["occurred_at"]) == datetime.fromisoformat("2157-04-03T15:00:00Z")
    supplied = "2157-04-03T23:12:34.123456Z"
    later = add(api, day, "Later", tz=zone, occurred_at=supplied)
    assert later["props"]["journal"] == marker
    assert datetime.fromisoformat(later["occurred_at"]) == datetime.fromisoformat(supplied)
    ordinary = api.ok("POST", "/v1/nodes", body={"kind": "note", "body": "Not a journal entry",
                                                 "occurred_at": supplied})
    page = entries(api, day)
    assert [r["id"] for r in page] == [early["id"], later["id"]]
    assert [(r["date"], r["tz"], datetime.fromisoformat(r["occurred_at"]).date().isoformat())
            for r in page] == [(day, zone, day)] * 2
    assert ordinary["id"] not in {r["id"] for r in entries(api, "2157-04-03")}
    for bad in ("2157-04-04T15:00:00Z", "2157-04-04T09:00:00", None):
        assert api("POST", JOURNAL, body={"date": day, "tz": zone, "occurred_at": bad,
                                          "tags": [], "body": "Bad instant"}).status == 400


def test_journal_membership_validated_on_generic_create_and_edit(api):
    day, zone = "2157-05-04", "America/New_York"
    marker = {"date": day, "tz": zone}
    fields = {"kind": "note", "body": "Something remembered", "occurred_at": day + "T11:00:00Z"}
    for malformed in ({"date": day}, {"tz": zone}, {**marker, "other": 1}, {**marker, "tz": "Bad/Zone"},
                      {**marker, "date": "2157-05-05"}, {**marker, "date": "2157-02-29"}, [], None):
        assert api("POST", "/v1/nodes", body={**fields, "props": {"journal": malformed}}).status == 400
    assert api("POST", "/v1/nodes", body={**fields, "kind": "file", "props": {"journal": marker}}).status == 400
    # PATCH validates the *result*, including changes to just kind or occurrence.
    entry = api.ok("POST", "/v1/nodes", body=fields)
    path = "/v1/nodes/" + entry["id"]
    rev = api.ok("PATCH", path, body={"set_props": {"journal": marker}})["revision"]
    assert [r["id"] for r in entries(api, day)] == [entry["id"]]
    for change in ({"occurred_at": "2157-05-05T05:00:00Z"}, {"occurred_at": None}, {"kind": "reference"},
                   {"props": {"journal": []}}, {"set_props": {"journal": None}},
                   {"set_props": {"sources": ["project/notes.org"]}}):
        assert api("PATCH", path, body={**change, "expect_revision": rev}).status == 400
    assert api.ok("GET", path)["revision"] == rev
    tomorrow = "2157-05-05"
    moved = api.ok("PATCH", path, body={"set_props": {"journal": {**marker, "date": tomorrow}},
                                        "occurred_at": tomorrow + "T06:00:00Z", "expect_revision": rev})
    assert [r["id"] for r in entries(api, tomorrow)] == [entry["id"]]
    api.ok("PATCH", path, body={"unset_props": ["journal"], "expect_revision": moved["revision"]})
    assert entries(api, tomorrow) == []
    assert entries(api, day) == []
    projected = project(api, "journal/authored.org", note("journal-authored-file", "Projected"), tags=())["notes"]
    assert api("PATCH", "/v1/nodes/" + projected["journal-authored-file"],
               body={"set_props": {"journal": marker}, "occurred_at": fields["occurred_at"]}).status == 409
    assert entries(api, day) == []


def test_journal_continues_after_removed_entry_in_time_and_uuid_order(api):
    day = "2157-06-07"
    rows = [add(api, day, title) for title in ("Equal instant, A", "Equal instant, B", "Equal instant, C")]
    first, second, third = sorted(rows, key=lambda row: row["id"])
    url = JOURNAL + "?" + urlencode({"date": day, "limit": 1})
    page = api.ok("GET", url)
    assert [r["id"] for r in page["entries"]] == [first["id"]]
    api.ok("PATCH", "/v1/nodes/" + first["id"], body={"expect_revision": first["revision"], "deleted": True})
    cursor = page["next_cursor"]
    assert isinstance(cursor, str) and cursor
    for expected in (second, third):
        page = api.ok("GET", url + "&" + urlencode({"after": cursor}))
        assert [r["id"] for r in page["entries"]] == [expected["id"]]
        cursor = page["next_cursor"]
    assert cursor is None
    assert api("GET", url + "&after=not-a-journal-cursor").status == 400


def test_journal_cli_and_mcp_accept_returned_cursor_and_real_instant(api, brain):
    day = "2157-07-07"
    first = add(api, day, "Morning")
    second = json.loads(brain("--json", "journal", "add", day, "--public", "--body", "Noon",
                              "--occurred", day + "T12:00:00Z").stdout)
    failed, text = mcp(api, "brain_journal_add", date=day, body="Late", tags=[], occurred_at=day + "T23:00:00Z")
    assert not failed, text
    args = ("--json", "journal", "list", day, "--limit", "1")
    page = json.loads(brain(*args).stdout)
    assert [r["id"] for r in page["entries"]] == [first["id"]]
    next_page = json.loads(brain(*args, "--after", page["next_cursor"]).stdout)
    assert [r["id"] for r in next_page["entries"]] == [second["id"]]
    failed, text = mcp(api, "brain_journal_list", date=day, limit=1, after=page["next_cursor"])
    assert not failed and "Noon" in text and "Morning" not in text and "Late" not in text
    assert next_page["next_cursor"] in text
    failed, text = mcp(api, "brain_journal_list", date=day, after=next_page["next_cursor"])
    assert not failed and "Late" in text and "Noon" not in text


def test_the_command_line_takes_a_cursor_that_starts_with_a_dash(api, brain, monkeypatch):
    day = "2157-07-08"
    entries = [add(api, day, f"Entry {n}")["id"] for n in range(2)]
    parent = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Parent of two"})["id"]
    parts = [api.ok("POST", "/v1/nodes", body={"kind": "file", "title": f"Part {n}",
                                               "links": [{"type": "attached", "to": parent}]})["id"] for n in range(2)]
    for args, listed, ids in ((("journal", "list", day), "entries", entries), (("item", parent), "parts", parts)):
        path = f"/v1/journal?date={day}&limit=1" if listed == "entries" else f"/v1/items/{parent}?limit=1"
        # A cursor's first character depends on the service's key: one in 64 gives a dash.
        for n in range(10_000):
            monkeypatch.setattr(brain_server, "PAGE_KEY", n.to_bytes(16))
            cursor = api.ok("GET", path)["next_cursor"]
            if cursor.startswith("-"):
                break
        page = json.loads(brain("--json", *args, "-n", "1", "--after", cursor).stdout)
        assert [r["id"] for r in page[listed]] == ids[1:]


def test_legacy_journal_like_props_do_not_poison_a_page_or_prevent_hiding(api, service_config):
    day, instant = "2157-09-10", "2157-09-10T01:00:00Z"
    bad = []
    with brain_server.connect(service_config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR, list(service_config["hiding"]),
                                 "owner", "legacy-journal-test")
        for marker in ({"date": day, "tz": "Unknown/Place"}, {"date": day, "tz": "localtime"},
                       {"date": day}, {"date": day, "tz": "UTC", "freeform": True},
                       {"date": "2157-09-1x", "tz": "UTC"}, {"date": "2157-09-31", "tz": "UTC"}):
            cur.execute("INSERT INTO node (kind, title, occurred_at, props) VALUES ('note', 'Legacy', %s, %s::jsonb)"
                        " RETURNING id", (instant, json.dumps({"journal": marker})))
            bad.append(str(cur.fetchone()["id"]))
    entry = add(api, day, "Valid afternoon", occurred_at=day + "T12:00:00Z")
    page = api.ok("GET", JOURNAL + "?" + urlencode({"date": day, "to": "2157-10-01", "limit": 1}))
    assert [row["id"] for row in page["entries"]] == [entry["id"]] and page["next_cursor"] is None
    for nid in bad:
        hidden = api.ok("PATCH", "/v1/nodes/" + nid, body={"add_tags": ["own"]})
        assert api("GET", "/v1/nodes/" + nid, token="laptop").status == 404
        assert api.ok("PATCH", "/v1/nodes/" + nid,
                      body={"deleted": True, "expect_revision": hidden["revision"]})["deleted_at"]
