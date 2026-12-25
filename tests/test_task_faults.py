"""Faults that a hunt through tasks, repeats, batches, the calendar face and the task importer found (0.25.0), and
what their repairs must not break."""

import json
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote

import brain_gate
import brain_task_import
import brain_tasks
import pytest
from test_caldav import alarms, dav, hrefs, propfind, vtodo


def add(api, title, token="owner", **fields):
    return api.ok("POST", "/v1/tasks", token=token, body={"title": title, **fields})


def change(api, task, **fields):
    return api.ok("PATCH", f"/v1/tasks/{task['id']}", body=fields)


def look(api, task):
    return api.ok("GET", f"/v1/nodes/{task['id']}")


def served(api, task):
    got = dav(api, "GET", f"/dav/tasks/{task['id']}.ics")
    assert got.status == 200
    return got.body.decode()


def send(api, task, text, **headers):
    return dav(api, "PUT", f"/dav/tasks/{task['id']}.ics", text, **headers)


def without(text, *names):
    """The task as an app sends it back that drops properties it does not know."""
    return "".join(line + "\r\n" for line in text.split("\r\n") if line and not line.startswith(names))


# --- the importer ---------------------------------------------------------------


class Client:
    """The importer's client, on the test service."""

    def __init__(self, api):
        self.api = api

    def call(self, method, path, query=None, body=None):
        if query:
            path += f"?scheme={query['scheme']}&value={quote(query['value'], safe='')}"
        response = self.api(method, path, body=body)
        if response.status >= 300:
            raise RuntimeError(f"HTTP {response.status}: {response.json()['error']}")
        return response.json()


def imported(api, *specs):
    return brain_task_import.run(Client(api), RuntimeError, [str(s) for s in specs], apply=True)


def test_a_hiding_tag_given_for_a_control_panel_file_hides_its_tasks(api, tmp_path):
    """`brain import-tasks tasks.json=prv` leaves the tasks open to every client: the tags are dropped."""
    file = tmp_path / "tasks.json"
    file.write_text(json.dumps([{"id": "hunt-1", "title": "Call the lawyer", "status": "backlog"}]))
    assert len(imported(api, f"{file}=prv")["added"]) == 1
    assert api("GET", "/v1/nodes/control-task:hunt-1", token="chatbots").status == 404


def test_two_org_headings_with_one_title_are_two_tasks(api, tmp_path):
    """The second of two headings with the same title is not imported, and is reported as already in brain."""
    file = tmp_path / "todo.org"
    file.write_text("* TODO Call the bank\nDEADLINE: <2026-10-20 Tue>\nabout the card\n"
                    "* TODO Call the bank\nDEADLINE: <2026-11-20 Fri>\nabout the mortgage\n")
    report = imported(api, file)
    kept = [t for t in api.ok("GET", "/v1/tasks?q=bank&limit=200")["tasks"] if t["title"] == "Call the bank"]
    assert len(kept) == 2 or report["invalid"] or report["differs"], report


def test_an_org_date_the_importer_cannot_read_is_reported(api, tmp_path):
    """A habit's deadline (.+2d/4d) is lost: the task comes in with no date and no repeat, and nobody is told."""
    file = tmp_path / "habits.org"
    file.write_text("* TODO Water the zinnias\nSCHEDULED: <2026-10-20 Tue .+2d/4d>\n")
    report = imported(api, file)
    task, = [t for t in api.ok("GET", "/v1/tasks?q=zinnias")["tasks"]] or [{"props": {}}]
    assert task["props"].get("scheduled") == "2026-10-20" or report["invalid"], (task["props"], report)


# --- the calendar face ------------------------------------------------------------


def test_a_control_character_in_one_task_does_not_break_the_list(api):
    """Text pasted from a terminal in one task makes the answer no XML, so no app gets any task."""
    task = add(api, "Read the build log", token="agents", body="\x1b[31merror\x1b[0m: no space left")
    try:
        query = ('<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/>'
                 '<c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR"/></c:filter></c:calendar-query>')
        answer = dav(api, "REPORT", "/dav/tasks/", query, Depth="1")
        assert answer.status == 207
        assert f"/dav/tasks/{task['id']}.ics" in hrefs(ET.fromstring(answer.body))
    finally:
        change(api, task, deleted=True)


def test_a_closing_time_that_is_none_does_not_break_the_list(api):
    """One closed task made with a `closed` that is no time makes both calendar lists answer 400 for every app."""
    made = api("POST", "/v1/tasks", token="agents", body={
        "title": "Closed long ago", "state": "done", "props": {"closed": "last week"}})
    if made.status == 400:
        return  # refused where the mistake is made
    try:
        answer = dav(api, "PROPFIND", "/dav/tasks/", Depth="0")
        listing = dav(api, "REPORT", "/dav/tasks/", '<c:calendar-query xmlns:c="urn:ietf:params:xml:ns:caldav"/>')
        assert (answer.status, listing.status) == (207, 207), (answer.body[:200], listing.body[:200])
    finally:
        change(api, made.json(), deleted=True)


def test_a_name_with_a_slash_can_be_fetched_as_listed(api):
    """A task whose UID holds a slash is listed under an address that answers 404."""
    assert dav(api, "PUT", "/dav/tasks/lists%2Fhome%2F7.ics", vtodo("lists/home/7", "Oil the gate")).status == 201
    href, = [h for h in hrefs(propfind(api, "/dav/tasks/", "<d:getetag/>")) if "home" in h]
    assert dav(api, "GET", href).status == 200, href


@pytest.mark.parametrize("before, status, after", [("todo", "IN-PROCESS", "next"), ("next", "NEEDS-ACTION", "todo")])
def test_a_task_started_or_stopped_in_an_app_changes(api, before, status, after):
    """Marked `in process` in an app that keeps brain's own lines, the task stays as it was."""
    task = add(api, "Paint the fence", state=before)
    text = served(api, task)
    old = {"todo": "NEEDS-ACTION", "next": "IN-PROCESS"}[before]
    assert send(api, task, text.replace(f"\r\nSTATUS:{old}", f"\r\nSTATUS:{status}"), **{"If-Match": '"1"'}).status == 204
    assert look(api, task)["props"]["state"] == after


def test_a_cancelled_task_done_in_an_app_is_done(api):
    """The same slip between the two closed states."""
    task = add(api, "Paint the shed", state="cancelled")
    text = served(api, task).replace("\r\nSTATUS:CANCELLED", "\r\nSTATUS:COMPLETED")
    assert send(api, task, text).status == 204
    assert look(api, task)["props"]["state"] == "done"


def test_an_app_that_drops_brains_lines_does_not_clear_who_it_waits_on(api):
    """A new title from an app that keeps no X- lines erases waiting_on."""
    task = add(api, "Sign the lease", state="waiting", waiting_on="Sam, for the keys")
    text = without(served(api, task), "X-BRAIN").replace("Sign the lease", "Sign the new lease")
    assert send(api, task, text, **{"If-Match": '"1"'}).status == 204
    now = look(api, task)
    assert (now["title"], now["props"]["state"]) == ("Sign the new lease", "waiting")
    assert now["props"].get("waiting_on") == "Sam, for the keys"


@pytest.mark.parametrize("recur", ["++1w", ".+3m"])
def test_an_app_that_drops_brains_lines_does_not_change_how_a_task_repeats(api, recur):
    """A new title from an app that keeps no X- lines turns `from completion` or `past today` into plain +N."""
    task = add(api, "Change the filter", due="2026-10-20", recur=recur)
    text = without(served(api, task), "X-BRAIN").replace("Change the filter", "Change the air filter")
    assert send(api, task, text, **{"If-Match": '"1"'}).status == 204
    assert look(api, task)["props"]["recur"] == recur


@pytest.mark.parametrize("field, first, newer", [
    ("due", "2026-10-20T10:00+02:00", "2026-11-03T10:00+02:00"),
    ("due", "2026-10-20T10:00:00", "2026-11-03T10:00"),
    ("body", "one\r\ntwo", "one\r\ntwo\r\nthree"),
])
def test_an_old_copy_does_not_undo_a_newer_change(api, field, first, newer):
    """A title changed offline on the phone puts back the date or text it had, over the newer one from the desk,
    when brain stores that date or text in a spelling the calendar format does not keep."""
    task = add(api, "Meet the builder", **{field: first})
    old = served(api, task)
    change(api, task, **{field: newer})
    assert send(api, task, old.replace("Meet the builder", "Meet the roofer"), **{"If-Match": '"1"'}).status == 204
    now = look(api, task)
    assert now["title"] == "Meet the roofer"
    assert (now["body"] if field == "body" else now["props"][field]) == newer


def test_an_old_copy_does_not_remove_an_alarm_set_since(api):
    """An alarm set on the tablet is gone after the phone, which had not seen it, sends a new title."""
    task = add(api, "Take the pills")
    alarm = "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER;VALUE=DATE-TIME:20270101T080000Z\r\nEND:VALARM\r\n"
    old = served(api, task)
    assert send(api, task, old.replace("END:VTODO", alarm + "END:VTODO"), **{"If-Match": '"1"'}).status == 204
    assert "20270101T080000Z" in served(api, task)
    assert send(api, task, old.replace("Take the pills", "Take the red pills"), **{"If-Match": '"1"'}).status == 204
    text = served(api, task)
    assert "Take the red pills" in text and "20270101T080000Z" in text


def test_giving_a_day_a_time_in_an_app_moves_the_alarm(api):
    """A task due on a day gets a time in an app that writes alarms its own way: brain's 09:00 alarm stays as nine
    hours after the due time, and there is none at the due time."""
    task = add(api, "Ring the school", due="2026-12-01")
    text = without(served(api, task), "X-BRAIN")
    assert alarms(text) == [("END", "PT9H", False)]
    timed = text.replace("DUE;VALUE=DATE:20261201", "DUE:20261201T140000")
    assert send(api, task, timed, **{"If-Match": '"1"'}).status == 204
    assert look(api, task)["props"]["due"] == "2026-12-01T14:00"
    assert [(related, trigger) for related, trigger, _ in alarms(served(api, task))] == [("END", "PT0S")]


def test_an_occurrence_done_at_the_desk_and_on_the_phone_is_done_once(api):
    """Ticked off at the desk and on the offline phone, a weekly task skips a week."""
    task = add(api, "Put the bins out", due="2026-10-20", recur="+1w")
    old = served(api, task)
    assert change(api, task, state="done")["props"]["due"] == "2026-10-27"
    done = without(old, "X-BRAIN-STATE").replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED")
    assert send(api, task, done, **{"If-Match": '"1"'}).status in (204, 409, 412)
    assert look(api, task)["props"]["due"] == "2026-10-27"


def test_one_occurrence_done_in_an_app_is_not_lost_in_silence(api):
    """An app that completes one occurrence of a series (a second VTODO with RECURRENCE-ID) is told 204, and
    nothing is recorded."""
    task = add(api, "Sweep the yard", scheduled="2026-10-20", recur="+1w")
    one = (f"BEGIN:VTODO\r\nUID:{task['id']}\r\nRECURRENCE-ID;VALUE=DATE:20261020\r\nDTSTART;VALUE=DATE:20261020\r\n"
           "SUMMARY:Sweep the yard\r\nSTATUS:COMPLETED\r\nEND:VTODO\r\n")
    put = send(api, task, served(api, task).replace("END:VCALENDAR", one + "END:VCALENDAR"), **{"If-Match": '"1"'})
    assert put.status >= 400 or look(api, task)["props"]["scheduled"] == "2026-10-27", put.status


def test_a_title_of_two_lines_from_an_app_is_taken(api):
    """A task whose title has a line break on the phone is refused with 400 at each sync and never arrives."""
    put = dav(api, "PUT", "/dav/tasks/two-lines.ics", vtodo("two-lines", "Buy milk\\nand eggs"))
    assert put.status == 201, put.body


# --- merging over the API ----------------------------------------------------------


def test_a_tag_added_against_an_older_revision_is_added(api):
    """`brain task set REF --base-revision 1 -t home` answers with success and adds nothing."""
    task = add(api, "Sort the post", tags=["home"])
    change(api, task, remove_tags=["home"])
    assert change(api, task, base_revision=1, add_tags=["home"])["tags"] == ["home"]


def test_tags_added_by_two_writers_do_not_clash(api):
    """Two writers each add a tag; both are kept, and the second is told that the tags clash."""
    task = add(api, "Sort the drawer", tags=["home"])
    change(api, task, add_tags=["phone"])
    answer = change(api, task, base_revision=1, add_tags=["errand"])
    assert answer["tags"] == ["errand", "home", "phone"] and answer["clashes"] == []


# --- time -------------------------------------------------------------------------


def test_a_line_of_dashes_in_a_checklist_is_read_in_time():
    """A 16 KB line `- - - - … a` in a repeating task stops the whole server for seconds when the task is completed,
    and four times as long for each doubling."""
    start = time.process_time()
    brain_tasks.reset_checklist("- [x] step\n\n" + "- " * 8000 + "a")
    assert time.process_time() - start < 1


def test_a_waiting_task_holds_a_command_run_by_monitor(monkeypatch):
    """Claude Code's Monitor tool runs a shell command too, and the gate lets it through while the task waits."""
    monkeypatch.setattr(brain_gate.brain_format, "waits", lambda task: "waits")
    monkeypatch.setattr(brain_gate.brain_format, "freed_by", lambda task: "")
    task, command = {"title": "Ship it", "may": "wait"}, {"command": "make deploy"}
    assert brain_gate.refusal(task, "Bash", command) is not None
    assert brain_gate.refusal(task, "Monitor", command) is not None


def test_an_all_day_due_date_beside_an_hourly_repeat_is_one_event(api):
    """The all-day event of a due date that does not move is served as repeating every six hours, which no
    all-day event can (RFC 5545, 3.3.10)."""
    task = add(api, "Give the dog its drops", scheduled="2026-10-20T08:00", due="2026-10-25", recur="+6h")
    event = dav(api, "GET", f"/dav/calendar/{task['id']}-due.ics").body.decode()
    assert "DTSTART;VALUE=DATE:20261025" in event and "FREQ=HOURLY" not in event, event


# --- one occurrence, completed twice ---

def test_two_writers_with_one_revision_complete_one_occurrence(api):
    """Two agents close what both read at revision 1, and a week is skipped."""
    task = add(api, "Water the hedge", due="2026-10-20", recur="+1w")
    for _ in range(2):
        change(api, task, base_revision=1, state="done")
    assert look(api, task)["props"]["due"] == "2026-10-27"


def test_two_writers_complete_one_listed_date(api):
    """A date list promises that no date is skipped; here Oct 8 is."""
    task = add(api, "Choir", scheduled="2030-10-01", recur="dates:2030-10-01,2030-10-08,2030-10-15")
    for _ in range(2):
        change(api, task, base_revision=1, state="done")
    assert look(api, task)["props"]["scheduled"] == "2030-10-08"


# --- an app's own time zone ---

def test_an_app_that_writes_its_own_zone_moves_no_time(api):
    """The app sends the same moment in its own zone with a new title, and the task moves by four hours."""
    task = add(api, "Call the office", due="2026-10-20T10:00+02:00")
    text = served(api, task).replace("DUE:20261020T080000Z", "DUE;TZID=America/New_York:20261020T040000")
    assert send(api, task, text.replace("Call the office", "Call the head office"), **{"If-Match": '"1"'}).status == 204
    due = datetime.fromisoformat(look(api, task)["props"]["due"].replace("Z", "+00:00"))
    assert due == datetime(2026, 10, 20, 8, tzinfo=timezone.utc)


# --- several tasks in one file ---

def test_the_series_is_read_when_its_exception_comes_first(api):
    """The moved occurrence is taken for the whole series: title, date and repeat of the task are lost."""
    task = add(api, "Sweep the yard", scheduled="2026-10-20", recur="+1w")
    one = (f"BEGIN:VTODO\r\nUID:{task['id']}\r\nRECURRENCE-ID;VALUE=DATE:20261027\r\nDTSTART;VALUE=DATE:20261029\r\n"
           "SUMMARY:Sweep the yard, late\r\nEND:VTODO\r\n")
    text = served(api, task).replace("BEGIN:VTODO", one + "BEGIN:VTODO", 1)
    put = send(api, task, text, **{"If-Match": '"1"'})
    now = look(api, task)
    assert put.status >= 400 or (now["title"], now["props"].get("scheduled"), now["props"].get("recur")) == (
        "Sweep the yard", "2026-10-20", "+1w"), (put.status, now["title"], now["props"])


def test_a_file_of_several_tasks_is_imported_whole(api, tmp_path):
    """The second task of an .ics file is dropped and the report does not say so."""
    file = tmp_path / "list.ics"
    file.write_text(vtodo("several-1", "Several one").replace("END:VCALENDAR\r\n", "")
                    + "BEGIN:VTODO\r\nUID:several-2\r\nSUMMARY:Several two\r\nEND:VTODO\r\nEND:VCALENDAR\r\n")
    report = brain_task_import.run(Client(api), RuntimeError, [str(file)], apply=True)
    assert len(report["added"]) == 2 or report["invalid"], report


# --- tags against an older revision ---

def test_a_tag_taken_off_against_an_older_revision_is_taken_off(api):
    """The answer is a success and the tag is still there."""
    task = add(api, "Sort the shed")
    change(api, task, add_tags=["home"])
    assert change(api, task, base_revision=1, remove_tags=["home"])["tags"] == []


# --- dates and numbers out of bounds ---

@pytest.mark.parametrize("due", ["9999-12-31T23:30-05:00", "0001-01-01T00:30+05:00"])
def test_a_date_at_the_end_of_time_does_not_break_the_lists(api, due):
    """One such date, from any token that may add tasks, and both calendar lists answer 500 to everybody who sees it."""
    made = api("POST", "/v1/tasks", token="agents", body={"title": "Far away", "due": due})
    if made.status == 400:
        return
    try:
        query = ('<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>'
                 "<c:calendar-data/></d:prop></c:calendar-query>")
        assert [dav(api, "REPORT", f"/dav/{name}/", query).status for name in ("tasks", "calendar")] == [207, 207]
    finally:
        change(api, made.json(), deleted=True)


@pytest.mark.parametrize("line", ["PRIORITY:²", "PRIORITY:" + "9" * 5000,
                                  "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:PT" + "9" * 5000 + "S\r\nEND:VALARM"])
def test_a_number_that_is_none_is_the_callers_mistake(api, line):
    """The app gets a 500 for its own bad line."""
    assert dav(api, "PUT", "/dav/tasks/number.ics", vtodo("number", "Odd number", line + "\r\n")).status < 500


# --- deep lists ---

def test_blank_lines_under_a_deep_list_are_read_in_time():
    """12 KB: each blank line walks through all the open lists."""
    start = time.process_time()
    brain_tasks.reset_checklist("- [x] step\n\n" + "+ " * 4000 + "\n" * 4000)
    assert time.process_time() - start < 1


# --- a token for tasks, deleted and renamed tasks ---

def test_a_token_for_tasks_reads_no_note(api):
    """It may not read the note (403), but the task list and a refusal give it the note's id and title."""
    task = add(api, "Build the engine", tags=["prv"])
    note = api.ok("POST", "/v1/nodes", token="agents", body={
        "kind": "note", "title": "Engine works after the gasket swap", "body": "All of it.",
        "tags": ["closing-record", "prv"], "links": [{"type": "about", "to": task["id"]}]})
    assert api("GET", f"/v1/nodes/{note['id']}", token="tasks").status == 403
    listed = api.ok("GET", "/v1/tasks?q=engine", token="tasks")
    refused = api("PATCH", f"/v1/tasks/{task['id']}", token="tasks", body={"state": "next"})
    held = next(t for t in listed["tasks"] if t["id"] == task["id"])
    assert held["may"] == "wait" and refused.status == 409
    for answer in (json.dumps(listed), refused.body.decode()):
        assert note["id"] not in answer and "gasket" not in answer


def test_an_old_copy_does_not_bring_back_a_deleted_task(api):
    """If-Match names a state that is gone; RFC 9110 13.1.1 wants a 412."""
    task = add(api, "Sell the bike")
    old = served(api, task)
    change(api, task, deleted=True)
    put = send(api, task, old.replace("Sell the bike", "Sell the old bike"), **{"If-Match": '"1"'})
    assert put.status == 412 and look(api, task)["deleted_at"]


def test_a_task_moved_to_another_name_is_kept(api):
    """An app that renames by PUT and DELETE deletes the task; RFC 4791 5.3.2.1 has the PUT refused."""
    text = vtodo("renamed-1", "Mend the net")
    assert dav(api, "PUT", "/dav/tasks/renamed-1.ics", text).status == 201
    if dav(api, "PUT", "/dav/tasks/other-name.ics", text).status < 300:
        assert dav(api, "DELETE", "/dav/tasks/renamed-1.ics").status == 204
        assert dav(api, "GET", "/dav/tasks/other-name.ics").status == 200


# --- what the repairs leave as it was ---

@pytest.mark.parametrize("recur, dates", [("+1w", {"due": "2026-10-20"}), ("+1w", {"scheduled": "2026-10-20"}),
                                          ("+6h", {"due": "2026-10-20T08:00"})])
@pytest.mark.parametrize("match", [{"If-Match": '"1"'}, {}])
def test_a_late_completion_of_the_present_occurrence_counts(api, recur, dates, match):
    """Done on the phone while somebody at the desk changed something else."""
    task = add(api, "Wash the car", recur=recur, **dates)
    old = served(api, task)
    change(api, task, priority="A")
    assert send(api, task, old.replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED"), **match).status == 204
    now = look(api, task)["props"]
    assert "last_done" in now and now["state"] == "todo" and {k: now[k] for k in dates} != dates


def test_a_late_completion_of_a_postponed_occurrence_counts(api):
    task = add(api, "Clean the oven", due="2026-10-20", recur="+1w")
    old = served(api, task)
    change(api, task, due="2026-10-22")
    assert send(api, task, old.replace("STATUS:NEEDS-ACTION", "STATUS:COMPLETED"), **{"If-Match": '"1"'}).status == 204
    assert look(api, task)["props"]["due"] == "2026-10-29"


@pytest.mark.parametrize("keeps", [True, False])
def test_an_app_clears_fields_and_changes_a_repeat_on_purpose(api, keeps):
    """With brain's own lines or without them."""
    task = add(api, "Descale the kettle", due="2026-10-20", scheduled="2026-10-19", recur=".+3m", priority="A",
               body="Vinegar", tags=["kitchen"])
    text = served(api, task) if keeps else without(served(api, task), "X-BRAIN")
    four = text.replace("INTERVAL=3", "INTERVAL=4")
    assert send(api, task, four, **{"If-Match": '"1"'}).status == 204
    assert look(api, task)["props"]["recur"] == "+4m"
    bare = without(text, "RRULE", "X-BRAIN-RECUR", "DUE", "PRIORITY", "DESCRIPTION:Vinegar", "CATEGORIES")
    assert send(api, task, bare, **{"If-Match": '"1"'}).status == 204
    now = look(api, task)
    assert (now["body"], now["tags"]) == (None, [])
    assert not {"due", "recur", "priority"} & {*now["props"]} and now["props"]["scheduled"] == "2026-10-19"


def test_who_it_waits_on_can_be_changed_in_an_app(api):
    task = add(api, "Get the permit", state="waiting", waiting_on="Sam")
    text = served(api, task).replace("X-BRAIN-WAITING-ON:Sam", "X-BRAIN-WAITING-ON:Kim")
    assert send(api, task, text, **{"If-Match": '"1"'}).status == 204
    assert look(api, task)["props"]["waiting_on"] == "Kim"


@pytest.mark.parametrize("closed", ["2026-10-01T12:00:00.123Z", "2026-10-01T12:00", "2026-10-01"])
def test_an_import_may_give_the_usual_spellings_of_a_closing_time(api, closed):
    """JavaScript's, Org's and a day."""
    task = add(api, "Closed before", state="done", props={"closed": closed})
    assert dav(api, "GET", f"/dav/tasks/{task['id']}.ics").status == 200


def test_a_deleted_task_can_be_made_again_under_its_name(api):
    text = vtodo("again-1", "Fly the kite")
    assert dav(api, "PUT", "/dav/tasks/again-1.ics", text).status == 201
    assert dav(api, "DELETE", "/dav/tasks/again-1.ics").status == 204
    assert dav(api, "PUT", "/dav/tasks/again-1.ics", text, **{"If-None-Match": "*"}).status in (201, 204)
    assert dav(api, "GET", "/dav/tasks/again-1.ics").status == 200


def test_a_series_can_be_ended_against_an_older_revision(api):
    """Closing and taking the repeat away means the end, whoever completed an occurrence since."""
    task = add(api, "Feed the neighbour's cat", due="2026-10-20", recur="+1w")
    change(api, task, state="done")
    change(api, task, base_revision=1, state="done", recur=None)
    now = look(api, task)["props"]
    assert now["state"] == "done" and "recur" not in now
