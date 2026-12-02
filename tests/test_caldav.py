"""brain's tasks over CalDAV, as DAVx5, Tasks.org and Apple Reminders use it."""

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import brain_ical
import brain_tasks
import pytest

D = "{DAV:}"
C = "{urn:ietf:params:xml:ns:caldav}"
CS = "{http://calendarserver.org/ns/}"


def dav(api, method, path, body="", token="owner", **headers):
    return api(method, path, token=token, basic=True, raw=body.encode() if body else None, headers=headers)


def propfind(api, path, props, depth="1", token="owner"):
    body = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
            'xmlns:cs="http://calendarserver.org/ns/"><d:prop>' + props + "</d:prop></d:propfind>")
    response = dav(api, "PROPFIND", path, body, token=token, Depth=depth)
    assert response.status == 207, (response.status, response.body)
    return ET.fromstring(response.body)


def hrefs(tree):
    return [r.find(f"{D}href").text for r in tree.iter(f"{D}response")]


def vtodo(uid, summary, extra=""):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VTODO\r\n"
            f"UID:{uid}\r\nDTSTAMP:20261018T100000Z\r\nSUMMARY:{summary}\r\n{extra}"
            "END:VTODO\r\nEND:VCALENDAR\r\n")


@pytest.mark.parametrize("prop", [
    "DTSTART;VALUE=DATE:2026102", "DTSTART;VALUE=DATE:202610200", "DUE;VALUE=DATE:20261020junk",
    "DUE;VALUE=DATE:20261020T120000", "DTSTART;VALUE=DATE-TIME:20261020",
    "COMPLETED;VALUE=DATE-TIME:20261020T120000Zjunk", "DTSTART;VALUE=TEXT:20261020",
    "DUE;VALUE=DATE:20260229", "DTSTART:20261301T080000", "COMPLETED:20261020T246100Z",
])
def test_malformed_calendar_dates_are_invalid(api, prop):
    text = vtodo("invalid-date", "Bad date", prop + "\r\n")
    with pytest.raises(brain_ical.Invalid):
        brain_ical.todo(text)
    response = dav(api, "PUT", "/dav/tasks/invalid-date.ics", text)
    assert response.status == 400 and b"not a VTODO" in response.body


@pytest.mark.parametrize("extra", [
    "BEGIN;X=1:VALARM\r\nEND:VALARM",
    "BEGIN:VALARM\r\nEND;X=1:VALARM",
    "BEGIN:BAD NAME\r\nEND:BAD NAME",
    "BEGIN:\r\nEND:",
    "BEGIN:VALARM\r\nEND:X-OTHER",
    "BEGIN:VALARM",
])
def test_invalid_component_boundaries_reject_put(api, extra):
    uid = api.ok("POST", "/v1/tasks", body={"title": "Old title", "scheduled": "2030-10-01", "recur": "tue"})["id"]
    path = f"/dav/tasks/{uid}.ics"
    before = dav(api, "GET", path)
    refused = dav(api, "PUT", path, vtodo(uid, "New title", extra + "\r\n"))
    assert refused.status == 400 and b"not a VTODO" in refused.body
    assert dav(api, "GET", path).headers["ETag"] == before.headers["ETag"]


def test_component_delimiters_allow_trailing_horizontal_whitespace(api):
    path = "/dav/tasks/delimiter-space.ics"
    text = vtodo("delimiter-space", "Keep spaces", "X-CLIENT:keep \t\r\n"
                 "BEGIN:VALARM \t\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\nEND:VALARM\t\r\n")
    text = text.replace("END:VCALENDAR\r", "END:VCALENDAR \t\r")
    assert dav(api, "PUT", path, text).status == 201
    saved = dav(api, "GET", path).body.decode()
    assert alarms(saved) == [("START", "-PT15M", False)] and "X-CLIENT:keep \t\r\n" in saved


@pytest.mark.parametrize("body,recur,extras", [
    ("first\r\nsecond", None, None),
    ("first\rsecond", None, None),
    ("practice", "tue", "RECURRENCE-ID;VALUE=DATE:20301001\nEXDATE;VALUE=DATE:20301008\nX-COLOR:blue"),
    ("practice", None, "BEGIN:VALARM\nACTION:DISPLAY\nTRIGGER:-PT15M\nEND:VALARM"),
    ("practice", None, "RRULE:FREQ=WEEKLY;BYDAY=TU,TH"),
])
def test_put_of_current_get_keeps_calendar_identical(api, body, recur, extras):
    create = {"title": "Practice", "body": body, "scheduled": "2030-10-01"}
    if recur:
        create["recur"] = recur
    if extras:
        create["props"] = {"ical_extra": extras}
    task = api.ok("POST", "/v1/tasks", body=create)
    path = f"/dav/tasks/{task['id']}.ics"
    first = dav(api, "GET", path)
    assert first.status == 200
    if "\r" in body:
        assert b"DESCRIPTION:first\\nsecond\r\n" in first.body
    assert dav(api, "PUT", path, first.body.decode()).status == 204
    second = dav(api, "GET", path)
    assert second.body == first.body and second.headers["ETag"] == first.headers["ETag"]


@pytest.mark.parametrize("legacy", [
    "RRULE:FREQ=WEEKLY;BYDAY=TU,TH\nRELATED-TO:project",
    "BEGIN:VALARM\nACTION:DISPLAY\nTRIGGER:-PT15M\nEND;BAD=1:VALARM\nRELATED-TO:project",
])
def test_ordinary_calendar_serves_stored_extras_verbatim(api, legacy):
    task = api.ok("POST", "/v1/tasks", body={"title": "Practice", "scheduled": "2030-10-01",
                                             "props": {"ical_extra": legacy}})
    got = dav(api, "GET", f"/dav/tasks/{task['id']}.ics")
    assert got.status == 200 and legacy.replace("\n", "\r\n") + "\r\n" in got.body.decode()
    if "BEGIN:VALARM" in legacy:
        assert b"X-BRAIN-ALARM:default" not in got.body


def test_calendar_dates_allow_surrounding_whitespace():
    fields = brain_ical.todo(vtodo("spacing", "Lesson", "DTSTART;VALUE=DATE: 20261020 \r\n"
                                   "DUE:  20261020T143015Z\t\r\n"))
    assert (fields["scheduled"], fields["due"]) == ("2026-10-20", "2026-10-20T14:30:15Z")


def alarms(text):
    """Each VALARM in a calendar object as (RELATED, trigger, is it marked as brain's)."""
    found = []
    for block in re.findall(r"BEGIN:VALARM\r\n(.*?)END:VALARM\r\n", text, re.S):
        related, trigger = re.search(r"^TRIGGER(?:;RELATED=(\w+))?:(\S+)\r$", block, re.M).groups()
        found.append((related or "START", trigger, "X-BRAIN-ALARM:default" in block))
    return found


def test_discovery(api):
    assert dav(api, "PROPFIND", "/.well-known/caldav").headers["Location"] == "/dav/"
    options = dav(api, "OPTIONS", "/dav/", token=None)
    assert "calendar-access" in options.headers["DAV"]
    assert dav(api, "PROPFIND", "/dav/", token=None).headers["WWW-Authenticate"].startswith("Basic")
    home = propfind(api, "/dav/", "<d:current-user-principal/><c:calendar-home-set/>", depth="0")
    assert home.find(f".//{C}calendar-home-set/{D}href").text == "/dav/"
    lists = propfind(api, "/dav/", "<d:resourcetype/><d:displayname/><c:supported-calendar-component-set/>"
                     "<cs:getctag/><d:current-user-privilege-set/>")
    # The same lists for every caller: what a caller sees in one is what it is cleared for.
    assert hrefs(lists) == ["/dav/", "/dav/tasks/", "/dav/calendar/"]
    assert [c.get("name") for c in lists.iter(f"{C}comp")] == ["VTODO", "VEVENT"]
    assert [n.text for n in lists.iter(f"{D}displayname")] == ["brain", "Tasks", "Calendar"]
    # The calendar is a view: a client is told it may read it and no more.
    tasks, calendar = [[p[0].tag for p in r.iter(f"{D}privilege")] for r in list(lists.iter(f"{D}response"))[1:]]
    assert f"{D}write-content" in tasks and calendar == [f"{D}read"]
    assert hrefs(propfind(api, "/dav/", "<d:resourcetype/>", token="laptop")) == ["/dav/", "/dav/tasks/",
                                                                                 "/dav/calendar/"]
    assert dav(api, "PROPFIND", "/dav/work/", token="laptop", Depth="1").status == 404


def test_phone_round_trip(api):
    before = propfind(api, "/dav/tasks/", "<cs:getctag/>", depth="0").find(f".//{CS}getctag").text
    extra = ("PRIORITY:1\r\nDUE;VALUE=DATE:20261020\r\nCATEGORIES:home,errand\r\n"
             "RELATED-TO;RELTYPE=PARENT:parent-uid\r\nX-APPLE-SORT-ORDER:42\r\n"
             "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\nDESCRIPTION:hey\r\nEND:VALARM\r\n")
    created = dav(api, "PUT", "/dav/tasks/phone-1.ics", vtodo("phone-1", "Buy milk\\, eggs", extra),
                  **{"If-None-Match": "*", "Content-Type": "text/calendar"})
    assert created.status == 201 and "ETag" not in created.headers
    after = propfind(api, "/dav/tasks/", "<cs:getctag/>", depth="0").find(f".//{CS}getctag").text
    assert after != before

    task = api.ok("GET", "/v1/nodes/ical-uid:phone-1")
    assert task["title"] == "Buy milk, eggs" and task["tags"] == ["errand", "home"]
    assert task["props"]["priority"] == "A" and task["props"]["due"] == "2026-10-20"
    assert "tags" not in task["props"]

    listing = propfind(api, "/dav/tasks/", "<d:getetag/>")
    assert "/dav/tasks/phone-1.ics" in hrefs(listing)
    got = dav(api, "GET", "/dav/tasks/phone-1.ics")
    text = got.body.decode()
    assert got.headers["ETag"] == '"1"' and "SUMMARY:Buy milk\\, eggs" in text
    assert "CATEGORIES:errand,home" in text
    assert "RELATED-TO;RELTYPE=PARENT:parent-uid" in text and "TRIGGER:-PT15M" in text
    assert alarms(text) == [("START", "-PT15M", False)], "a task with an alarm of its own gets none from brain"
    assert f"\r\nX-BRAIN-TASK:task:{task['number']}\r\n" in text
    fields = brain_ical.todo(text)
    assert fields["uid"] == "phone-1" and fields["due"] == "2026-10-20" and fields["priority"] == "A"

    multiget = dav(api, "REPORT", "/dav/tasks/",
                   '<c:calendar-multiget xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                   "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
                   "<d:href>/dav/tasks/phone-1.ics</d:href><d:href>/dav/tasks/missing.ics</d:href>"
                   "</c:calendar-multiget>", Depth="1")
    tree = ET.fromstring(multiget.body)
    assert "Buy milk" in tree.find(f".//{C}calendar-data").text
    assert any("404" in (s.text or "") for s in tree.iter(f"{D}status"))

    query = dav(api, "REPORT", "/dav/tasks/",
                '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/>'
                '</d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VTODO"/>'
                "</c:comp-filter></c:filter></c:calendar-query>", Depth="1")
    assert "/dav/tasks/phone-1.ics" in hrefs(ET.fromstring(query.body))


def test_stale_phone_write_merges(api):
    dav(api, "PUT", "/dav/tasks/merge-1.ics", vtodo("merge-1", "Call the bank"))
    task = api.ok("GET", "/v1/nodes/ical-uid:merge-1")
    # Meanwhile, from the desk: a due date and a waiting state.
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"due": "2026-10-25", "state": "waiting"})
    # The phone, still on revision 1, completes it.
    done = dav(api, "PUT", "/dav/tasks/merge-1.ics", vtodo("merge-1", "Call the bank", "STATUS:COMPLETED\r\n"),
               **{"If-Match": '"1"'})
    assert done.status == 204
    now = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert now["props"]["state"] == "done" and now["props"]["due"] == "2026-10-25"
    # NEEDS-ACTION from a client that drops X-BRAIN-STATE keeps an open state.
    dav(api, "PUT", "/dav/tasks/merge-2.ics", vtodo("merge-2", "Wait for parcel"))
    parcel = api.ok("GET", "/v1/nodes/ical-uid:merge-2")
    api.ok("PATCH", f"/v1/tasks/{parcel['id']}", body={"state": "waiting"})
    dav(api, "PUT", "/dav/tasks/merge-2.ics", vtodo("merge-2", "Wait for the parcel"))
    parcel = api.ok("GET", f"/v1/nodes/{parcel['id']}")
    assert parcel["props"]["state"] == "waiting" and parcel["title"] == "Wait for the parcel"


def test_phone_repeat_with_unavailable_checklist(api):
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Phone master", "body": "- [ ] old"})
    task = api.ok("POST", "/v1/tasks", body={"title": "Phone steps", "due": "2026-10-20", "recur": "+1w",
                                            "checklist_source": note["id"]})
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"body": "- [x] old"})
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "- [ ] private", "add_tags": ["own"]})
    path = f"/dav/tasks/{task['id']}.ics"
    text = dav(api, "GET", path, token="agents").body.decode()
    assert note["id"] not in text and note["title"] not in text and "private" not in text
    assert "DESCRIPTION:- [x] old" in text
    done = dav(api, "PUT", path, text.replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED"), token="agents")
    assert done.status == 204 and done.headers["X-Brain-Warning"] == "checklist source unavailable"
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert (saved["body"], saved["props"]["due"], saved["props"]["state"]) == ("- [ ] old", "2026-10-27", "todo")


def test_repeating_task_completed_on_phone(api):
    dav(api, "PUT", "/dav/tasks/bins.ics",
        vtodo("bins", "Bins out", "DUE;VALUE=DATE:20261020\r\nRRULE:FREQ=WEEKLY;INTERVAL=1\r\n"))
    task = api.ok("GET", "/v1/nodes/ical-uid:bins")
    assert task["props"]["recur"] == "+1w"
    text = dav(api, "GET", "/dav/tasks/bins.ics").body.decode()
    dav(api, "PUT", "/dav/tasks/bins.ics", text.replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED")
        .replace("X-BRAIN-STATE:todo", "X-BRAIN-STATE:done"), **{"If-Match": '"1"'})
    task = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert task["props"]["state"] == "todo" and task["props"]["due"] == "2026-10-27"


def test_weekday_series_in_both_calendars(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Practice", "scheduled": "2026-10-20",
                                              "due": "2026-10-31", "recur": "tue,thu"})
    path = f"/dav/tasks/{task['id']}.ics"
    todo = dav(api, "GET", path).body.decode()
    rule = "RRULE:FREQ=WEEKLY;BYDAY=TU,TH\r\n"
    assert rule in todo and "X-BRAIN-RECUR:tue\\,thu\r\n" in todo
    assert "DTSTART;VALUE=DATE:20261020\r\n" in todo and "DUE;VALUE=DATE:20261031\r\n" in todo
    scheduled = dav(api, "GET", f"/dav/calendar/{task['id']}-scheduled.ics").body.decode()
    due = dav(api, "GET", f"/dav/calendar/{task['id']}-due.ics").body.decode()
    assert "BEGIN:VEVENT" in scheduled and rule in scheduled
    assert "DTSTART;VALUE=DATE:20261031\r\n" in due and "RRULE" not in due


def test_single_weekday_returned_as_weekly(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Music", "scheduled": "2026-10-20", "recur": "tue"})
    path = f"/dav/tasks/{task['id']}.ics"
    text = dav(api, "GET", path).body.decode().replace("X-BRAIN-RECUR:tue\r\n", "").replace(";BYDAY=TU", "")
    edited = text.replace("SUMMARY:Music", "SUMMARY:Piano").replace("20261020", "20261021")
    assert dav(api, "PUT", path, edited).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert (saved["title"], saved["props"]["recur"], saved["props"]["scheduled"]) == ("Piano", "tue", "2026-10-20")


@pytest.mark.parametrize("uid,marker", [
    ("weekday-marker", "thu\\,tue"),
    ("date-marker", "dates:2026-10-22\\,2026-10-27"),
    ("invalid-marker", "dates:not-a-list"),
])
def test_phone_cannot_create_list_repeater(api, uid, marker):
    path = f"/dav/tasks/{uid}.ics"
    rdate = "RDATE;VALUE=DATE:20261027,20261030\r\n"
    ordinary = vtodo(uid, "Practice", f"DTSTART;VALUE=DATE:20261022\r\nX-BRAIN-RECUR:{marker}\r\n" + rdate)
    byday = ordinary.replace("END:VTODO", "RRULE:BYDAY=TH,TU;FREQ=WEEKLY;INTERVAL=1;WKST=SU\r\nEND:VTODO")
    for text, status in [(ordinary, 201), (byday, 204)]:
        assert dav(api, "PUT", path, text).status == status
        props = api.ok("GET", f"/v1/nodes/ical-uid:{uid}")["props"]
        assert "recur" not in props and props["ical_extra"] == rdate.rstrip()
        got = dav(api, "GET", path).body.decode()
        assert rdate in got and "RRULE" not in got and "X-BRAIN-RECUR" not in got


@pytest.mark.parametrize("start,scheduled", [
    ("DTSTART;VALUE=DATE:20261022\r\n", "2026-10-22"),
    ("DTSTART:20261022T123000\r\n", "2026-10-22T12:30"),
    ("", None),
    ("DTSTART;VALUE=DATE:20261023\r\n", "2026-10-23"),
])
def test_weekly_byday_is_an_ordinary_task(api, start, scheduled):
    uid = "byday-" + (scheduled or "missing").replace(":", "")
    path = f"/dav/tasks/{uid}.ics"
    text = vtodo(uid, "Practice", start + "RRULE:FREQ=WEEKLY;BYDAY=TU,TH\r\n")
    assert dav(api, "PUT", path, text).status == 201
    assert dav(api, "PUT", path, text.replace("SUMMARY:Practice", "SUMMARY:Rehearsal")).status == 204
    props = api.ok("GET", f"/v1/nodes/ical-uid:{uid}")["props"]
    assert props.get("scheduled") == scheduled and "recur" not in props
    assert "RRULE" not in dav(api, "GET", path).body.decode()


def test_explicit_dates_in_both_calendars(api):
    recur = "dates:2026-10-03,2026-10-20,2026-11-12,2027-02-01"
    task = api.ok("POST", "/v1/tasks", body={"title": "Reading group", "scheduled": "2026-10-20",
                                              "due": "2026-12-31", "recur": recur})
    path = f"/dav/tasks/{task['id']}.ics"
    current = "DTSTART;VALUE=DATE:20261020"
    future = "RDATE;VALUE=DATE:20261112,20270201"
    exact = "X-BRAIN-RECUR:" + recur.replace(",", "\\,")
    todo = dav(api, "GET", path).body.decode()
    scheduled = dav(api, "GET", f"/dav/calendar/{task['id']}-scheduled.ics").body.decode()
    due = dav(api, "GET", f"/dav/calendar/{task['id']}-due.ics").body.decode()
    for text in (todo, scheduled):
        lines = brain_ical.unfold(text)
        assert current in lines and [line for line in lines if line.startswith("RDATE")] == [future]
        assert "RRULE" not in text
    assert exact in brain_ical.unfold(todo) and "DUE;VALUE=DATE:20261231\r\n" in todo
    assert "DTSTART;VALUE=DATE:20261231\r\n" in due and "RDATE" not in due and "RRULE" not in due

    edited = todo.replace("SUMMARY:Reading group", "SUMMARY:Book club").replace(exact + "\r\n", "")
    assert dav(api, "PUT", path, edited).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert saved["title"] == "Book club" and saved["props"]["recur"] == recur
    assert not saved["props"].get("ical_extra")

    # Completing from the middle advances exactly one published session.
    assert dav(api, "PUT", path, edited.replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED")).status == 204
    next_text = dav(api, "GET", path).body.decode()
    assert ("DTSTART;VALUE=DATE:20261112\r\n" in next_text and "RDATE;VALUE=DATE:20270201\r\n" in next_text
            and "DUE;VALUE=DATE:20261231\r\n" in next_text and "STATUS:NEEDS-ACTION\r\n" in next_text)
    assert dav(api, "PUT", path, next_text.replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED")).status == 204

    # At the last date DTSTART suffices in both calendars; X-BRAIN-RECUR
    # still carries the whole published list (including consumed dates).
    todo = dav(api, "GET", path).body.decode()
    scheduled = dav(api, "GET", f"/dav/calendar/{task['id']}-scheduled.ics").body.decode()
    for text in (todo, scheduled):
        assert "DTSTART;VALUE=DATE:20270201\r\n" in text and "RDATE" not in text and "RRULE" not in text
    assert exact in brain_ical.unfold(todo)
    assert dav(api, "PUT", path, todo.replace("SUMMARY:Book club", "SUMMARY:Last session")
               .replace(exact + "\r\n", "")).status == 204
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["props"]["recur"] == recur
    todo = dav(api, "GET", path).body.decode()
    assert dav(api, "PUT", path, todo.replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED")).status == 204
    closed = dav(api, "GET", path).body.decode()
    assert "STATUS:COMPLETED\r\n" in closed and exact in brain_ical.unfold(closed)
    assert dav(api, "PUT", path, closed.replace("SUMMARY:Last session", "SUMMARY:Finished")).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert saved["title"] == "Finished" and saved["props"]["state"] == "done" and saved["props"]["recur"] == recur


@pytest.mark.parametrize("recur,projection", [
    ("thu,tue", "RRULE:FREQ=WEEKLY;BYDAY=TH,TU"),
    ("dates:2030-10-01,2030-10-03", "RDATE;VALUE=DATE:20301003"),
])
def test_put_ignores_client_series_and_serves_brains_again(api, recur, projection):
    task = api.ok("POST", "/v1/tasks", body={"title": "Lesson", "scheduled": "2030-10-01", "recur": recur})
    path = f"/dav/tasks/{task['id']}.ics"
    marker = "X-BRAIN-RECUR:" + recur.replace(",", "\\,")
    for i, series in enumerate([
        [],  # Client drops both the standard recurrence and private marker.
        ["RRULE:FREQ=WEEKLY;BYDAY=TU,TH,TU", "EXDATE;VALUE=DATE:20301003"],
        ["RRULE:FREQ=WEEKLY;BYDAY=TU,TH;COUNT=2", "RDATE;VALUE=DATE:20301001,20301003"],
        ["RRULE:FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20301231", "RDATE;TZID=Pacific/Auckland:20301003T103000"],
        ["RRULE:FREQ=DAILY", "EXRULE:FREQ=YEARLY", "X-BRAIN-RECUR:+1d"],
    ]):
        lines = ["DTSTART;VALUE=DATE:20301001", "X-CLIENT-COLOR:blue", *series]
        text = vtodo(task["id"], f"Lesson {i}", "".join(line + "\r\n" for line in lines))
        put = dav(api, "PUT", path, text)
        assert put.status == 204 and "ETag" not in put.headers
        got = brain_ical.unfold(dav(api, "GET", path).body.decode())
        assert f"SUMMARY:Lesson {i}" in got and "X-CLIENT-COLOR:blue" in got
        assert [line for line in got if line.startswith(("RRULE", "RDATE", "EXDATE", "EXRULE", "X-BRAIN-RECUR"))] == [
            projection, marker]
        props = api.ok("GET", f"/v1/nodes/{task['id']}")["props"]
        assert props["recur"] == recur and props["ical_extra"] == "X-CLIENT-COLOR:blue"


def test_list_alarm_round_trip_uses_stored_dates(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Practice", "scheduled": "2030-10-01", "recur": "tue"})
    path = f"/dav/tasks/{task['id']}.ics"
    text = dav(api, "GET", path).body.decode()
    # An unmarked copy of brain's 09:00 alarm still belongs to the stored date.
    text = text.replace("X-BRAIN-ALARM:default\r\n", "").replace("DTSTART;VALUE=DATE:20301001\r\n", "")
    assert dav(api, "PUT", path, text).status == 204
    assert not api.ok("GET", f"/v1/nodes/{task['id']}")["props"].get("ical_extra")
    assert alarms(dav(api, "GET", path).body.decode()) == [("START", "PT9H", True)]


@pytest.mark.parametrize("uid,recur,projection", [
    ("weekday-extras", "tue,thu", "RRULE:FREQ=WEEKLY;BYDAY=TU,TH"),
    ("date-extras", "dates:2026-10-20,2026-10-21,2026-10-23", "RDATE;VALUE=DATE:20261021,20261023"),
])
def test_only_ordinary_tasks_retain_client_series_extras(api, uid, recur, projection):
    path = f"/dav/tasks/{uid}.ics"
    retained = ("X-CLIENT-COLOR:blue\r\nbegin:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\n"
                "BEGIN:X-DETAIL\r\nRRULE:FREQ=YEARLY\r\nRECURRENCE-ID:nested\r\nEND:X-DETAIL\r\nend:VALARM\r\n")
    client = ("RDATE;VALUE=DATE:20261021\r\nEXDATE;VALUE=DATE:20261029\r\nEXRULE:FREQ=MONTHLY\r\n"
              "RECURRENCE-ID;VALUE=DATE:20261020\r\n" + retained)
    text = vtodo(uid, "Lunch", "DTSTART;VALUE=DATE:20261020\r\n" + client)
    assert dav(api, "PUT", path, text).status == 201
    task = api.ok("GET", f"/v1/nodes/ical-uid:{uid}")
    assert "recur" not in task["props"] and task["props"]["ical_extra"].splitlines() == client.splitlines()
    # The very first GET after a non-calendar edit is authoritative. Include
    # old/foreign stored lines that an ordinary CalDAV PUT wouldn't retain.
    legacy = "rRuLe:FREQ=DAILY\nX-BRAIN-RECUR:bogus\n" + task["props"]["ical_extra"]
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"recur": recur, "ical_extra": legacy}})
    got = dav(api, "GET", path).body.decode()
    assert retained in got and "X-BRAIN-ALARM" not in got
    lines = brain_ical.unfold(got.replace(retained, ""))
    recurrence = ("RRULE", "RDATE", "EXDATE", "EXRULE", "RECURRENCE-ID", "X-BRAIN-RECUR")
    assert [line for line in lines if line.upper().startswith(recurrence)] == [
        projection, "X-BRAIN-RECUR:" + recur.replace(",", "\\,")]
    assert dav(api, "PUT", path, got.replace("SUMMARY:Lunch", "SUMMARY:Late lunch")).status == 204
    props = api.ok("GET", f"/v1/nodes/ical-uid:{uid}")["props"]
    assert props["recur"] == recur and props["ical_extra"].splitlines() == retained.splitlines()


@pytest.mark.parametrize("legacy", [
    "BEGIN;X=BAD:VALARM\nRRULE:FREQ=DAILY\nEND:VALARM",
    "BEGIN:VALARM\nEND:VTODO\nBEGIN:VTODO\nRECURRENCE-ID:fake",
    "BEGIN:NOT A NAME\nRECURRENCE-ID:fake\nEND:NOT A NAME",
    "BEGIN:VALARM\nRRULE:FREQ=DAILY",
])
def test_invalid_stored_extras_do_not_escape_into_calendar(api, legacy):
    legacy += "\nRELATED-TO:project\nBEGIN:VALARM\nACTION:DISPLAY\nTRIGGER:-PT15M\nEND:VALARM"
    task = api.ok("POST", "/v1/tasks", body={"title": "Practice", "scheduled": "2030-10-01", "recur": "tue"})
    path = f"/dav/tasks/{task['id']}.ics"
    api.ok("PATCH", f"/v1/nodes/{task['id']}", body={"set_props": {"ical_extra": legacy}})
    got = dav(api, "GET", path)
    text = got.body.decode()
    assert got.status == 200 and "RRULE:FREQ=WEEKLY;BYDAY=TU\r\n" in text
    assert "fake" not in text and "FREQ=DAILY" not in text and alarms(text) == [("START", "PT9H", True)]
    assert "RELATED-TO" not in text and "-PT15M" not in text
    renamed = text.replace("SUMMARY:Practice", "SUMMARY:Rehearsal")
    assert dav(api, "PUT", path, renamed).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert saved["title"] == "Rehearsal" and saved["props"]["ical_extra"] == legacy


@pytest.mark.parametrize("recur", ["tue,thu", "dates:2030-10-01,2030-10-03"])
@pytest.mark.parametrize("start", [
    "DTSTART;VALUE=DATE:20301001",
    "DTSTART:20301001T184500",
    "DTSTART;TZID=Pacific/Auckland:20301001T001500",
])
def test_client_start_of_same_day_can_rename_and_complete(api, monkeypatch, recur, start):
    monkeypatch.setattr(brain_tasks, "utcnow", lambda: datetime(2030, 10, 2, tzinfo=timezone.utc))
    task = api.ok("POST", "/v1/tasks", body={"title": "Lesson", "scheduled": "2030-10-01", "recur": recur})
    path = f"/dav/tasks/{task['id']}.ics"
    got = dav(api, "GET", path)
    start_line = "DTSTART;VALUE=DATE:20301001"
    # A client may send a different day on a rename. Only on completion
    # without a current revision does the written calendar day matter.
    renamed = got.body.decode().replace(start_line, start.replace("20301001", "20300930"))
    put = dav(api, "PUT", path, renamed.replace("SUMMARY:Lesson", "SUMMARY:Rehearsal"))
    assert put.status == 204 and "ETag" not in put.headers
    lines = brain_ical.unfold(dav(api, "GET", path).body.decode())
    assert start_line in lines and "SUMMARY:Rehearsal" in lines
    done = vtodo(task["id"], "Rehearsal", start + "\r\nSTATUS:COMPLETED\r\n")
    assert dav(api, "PUT", path, done).status == 204
    lines = brain_ical.unfold(dav(api, "GET", path).body.decode())
    assert "DTSTART;VALUE=DATE:20301003" in lines and "STATUS:NEEDS-ACTION" in lines


@pytest.mark.parametrize("recur", ["tue,thu", "dates:2030-10-01,2030-10-03,2030-10-08"])
def test_calendars_bind_completion_to_the_current_occurrence(api, monkeypatch, recur):
    monkeypatch.setattr(brain_tasks, "utcnow", lambda: datetime(2030, 10, 2, tzinfo=timezone.utc))
    task = api.ok("POST", "/v1/tasks", body={"title": "Lesson", "scheduled": "2030-10-01", "recur": recur})
    path = f"/dav/tasks/{task['id']}.ics"
    old = dav(api, "GET", path)
    text = old.body.decode().replace("DTSTART;VALUE=DATE:20301001", "DTSTART;TZID=Pacific/Auckland:20301001T083000")
    done = text.replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED")
    match = {"If-Match": old.headers["ETag"]}
    # Only the occurrence is the precondition. An intervening title change
    # still merges normally and is not overwritten by the offline completion.
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"title": "New lesson"})
    assert dav(api, "PUT", path, done, **match).status == 204
    second = dav(api, "GET", path)
    # Sending the old DTSTART with the RDATEs that followed it cannot
    # complete the next occurrence, with or without the stale revision.
    assert "DTSTART;VALUE=DATE:20301003\r\n" in second.body.decode()
    assert "SUMMARY:New lesson\r\n" in second.body.decode()
    for headers, status in ((match, 412), ({}, 409)):
        refused = dav(api, "PUT", path, done, **headers)
        assert refused.status == status and b"occurrence" in refused.body
        assert dav(api, "GET", path).headers["ETag"] == second.headers["ETag"]
    # The occurrence check applies to completions, not ordinary revision merges.
    assert dav(api, "PUT", path, text.replace("SUMMARY:Lesson", "SUMMARY:Study"), **match).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert (saved["title"], saved["props"]["scheduled"], saved["props"]["recur"]) == ("Study", "2030-10-03", recur)
    assert not saved["props"].get("ical_extra")
    # The current local day is independent evidence, even when the
    # historical revision's scheduled day was different.
    done = done.replace("20301001T083000", "20301003T083000")
    assert dav(api, "PUT", path, done, **match).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert saved["title"] == "Study" and saved["props"]["scheduled"] == "2030-10-08"


def test_utc_start_never_proves_a_list_occurrence(api):
    recur = "dates:2030-10-01,2030-10-02"
    task = api.ok("POST", "/v1/tasks", body={"title": "Lesson", "scheduled": "2030-10-01", "recur": recur})
    path = f"/dav/tasks/{task['id']}.ics"
    # The first occurrence, but the client shifted it to the following
    # day in UTC. This same instant must never prove the second occurrence.
    start = "DTSTART:20301002T003000Z\r\n"
    assert dav(api, "PUT", path, vtodo(task["id"], "Rehearsal", start)).status == 204
    first = dav(api, "GET", path)
    match = {"If-Match": first.headers["ETag"]}
    assert "DTSTART;VALUE=DATE:20301001\r\n" in first.body.decode()
    done = vtodo(task["id"], "Rehearsal", start + "STATUS:COMPLETED\r\n")
    assert dav(api, "PUT", path, done).status == 409
    assert dav(api, "PUT", path, done, **{"If-Match": "W/" + first.headers["ETag"]}).status == 412
    assert dav(api, "PUT", path, done, **match).status == 204
    second = dav(api, "GET", path)
    assert "DTSTART;VALUE=DATE:20301002\r\n" in second.body.decode()
    for evidence in (start, "", "DTSTART:not-a-date\r\n"):
        close = vtodo(task["id"], "Rehearsal", evidence + "STATUS:COMPLETED\r\n")
        assert dav(api, "PUT", path, close, **match).status == 412
        assert dav(api, "PUT", path, close).status == 409
    assert dav(api, "GET", path).headers["ETag"] == second.headers["ETag"]
    # A current revision suffices even with no day. Once already closed,
    # changing a title alone doesn't complete anything or require evidence.
    closed = vtodo(task["id"], "Rehearsal", "STATUS:COMPLETED\r\n")
    assert dav(api, "PUT", path, closed, **{"If-Match": second.headers["ETag"]}).status == 204
    assert dav(api, "PUT", path, closed.replace("SUMMARY:Rehearsal", "SUMMARY:Finished")).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert (saved["title"], saved["props"]["state"], saved["props"]["scheduled"]) == ("Finished", "done", "2030-10-02")
    # A stale rename based on a closed copy is still not a completion:
    # the normal merge leaves the subsequently reopened state alone.
    finished = dav(api, "GET", path)
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "todo"})
    rename = vtodo(task["id"], "Practice", "STATUS:COMPLETED\r\n")
    assert dav(api, "PUT", path, rename, **{"If-Match": finished.headers["ETag"]}).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert saved["title"] == "Practice" and saved["props"]["state"] == "todo"


@pytest.mark.parametrize("stored_recur", ["++1d", "tue", "dates:2030-10-08,2030-10-12"])
def test_stale_interval_save_follows_current_rule(api, stored_recur):
    task = api.ok("POST", "/v1/tasks", body={"title": "Lesson", "scheduled": "2030-10-01T08:00",
                                              "due": "2030-10-02", "recur": "++1d"})
    path = f"/dav/tasks/{task['id']}.ics"
    old = dav(api, "GET", path)
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"scheduled": "2030-10-08", "due": "2030-11-01",
                                                        "priority": "A", "recur": stored_recur})
    # The phone still has a timed interval. For an ordinary task its
    # changed dates/rule win the merge, but for a list none are writable.
    text = vtodo(task["id"], "Rehearsal", "DTSTART:20301001T093000\r\nDUE;VALUE=DATE:20301003\r\n"
                 "RRULE:FREQ=WEEKLY;INTERVAL=1\r\n")
    assert dav(api, "PUT", path, text, **{"If-Match": old.headers["ETag"]}).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    expected = (("2030-10-01T09:30", "2030-10-03", "+1w") if stored_recur == "++1d"
                else ("2030-10-08", "2030-11-01", stored_recur))
    props = saved["props"]
    assert saved["title"] == "Rehearsal" and props["priority"] == "A"
    assert (props["scheduled"], props["due"], props["recur"]) == expected


@pytest.mark.parametrize("start", ["", "DTSTART:not-a-date\r\n"])
def test_list_rename_ignores_missing_or_invalid_dates(api, start):
    task = api.ok("POST", "/v1/tasks", body={"title": "Lesson", "scheduled": "2030-10-01",
                                              "due": "2030-10-05", "recur": "tue"})
    path = f"/dav/tasks/{task['id']}.ics"
    assert dav(api, "PUT", path, vtodo(task["id"], "Rehearsal", start + "DUE:not-a-date\r\n")).status == 204
    saved = api.ok("GET", f"/v1/nodes/{task['id']}")
    assert saved["title"] == "Rehearsal" and saved["props"]["scheduled"] == "2030-10-01"
    assert saved["props"]["due"] == "2030-10-05" and saved["props"]["recur"] == "tue"


@pytest.mark.parametrize("recur", ["tue", "dates:2030-10-01,2030-10-08"])
def test_recurring_calendar_refuses_detached_instances(api, recur):
    task = api.ok("POST", "/v1/tasks", body={"title": "Lesson", "scheduled": "2030-10-01", "recur": recur})
    path = f"/dav/tasks/{task['id']}.ics"
    old = dav(api, "GET", path)
    text = old.body.decode()
    instance = "RECURRENCE-ID;VALUE=DATE:20301001\r\n"
    for changed in (text.replace("END:VTODO", instance + "END:VTODO"),
                    text.replace("END:VCALENDAR", f"BEGIN:VTODO\r\nUID:{task['id']}\r\n{instance}END:VTODO\r\nEND:VCALENDAR")):
        refused = dav(api, "PUT", path, changed)
        assert refused.status == 400 and b"RECURRENCE-ID" in refused.body
    assert dav(api, "GET", path).headers["ETag"] == old.headers["ETag"]


def test_weekday_calendar_uses_receipt_day_not_completed_day(api, monkeypatch):
    # The phone finished Tuesday offline. Received the following Thursday,
    # the advance must pass Thursday too, even with an explicit COMPLETED.
    monkeypatch.setattr(brain_tasks, "utcnow", lambda: datetime(2030, 10, 3, tzinfo=timezone.utc))
    task = api.ok("POST", "/v1/tasks", body={"title": "Lesson", "scheduled": "2030-10-01", "recur": "tue,thu"})
    path = f"/dav/tasks/{task['id']}.ics"
    text = dav(api, "GET", path).body.decode().replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED\r\nCOMPLETED:20301001T180000Z")
    assert dav(api, "PUT", path, text).status == 204
    props = api.ok("GET", f"/v1/nodes/{task['id']}")["props"]
    assert props["scheduled"] == "2030-10-08" and props["last_done"] == "2030-10-03T00:00:00Z"


def test_categories_are_tags_and_a_hiding_one_hides(api):
    """The phone files a task as it tags anything else: a category is a tag,
    and one that hides keeps the task from callers not cleared for it."""
    assert dav(api, "PUT", "/dav/tasks/hide-1.ics", vtodo("hide-1", "Book dentist", "CATEGORIES:Own,Health\r\n")).status == 201
    task = api.ok("GET", "/v1/nodes/ical-uid:hide-1")
    assert task["tags"] == ["health", "own"]
    assert "/dav/tasks/hide-1.ics" in hrefs(propfind(api, "/dav/tasks/", "<d:getetag/>"))
    for token in ("laptop", "agents"):
        assert dav(api, "GET", "/dav/tasks/hide-1.ics", token=token).status == 404
    assert "/dav/tasks/hide-1.ics" not in hrefs(propfind(api, "/dav/tasks/", "<d:getetag/>", token="laptop"))
    # A task app that sends the task back without the category, or with none
    # at all, opens nothing: the tag that hides it is taken off in brain.
    assert dav(api, "PUT", "/dav/tasks/hide-1.ics", vtodo("hide-1", "Book dentist", "CATEGORIES:Teeth\r\n")).status == 204
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["tags"] == ["own", "teeth"]
    assert dav(api, "PUT", "/dav/tasks/hide-1.ics", vtodo("hide-1", "Book the dentist")).status == 204
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["tags"] == ["own"]
    assert api("GET", f"/v1/nodes/{task['id']}", token="chatbots").status == 404
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"remove_tags": ["own"], "add_tags": ["health"]})
    assert "CATEGORIES:health" in dav(api, "GET", "/dav/tasks/hide-1.ics", token="laptop").body.decode()
    # A caller files nothing under a tag it could not read back.
    refused = dav(api, "PUT", "/dav/tasks/hide-2.ics", vtodo("hide-2", "x", "CATEGORIES:prv\r\n"), token="laptop")
    assert refused.status == 403
    # A category that is no tag as written becomes one.
    dav(api, "PUT", "/dav/tasks/hide-3.ics", vtodo("hide-3", "x", "CATEGORIES:Two words,a:b\r\n"))
    assert api.ok("GET", "/v1/nodes/ical-uid:hide-3")["tags"] == ["a_b", "two_words"]


def test_delete(api):
    dav(api, "PUT", "/dav/tasks/gone-1.ics", vtodo("gone-1", "Book dentist"))
    task = api.ok("GET", "/v1/nodes/ical-uid:gone-1")
    assert dav(api, "DELETE", "/dav/tasks/gone-1.ics", **{"If-Match": '"7"'}).status == 412
    assert dav(api, "DELETE", "/dav/tasks/gone-1.ics").status == 204
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["deleted_at"] is not None
    assert "/dav/tasks/gone-1.ics" not in hrefs(propfind(api, "/dav/tasks/", "<d:getetag/>"))
    assert dav(api, "GET", "/dav/tasks/gone-1.ics").status == 404


def test_brain_tasks_show_up_with_their_own_names(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "From brain",
                                              "scheduled": "2026-10-21T09:00", "recur": "++1d"})
    listing = hrefs(propfind(api, "/dav/tasks/", "<d:getetag/>", token="laptop"))
    assert f"/dav/tasks/{task['id']}.ics" in listing
    text = dav(api, "GET", f"/dav/tasks/{task['id']}.ics", token="laptop").body.decode()
    assert "DTSTART:20261021T090000" in text and "X-BRAIN-RECUR:++1d" in text
    assert brain_ical.todo(text)["recur"] == "++1d"


def test_client_named_resources_keep_their_names(api):
    dav(api, "PUT", "/dav/tasks/ABC-random-name.ics", vtodo("uid-differs", "Apple style"))
    assert "/dav/tasks/ABC-random-name.ics" in hrefs(propfind(api, "/dav/tasks/", "<d:getetag/>"))
    assert dav(api, "GET", "/dav/tasks/ABC-random-name.ics").status == 200


def test_folding_and_escaping():
    task = {"title": "é" * 60, "body": "line one\nline; two, three", "props": {"state": "todo"},
            "updated_at": "2026-10-18T10:00:00+00:00", "created_at": "2026-10-18T10:00:00+00:00"}
    text = brain_ical.calendar(task, "u1")
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    back = brain_ical.todo(text)
    assert back["title"] == "é" * 60 and back["body"] == "line one\nline; two, three"


def test_an_open_task_with_a_date_has_an_alarm(api):
    def served(task):
        return dav(api, "GET", f"/dav/tasks/{task['id']}.ics").body.decode()

    def add(**fields):
        return api.ok("POST", "/v1/tasks", body={"title": "Ring; the dentist", **fields})

    # A day has no time to ring at: 09:00 on it. A time rings when it comes.
    day = add(due="2026-12-01")
    text = served(day)
    assert alarms(text) == [("END", "PT9H", True)]
    assert "ACTION:DISPLAY" in text and "DESCRIPTION:Ring\\; the dentist" in text
    timed = add(scheduled="2026-12-01T14:30", due="2026-12-04")
    assert alarms(served(timed)) == [("START", "PT0S", True), ("END", "PT9H", True)]
    assert alarms(served(add(scheduled="2026-12-01T14:30", due="2026-12-01T14:30"))) == [("END", "PT0S", True)]
    assert alarms(served(add())) == []
    # A closed task reminds nobody.
    api.ok("PATCH", f"/v1/tasks/{day['id']}", body={"state": "done"})
    assert alarms(served(day)) == []

    # The alarm is made anew from the dates: a client that sends it back, in
    # brain's words or its own, has not given the task an alarm to keep.
    href = f"/dav/tasks/{timed['id']}.ics"
    assert dav(api, "PUT", href, served(timed), **{"If-Match": '"1"'}).status == 204
    assert "ical_extra" not in api.ok("GET", f"/v1/nodes/{timed['id']}")["props"]
    rewritten = re.sub(r"X-BRAIN-ALARM:default\r\n", "", served(timed)).replace("TRIGGER;RELATED=END:PT9H",
                                                                                 "TRIGGER;RELATED=END:PT540M")
    assert alarms(rewritten) == [("START", "PT0S", False), ("END", "PT540M", False)]
    assert dav(api, "PUT", href, rewritten).status == 204
    assert "ical_extra" not in api.ok("GET", f"/v1/nodes/{timed['id']}")["props"]
    api.ok("PATCH", f"/v1/tasks/{timed['id']}", body={"due": "2026-12-04T17:00", "scheduled": None})
    assert alarms(served(timed)) == [("END", "PT0S", True)], "the alarm follows the date"

    # An alarm that is not what brain would write is the client's, and stays.
    own = served(timed).replace("TRIGGER;RELATED=END:PT0S", "TRIGGER;RELATED=END:-PT30M").replace(
        "X-BRAIN-ALARM:default\r\n", "")
    assert dav(api, "PUT", href, own).status == 204
    assert alarms(served(timed)) == [("END", "-PT30M", False)]
    # So does one a client added more to.
    for n, more in enumerate(("X-WR-ALARMUID:1\r\n", "ACKNOWLEDGED:20261201T090000Z\r\n")):
        alarm = "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:x\r\nTRIGGER;RELATED=END:PT9H\r\n" + more + "END:VALARM\r\n"
        put = dav(api, "PUT", f"/dav/tasks/own-{n}.ics", vtodo(f"own-{n}", "Own alarm", "DUE;VALUE=DATE:20261201\r\n" + alarm))
        assert put.status == 201, more
        text = dav(api, "GET", f"/dav/tasks/own-{n}.ics").body.decode()
        assert alarms(text) == [("END", "PT9H", False)] and more in text


def test_the_dates_of_open_tasks_are_a_calendar(api):
    """A calendar app shows events: each date of an open task is one, read only."""
    def names(token="owner"):
        return {h.rsplit("/", 1)[1] for h in hrefs(propfind(api, "/dav/calendar/", "<d:getetag/>", token=token))[1:]}

    def event(task, which, token="owner"):
        return dav(api, "GET", f"/dav/calendar/{task['id']}-{which}.ics", token=token)

    def lines(text):
        _, root = brain_ical.parse_content(text)
        calendar, = root.children("VCALENDAR")
        event, = calendar.children("VEVENT")
        return {key: (params, value) for key, params, value, _ in event.properties()}

    before = names()
    task = api.ok("POST", "/v1/tasks", body={"title": "Dentist; bring the form", "body": "Room 2",
                                              "scheduled": "2026-12-01T14:30", "due": "2026-12-04", "recur": "+2w"})
    assert names() - before == {f"{task['id']}-scheduled.ics", f"{task['id']}-due.ics"}

    # A time is a short block at it, a day the whole day; the deadline says what it is.
    got = event(task, "scheduled")
    assert got.status == 200 and got.headers["ETag"] == '"1"' and "component=VEVENT" in got.headers["Content-Type"]
    at = lines(got.body.decode())
    assert at["UID"][1] == f"{task['id']}-scheduled" and at["SUMMARY"][1] == "Dentist\\; bring the form"
    assert at["DTSTART"] == ({}, "20261201T143000") and at["DURATION"][1] == "PT30M" and "DTEND" not in at
    assert at["DESCRIPTION"][1] == "Room 2" and at["RRULE"][1] == "FREQ=WEEKLY;INTERVAL=2"
    assert at["X-BRAIN-TASK"][1] == f"task:{task['number']}"
    by = lines(event(task, "due").body.decode())
    assert by["SUMMARY"][1] == "Due: Dentist\\; bring the form" and by["DTSTART"] == ({"VALUE": "DATE"}, "20261204")
    assert "DURATION" not in by and "DTEND" not in by
    # The task rings, in a task app: its events do not ring a second time.
    assert "VALARM" not in got.body.decode() + event(task, "due").body.decode()

    # One event when the two dates are the same moment; none without a date.
    same = api.ok("POST", "/v1/tasks", body={"title": "Same", "scheduled": "2026-12-02T09:00", "due": "2026-12-02T09:00"})
    undated = api.ok("POST", "/v1/tasks", body={"title": "Some day"})
    assert {n for n in names() if n.startswith((same["id"], undated["id"]))} == {f"{same['id']}-scheduled.ics"}
    assert event(same, "due").status == 404 and event(undated, "scheduled").status == 404
    assert dav(api, "GET", "/dav/calendar/not-an-event.ics").status == 404
    assert dav(api, "GET", f"/dav/calendar/{task['id']}.ics").status == 404

    # What a calendar app asks: every event in a time range, then those it lacks.
    query = dav(api, "REPORT", "/dav/calendar/",
                '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/>'
                '</d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
                '<c:time-range start="20261101T000000Z"/></c:comp-filter></c:comp-filter></c:filter>'
                "</c:calendar-query>", Depth="1")
    assert f"/dav/calendar/{task['id']}-due.ics" in hrefs(ET.fromstring(query.body))
    for collection, other in (("calendar", "VTODO"), ("tasks", "VEVENT")):
        nothing = dav(api, "REPORT", f"/dav/{collection}/",
                      '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/>'
                      f'</d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="{other}"/>'
                      "</c:comp-filter></c:filter></c:calendar-query>", Depth="1")
        assert hrefs(ET.fromstring(nothing.body)) == []
    multiget = dav(api, "REPORT", "/dav/calendar/",
                   '<c:calendar-multiget xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                   "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
                   f"<d:href>/dav/calendar/{task['id']}-due.ics</d:href><d:href>/dav/tasks/{task['id']}.ics</d:href>"
                   "</c:calendar-multiget>", Depth="1")
    tree = ET.fromstring(multiget.body)
    assert [d.text.count("BEGIN:VEVENT") for d in tree.iter(f"{C}calendar-data")] == [1]
    assert [s.text for s in tree.iter(f"{D}status") if "404" in s.text], "a task is no member of the calendar"

    # Read only: a date is changed on the task, and the calendar follows.
    tag = propfind(api, "/dav/calendar/", "<cs:getctag/>", depth="0").find(f".//{CS}getctag").text
    href = f"/dav/calendar/{task['id']}-scheduled.ics"
    moved = got.body.decode().replace("20261201T143000", "20261202T100000")
    for refused in (dav(api, "PUT", href, moved), dav(api, "PUT", "/dav/calendar/new.ics", moved),
                    dav(api, "PUT", f"/dav/calendar/{task['id']}.ics", vtodo("x", "As a task")),
                    dav(api, "DELETE", href)):
        assert refused.status == 403 and b"read only" in refused.body
    assert api.ok("GET", f"/v1/nodes/{task['id']}")["props"]["scheduled"] == "2026-12-01T14:30"
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"scheduled": "2026-12-02", "recur": None})
    moved = event(task, "scheduled")
    assert moved.headers["ETag"] == '"2"' and "DTSTART;VALUE=DATE:20261202" in moved.body.decode()
    assert "RRULE" not in moved.body.decode()
    assert propfind(api, "/dav/calendar/", "<cs:getctag/>", depth="0").find(f".//{CS}getctag").text != tag

    # A task that hides is hidden here too, and a closed one has left the calendar.
    api.ok("PATCH", f"/v1/tasks/{same['id']}", body={"add_tags": ["own"]})
    assert f"{same['id']}-scheduled.ics" in names() and f"{same['id']}-scheduled.ics" not in names("laptop")
    assert event(same, "scheduled", token="laptop").status == 404
    api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"state": "done"})
    assert not {n for n in names() if n.startswith(task["id"])} and event(task, "due").status == 404
    assert dav(api, "GET", f"/dav/tasks/{task['id']}.ics").status == 200
