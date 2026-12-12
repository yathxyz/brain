"""UTC occurrence days in brain's search language, on synthetic records only."""

import json
from datetime import datetime, timezone
from urllib.parse import urlencode

import psycopg
import pytest

import brain_query
from test_cli import brain
from test_notes import mcp


def note(api, tag, title, occurred_at, *, kind="note"):
    return api.ok("POST", "/v1/nodes", body={"kind": kind, "title": title, "tags": [tag],
                                            "occurred_at": occurred_at})["id"]


def test_utc_days_ranges_and_negation(api):
    tag = "occurrence-bounds-qjm"
    before = note(api, tag, "Just before leap day", "2132-02-29T01:59:59.999999+02:00")
    start = note(api, tag, "Start of leap day", "2132-02-28T19:00:00-05:00")
    end = note(api, tag, "Last microsecond of leap day", "2132-03-01T04:59:59.999999+05:00", kind="reference")
    midnight = note(api, tag, "Following midnight", "2132-03-01T00:00:00Z")
    evening = note(api, tag, "Following evening", "2132-03-02T00:59:59.999999+01:00")
    after = note(api, tag, "Midnight after range", "2132-03-02T00:00:00Z")
    undated = api.ok("POST", "/v1/tasks", body={"title": "Task with plans, no occurrence", "tags": [tag],
                                               "state": "done", "due": "2132-02-29", "scheduled": "2132-02-29"})

    def hits(expression):
        query = urlencode({"q": f"tag:{tag} ({expression})"})
        return {r["id"] for r in api.ok("GET", "/v1/search?" + query)["results"]}

    assert hits("DATE:2132-02-29") == {start, end}
    assert hits("date:2132-02-29..2132-02-29") == {start, end}
    assert hits("date:2132-02-29..2132-03-01") == {start, end, midnight, evening}
    assert hits("not date:2132-02-29..2132-03-01") == {before, after, undated["id"]}
    assert hits("-date:2132-02-29 and kind:task or (date:2132-02-29 kind:reference)") == {undated["id"], end}
    created = datetime.fromisoformat(undated["created_at"]).astimezone(timezone.utc).date()
    assert undated["id"] not in hits(f"date:{created}")


def test_date_boundaries_ignore_database_session_timezone(service_config):
    clause, params, _, _ = brain_query.parse("date:2132-02-29")
    with psycopg.connect(service_config["database"]) as db:
        db.execute("SET LOCAL TIME ZONE 'America/New_York'")
        rows = db.execute("SELECT label FROM (VALUES ('first', TIMESTAMPTZ '2132-02-29 00:01+00'),"
                          " ('next', TIMESTAMPTZ '2132-03-01 00:01+00')) n(label, occurred_at) WHERE " + clause,
                          params).fetchall()
    assert rows == [("first",)]


@pytest.mark.parametrize("query", [
    "date:", "not date:", "-date:", "date:today", "date:0000-01-01", "date:2131-02-29", "date:2132-02-30",
    "date:2132-2-29", "date:21320229", "date:２１３２-０２-２９", "date:2132-W09-5", "date:2132-02-29T00:00Z",
    "date:..2132-03-01", "date:2132-02-29..", "date:2132-02-29..2132-03-01..2132-03-02",
    "date:2132-03-01..2132-02-29", "date:9999-12-31", "date:2132-02-29..9999-12-31",
])
def test_malformed_date_is_a_query_error(query):
    with pytest.raises(brain_query.Invalid, match="date"):
        brain_query.parse(query)


def test_bare_date_prefix_is_not_a_full_text_search(api):
    response = api("GET", "/v1/search?q=date:")
    assert response.status == 400
    assert "date" in response.json()["error"]


def test_cli_composes_occurrence_range_with_words(api, brain):
    tag = "occurrence-cli-qjm"
    hit = note(api, tag, "Cobalt observation", "2132-03-01T00:01:00+02:00")
    note(api, tag, "Other observation", "2132-02-29T12:00:00Z")
    note(api, tag, "Cobalt sighting", "2132-03-01T00:00:00Z")
    result = brain("--json", "search", f"tag:{tag}", "cobalt", "and", "date:2132-02-28..2132-02-29")
    assert [r["id"] for r in json.loads(result.stdout)["results"]] == [hit]
    bad = brain("search", "date:2131-02-29", check=False)
    assert bad.returncode != 0 and "date" in bad.stderr


def test_mcp_search_by_occurrence(api):
    tag = "occurrence-mcp-qjm"
    note(api, tag, "Quartz crossing", "2132-02-28T23:59:00-02:00")
    note(api, tag, "Quartz outside", "2132-02-29T23:59:00-02:00")
    error, text = mcp(api, "brain_search", query=f"tag:{tag} and date:2132-02-29")
    assert not error and "Quartz crossing" in text and "Quartz outside" not in text


@pytest.mark.parametrize("value", [None, False, 7, ["date:2132-02-29"], {"date": "2132-02-29"}, "date:"])
def test_mcp_bad_search_is_a_tool_error(api, value):
    error, text = mcp(api, "brain_search", query=value)
    assert error and "query" in text


@pytest.mark.parametrize("client", ["cli", "mcp"])
def test_task_occurrence_survives_generic_creation_and_search(api, brain, client):
    tag = "review-task-occurrence-" + client
    at = "2118-02-08T01:02:03.123456+05:30"
    if client == "cli":
        saved = json.loads(brain("--json", "add", "task", "Inspection", "-t", tag, "--occurred", at).stdout)
    else:
        failed, text = mcp(api, "brain_add", kind="task", title="Inspection", tags=[tag], occurred_at=at)
        assert not failed, text
        saved, = api.ok("GET", "/v1/search?" + urlencode({"q": f"kind:task tag:{tag}"}))["results"]
        assert f"task:{saved['number']}" in text
    ref = f"task:{saved['number']}"
    hits = api.ok("GET", "/v1/search?" + urlencode({"q": f"{ref} tag:{tag} date:2118-02-07"}))["results"]
    assert [(r["id"], r["number"]) for r in hits] == [(saved["id"], saved["number"])]
    failed, text = mcp(api, "brain_show", id=ref)
    assert not failed and ref in text
    assert api("POST", "/v1/tasks", token="tasks", body={"title": "Out of scope", "occurred_at": at}).status == 400


@pytest.mark.parametrize("when", ["2118-02-08T12:15:00", "2118-02-08", "infinity", "2118-02-08T24:00:00Z",
                                  "2118-02-08T04:05:06+01:60", "0001-01-01T00:00:00+01:00"])
def test_invalid_occurrence_rejected_before_create_or_change(api, when):
    fresh = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Untimed note"})
    ref = "/v1/nodes/" + fresh["id"]
    response = api("POST", "/v1/nodes", body={"kind": "note", "occurred_at": when})
    assert response.status == 400 and "occurred_at" in response.json()["error"]
    response = api("PATCH", ref, body={"occurred_at": when})
    assert response.status == 400 and "occurred_at" in response.json()["error"]
    assert api.ok("GET", ref)["revision"] == fresh["revision"]
