"""The command line against the test service: task verbs, the one-time
import of every old task store, and the Org export."""

import json
import os
import pty
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import SRC, secret
from test_projection import project

ORG_TODO = """\
#+TITLE: todo
* Inbox
** TODO [#A] Renew passport :admin:
DEADLINE: <2026-11-01 Sun> SCHEDULED: <2026-10-20 Tue 09:30>
:PROPERTIES:
:CREATED: [2026-10-01 Thu 10:00]
:END:
Bring the old one.
** WAITING Hear back from landlord
** DONE Pay rent
CLOSED: [2026-10-01 Thu 09:00] DEADLINE: <2026-10-01 Thu +1m>
* Notes
Not a task.
** Plain heading
"""

PUBLIC_INBOX = """\
* TODO Water plants
SCHEDULED: <2026-10-19 Mon .+3d>
:PROPERTIES:
:ID: 6f1c0d6e-public-1
:END:
* TODO Buy stamps
:PROPERTIES:
:ID: 6f1c0d6e-public-2
:END:
"""

WORK_INBOX = """\
* Inbox
** Look into PDF cards
:PROPERTIES:
:CREATED: [2026-10-15 Thu 10:00]
:END:
"""

CLI = f"import sys; sys.path.insert(0, {str(SRC)!r}); import brain_cli; brain_cli.main()"
# An editor for `brain new` and `brain edit`: it reports what it was given in $SEEN, changes the record
# $MEANWHILE if set (as another writer would while the file is open), and leaves $WRITE in the file.
EDITOR = """\
import json, os, sys, urllib.request
path = sys.argv[1]
with open(path, encoding="utf-8", newline="") as file:
    text = file.read()
with open(os.environ["SEEN"], "w") as seen:
    json.dump({"text": text, "path": path, "mode": os.stat(path).st_mode & 0o777,
               "dir_mode": os.stat(os.path.dirname(path)).st_mode & 0o777}, seen)
if os.environ.get("MEANWHILE"):
    with open(os.environ["BRAIN_TOKEN_FILE"]) as token:
        request = urllib.request.Request(
            os.environ["BRAIN_URL"] + "/v1/nodes/" + os.environ["MEANWHILE"], method="PATCH",
            data=json.dumps({"title": "Changed meanwhile"}).encode(),
            headers={"Authorization": "Bearer " + token.read().strip(), "Content-Type": "application/json"})
    urllib.request.urlopen(request).read()
with open(path, "w", encoding="utf-8", newline="") as file:
    file.write(os.environ["WRITE"])
"""

RADICALE = """\
BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VTODO\r\nUID:{uid}\r\nSUMMARY:{summary}\r\n{extra}END:VTODO\r\nEND:VCALENDAR\r\n"""


@pytest.fixture
def brain(service, cluster, tmp_path):
    def run(*args, check=True, text=True, input=None, token="owner"):
        token = cluster["root"] / f"{token}.token"
        env = {**os.environ, "BRAIN_URL": service, "BRAIN_TOKEN_FILE": str(token), "BRAIN_AGENT": "1",
               "PYTHONPATH": str(SRC)}
        done = subprocess.run([sys.executable, "-I", "-c", CLI, *args], capture_output=True, text=text, env=env,
                              cwd=tmp_path, input=input)
        if check:
            assert done.returncode == 0, done.stderr
        return done
    return run


def test_a_task_is_named_by_its_number_alone(api, brain):
    task = api.ok("POST", "/v1/tasks", body={"title": "Shown by number", "tags": ["prv"]})
    assert brain("show", task["number"]).stdout == brain("show", f"task:{task['number']}").stdout
    brain("task", "done", task["number"], token="tasks")
    assert json.loads(brain("--json", "show", task["number"]).stdout)["props"]["state"] == "done"
    # A number tells no more of a hidden task than its identifier does.
    hidden = brain("show", task["number"], token="chatbots", check=False)
    assert hidden.returncode == 1
    assert hidden.stderr == f"brain: no node with identifier task:{task['number']} within your clearance (HTTP 404)\n"


@pytest.mark.parametrize("ref", ["20261220", "20261220-1947", "0198c", "notes"])
def test_a_wrong_id_is_answered_with_the_forms_an_id_takes(brain, ref):
    refused = brain("show", ref, check=False)
    assert refused.returncode == 1
    if len(ref) == 8:  # as the end of an id
        assert f"no node {ref} within your clearance (HTTP 404)" in refused.stderr
    else:
        assert "YYYYMMDD-HHMMSS" in refused.stderr and "last 8 hex digits" in refused.stderr
    refused = brain("zoom", ref, check=False)
    assert refused.returncode == 1 and "is not a block" in refused.stderr and "like 16-31" in refused.stderr


@pytest.fixture
def editing(service, cluster, tmp_path):
    """editing(*args, write=TEXT, token=LABEL, **env) runs the command line on a terminal, with EDITOR as
    the editor, and returns (exit status, what it printed on the terminal and on stderr, what the editor saw)."""
    (tmp_path / "editor.py").write_text(EDITOR)

    def run(*args, write, token="owner", **env):
        (tmp_path / f"{token}.token").write_text(secret(token))
        seen = tmp_path / "seen.json"
        seen.unlink(missing_ok=True)
        env = {**os.environ, "BRAIN_URL": service, "BRAIN_TOKEN_FILE": str(tmp_path / f"{token}.token"),
               "BRAIN_AGENT": "1",
               "VISUAL": f"{sys.executable} -I {tmp_path / 'editor.py'}", "EDITOR": "false",
               "XDG_STATE_HOME": str(tmp_path / "state"), "BRAIN_NOTE_TAGS": "", "SEEN": str(seen),
               "WRITE": write, **env}
        controller, terminal = pty.openpty()
        process = subprocess.Popen([sys.executable, "-I", "-c", CLI, *args], stdin=terminal, stdout=terminal,
                                   stderr=subprocess.PIPE, env=env, cwd=tmp_path)
        os.close(terminal)
        printed = b""
        while True:
            try:
                chunk = os.read(controller, 4096)
            except OSError:  # EIO once every writer to the terminal has gone
                break
            if not chunk:
                break
            printed += chunk
        os.close(controller)
        errors = process.stderr.read().decode()
        process.wait()
        output = printed.decode().replace("\r\n", "\n") + errors
        return process.returncode, output, json.loads(seen.read_text()) if seen.exists() else None
    return run


def test_done_reports_end_of_list(brain):
    task = json.loads(brain("--json", "task", "add", "last round", "--scheduled", "2027-01-09",
                            "--recur", "dates:2027-01-09").stdout)
    assert "date list ended" in brain("task", "done", task["id"]).stdout


def test_task_verbs(brain, api):
    start = api.ok("GET", "/v1/changes?after=now")["cursor"]
    out = json.loads(brain("--json", "task", "add", "Fix", "the", "bike", "--due", "2026-10-22", "-t", "home",
                           "-t", "cli").stdout)
    ref = f"task:{out['number']}"
    assert out["title"] == "Fix the bike" and out["tags"] == ["cli", "home"]
    assert ref in brain("agenda", "--from", "2026-10-18", "--tag", "cli").stdout
    assert ":bike:cli:" in brain("task", "set", ref, "-t", "bike", "--untag", "home").stdout
    assert brain("search", ref).stdout.startswith(ref)
    assert "[A]" in brain("task", "set", ref, "-p", "A", "--due", "none").stdout
    assert "done" in brain("task", "done", ref).stdout
    assert "no tasks" in brain("tasks", "--tag", "cli").stdout
    assert "Fix the bike" in brain("tasks", "--tag", "cli", "--state", "done").stdout
    assert "Fix the bike" in brain("tasks", "tag:bike", "and", "not", "tag:home", "--state", "all").stdout
    assert "no tasks" in brain("tasks", "tag:bike", "tag:home", "--state", "all").stdout
    changes = brain("changes", "--after", str(start), "--kind", "task")
    assert ref in changes.stdout and "Fix the bike" in changes.stdout and "cursor" in changes.stderr


def test_task_checklist_attach_apply_and_warning(api, brain):
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Reusable steps", "body": "- [X] first"})
    task = json.loads(brain("--json", "task", "add", "Work", "--checklist-source", note["id"]).stdout)
    assert task["body"] == "- [ ] first"
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"body": "- [ ] second"})
    assert json.loads(brain("--json", "task", "set", task["id"], "--apply-checklist").stdout)["body"] == "- [ ] second"
    api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"deleted": True})
    assert "checklist source unavailable" in brain("task", "set", task["id"], "--apply-checklist").stdout


def test_batch_schedules_and_checklist_commands(brain, api):
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Batch steps", "body": "- [x] Inspect"})
    note_path = f"/v1/nodes/{note['id']}"
    dates = "dates:2026-12-29,2026-12-31"
    ref = "client:batch-listed"

    def batch(lines):
        return brain("task", "batch", input=lines).stdout

    def saved():
        return api.ok("GET", f"/v1/nodes/{ref}")

    batch(f"add Rounds --client-id batch-listed --scheduled 2026-12-29 --recur thu,tue "
          f"--checklist-source {note['id']}\n")
    task = saved()
    assert (task["props"]["recur"], task["body"]) == ("thu,tue", "- [ ] Inspect")
    api.ok("PATCH", note_path, body={"body": "- [x] Calibrate"})
    batch(f"set {ref} --recur {dates} --apply-checklist\n")
    task = saved()
    assert (task["props"]["recur"], task["body"]) == (dates, "- [ ] Calibrate")

    batch(f"set {ref} --checklist-source none\n")
    api.ok("PATCH", note_path, body={"body": "- [ ] Replace"})
    assert "checklist source unavailable" in batch(f"set {ref} --apply-checklist\n")
    assert saved()["body"] == "- [ ] Calibrate"
    batch(f"set {ref} --checklist-source {note['id']}\ndone {ref}\n")
    task = saved()
    assert (task["props"]["scheduled"], task["body"]) == ("2026-12-31", "- [ ] Replace")
    assert "date list ended" in batch(f"done {ref}\n")


def test_batch_retry_does_not_change_the_existing_checklist_binding(brain, api):
    def source(title):
        return api.ok("POST", "/v1/nodes", body={"kind": "note", "title": title, "body": f"- [ ] {title}"})

    first, other = source("First batch source"), source("Other batch source")
    def add(note):
        return brain("task", "batch", input=f"add Retry --client-id batch-binding --checklist-source {note['id']}\n")

    add(first)
    assert "existing" in add(other).stdout
    api.ok("PATCH", f"/v1/nodes/{first['id']}", body={"body": "- [ ] Still attached"})
    task = api.ok("PATCH", "/v1/tasks/client:batch-binding", body={"apply_checklist": True})
    assert task["body"] == "- [ ] Still attached"


def test_task_only_add_with_empty_client_id(brain):
    task = json.loads(brain("--json", "task", "add", "Unkeyed task", "--client-id", "", token="tasks").stdout)
    assert task["title"] == "Unkeyed task"


def test_task_batch_mixed_file(brain, api, tmp_path):
    def new(title):
        return api.ok("POST", "/v1/tasks", body={"title": title})["id"]

    first, second = new("Schedule first"), new("Schedule second")
    path = tmp_path / "week"
    path.write_text(f'# plan\nadd "Write #1" --client-id mixed-create -p A --tag week49\n\n'
                    f'set {first} --scheduled 2026-12-03\nset {second} --scheduled 2026-12-04\n'
                    f'done {first} {second} --cancel\n', newline="\r\n")
    out = json.loads(brain("--json", "task", "batch", str(path)).stdout)
    assert [r["line"] for r in out["results"]] == [2, 4, 5, 6, 6]
    made = api.ok("GET", "/v1/nodes/client:mixed-create")
    assert (made["title"], made["props"]["priority"], made["tags"]) == ("Write #1", "A", ["week49"])
    for ref, day in [(first, "03"), (second, "04")]:
        props = api.ok("GET", f"/v1/nodes/{ref}")["props"]
        assert (props["state"], props["scheduled"]) == ("cancelled", f"2026-12-{day}")


def test_task_batch_retry_after_reorder_and_insert(brain, api):
    cmd = ("--json", "task", "batch", "--client-id", "cli-retry")
    a = 'add "Same title" --scheduled 2026-12-01 -t cli-retry\n'
    b = a.replace("12-01", "12-02")
    c = a.replace("12-01", "12-03")
    before = json.loads(brain(*cmd, "-", input=a + b).stdout)["results"]
    after = json.loads(brain(*cmd, input=b + c + a).stdout)["results"]
    assert [r["status"] for r in after] == ["existing", "created", "existing"]
    assert [r["number"] for r in before] == [after[2]["number"], after[0]["number"]]
    assert len(api.ok("GET", "/v1/tasks?tag=cli-retry")["tasks"]) == 3


def test_task_batch_identical_adds_share_one_task(brain, api):
    line = 'add "Same fields twice" -t cli-identical\n'
    out = json.loads(brain("--json", "task", "batch", "--client-id", "cli-identical", input=line * 2).stdout)
    first, second = out["results"]
    assert [(r["line"], r["status"]) for r in (first, second)] == [(1, "created"), (2, "existing")]
    assert first["number"] == second["number"]
    assert [t["number"] for t in api.ok("GET", "/v1/tasks?tag=cli-identical")["tasks"]] == [first["number"]]


def test_task_batch_explicit_empty_client_id_does_not_inherit(brain):
    result = brain("task", "batch", "--client-id", "cli-empty-id", "--dry-run",
                   input='# explicit empty id\nadd "Not derived" --client-id ""\n', check=False)
    assert result.returncode != 0 and "line 2:" in result.stderr and "client_id" in result.stderr


@pytest.mark.parametrize("bad", [b"add A\radd B\n", b"# ignored\radd B\n", b"add A\r", b"add A\r\r\n"])
def test_task_batch_refuses_bare_carriage_return(brain, bad):
    result = brain("task", "batch", "--dry-run", "--client-id", "cli-cr",
                   input=b"# valid CRLF\r\n\n" + bad, text=False, check=False)
    assert result.returncode != 0 and b"line 3:" in result.stderr
    assert b"CR" in result.stderr or b"carriage return" in result.stderr


def test_task_batch_stdin_cannot_also_supply_a_body(brain):
    result = brain("task", "batch", "-", "--dry-run", "--client-id", "cli-stdin",
                   input="# plan\nadd Bad --body-file -\n", check=False)
    assert result.returncode != 0 and "line 2:" in result.stderr and "--body-file -" in result.stderr


def test_task_batch_file_can_use_stdin_for_only_one_body(brain, api, tmp_path):
    plan = tmp_path / "plan"
    plan.write_text("add First --client-id cli-stdin-body --body-file -\n")
    text = "notes from stdin\nsecond line\n"
    brain("task", "batch", str(plan), input=text)
    assert api.ok("GET", "/v1/nodes/client:cli-stdin-body")["body"] == text

    plan.write_text("add Second --client-id cli-reused-stdin --body-file -\n# unrelated line\n"
                    "set client:cli-stdin-body --body-file -\n")
    result = brain("task", "batch", str(plan), input=text, check=False)
    assert result.returncode != 0 and "line 3:" in result.stderr and "--body-file -" in result.stderr
    assert api("GET", "/v1/nodes/client:cli-reused-stdin").status == 404


@pytest.mark.parametrize("body_file", ["missing-notes", "-"])
def test_task_batch_limits_expanded_operations_before_reading_bodies(tmp_path, monkeypatch, body_file):
    from io import StringIO
    from unittest.mock import Mock

    import brain_cli

    client = Mock()
    client.call.return_value = {"results": []}
    monkeypatch.setattr(brain_cli, "Client", lambda owner: client)
    monkeypatch.chdir(tmp_path)
    stdin = StringIO("body from stdin")
    monkeypatch.setattr(sys, "stdin", stdin)
    path = tmp_path / "plan"
    monkeypatch.setattr(sys, "argv", ["brain", "--json", "task", "batch", str(path)])
    at_limit = f"add First --body-file {body_file}\ndone" + " task:20261201-151207" * 499
    path.write_text(at_limit + " task:20261201-151208\n")
    with pytest.raises(SystemExit) as refusal:
        brain_cli.main()
    error = str(refusal.value)
    assert "500" in error and "operation" in error and "line " not in error
    client.call.assert_not_called()
    assert stdin.tell() == 0

    (tmp_path / "missing-notes").write_text("body from file")
    path.write_text(at_limit + "\n")
    brain_cli.main()
    client.call.assert_called_once()
    operations = client.call.call_args.kwargs["body"]["operations"]
    assert len(operations) == 500
    assert operations[0]["body"] == ("body from stdin" if body_file == "-" else "body from file")


def test_task_batch_reports_clash_field_without_body_values(brain, api):
    base, other, incoming = "original text", "concurrent text", "incoming text"
    task = api.ok("POST", "/v1/tasks", body={"title": "Batch merge", "body": base})
    changed = api.ok("PATCH", f"/v1/tasks/{task['id']}", body={"body": other})
    report = brain("task", "batch",
                   input=f"set task:{task['number']} --base-revision {task['revision']} "
                         f"--expect-revision {changed['revision']} --body '{incoming}'\n")
    assert "clashes: body" in report.stdout
    assert all(value not in report.stdout + report.stderr for value in (base, other, incoming))


@pytest.mark.parametrize("bad,reason", [
    ('add "unfinished', "quotation"), ("set TASK_REF --due", "--due"),
    ("add unkeyed", "client"), ("set TASK_REF --due nonsense", "date"),
    ("add With-notes --body-file missing-task-body", "missing-task-body"),
])
def test_task_batch_reports_source_line(brain, api, bad, reason):
    # Use an actual task so the date, not the reference, fails validation.
    task = api.ok("POST", "/v1/tasks", body={"title": "Check batch diagnostics"})
    command = bad.replace("TASK_REF", f"task:{task['number']}")
    result = brain("task", "batch", input=f"add First --client-id cli-bad\n# a comment\n\n{command}\n",
                   check=False)
    assert result.returncode != 0 and "line 4" in result.stderr and reason in result.stderr.lower()
    assert api("GET", "/v1/nodes/client:cli-bad").status == 404


def test_task_batch_empty_and_preview(brain, api):
    out = json.loads(brain("--json", "task", "batch", input="# nothing planned\n\n").stdout)
    assert out["results"] == []
    report = brain("task", "batch", "--dry-run", input="\nadd Tentative --client-id cli-preview\n")
    assert "line 2" in report.stdout and "would create" in report.stdout and "Tentative" in report.stdout
    assert api("GET", "/v1/nodes/client:cli-preview").status == 404


@pytest.mark.parametrize("as_json,override,project", [
    (False, None, True), (True, None, False),
    (False, "--no-projections", False), (True, "--projections", True),
])
def test_agenda_projection_modes(api, brain, as_json, override, project):
    tag = f"cli-agenda-{'json' if as_json else 'text'}-{'on' if project else 'off'}"
    task = api.ok("POST", "/v1/tasks", body={"title": "Weekly service", "scheduled": "2026-10-18",
                                            "recur": "+1w", "tags": [tag]})
    flags = ["--json"] if as_json else []
    args = [override] if override else []
    out = brain(*flags, "agenda", "--from", "2026-10-18", "--days", "8", "--tag", tag, *args).stdout
    if as_json:
        rows = [(day["date"], row["id"], row["number"], row.get("projected", False))
                for day in json.loads(out)["dated"] for row in day["tasks"]]
        expected = [("2026-10-18", task["id"], task["number"], False)]
        if project:
            expected.append(("2026-10-25", task["id"], task["number"], True))
        assert rows == expected
    else:
        rows = [line for line in out.splitlines() if task["title"] in line]
        assert len(rows) == (2 if project else 1) and "projection" not in rows[0]
        assert all(f"task:{task['number']}" in line for line in rows)
        if project:
            assert "projection 2026-10-25" in rows[1]


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_task_set_reports_deletion(api, brain, as_json):
    task = api.ok("POST", "/v1/tasks", body={"title": "Remove this task"})
    flags = ["--json"] if as_json else []
    output = brain(*flags, "task", "set", task["id"], "--delete").stdout
    if as_json:
        result = json.loads(output)
        assert result["deleted"] is True
        assert result["deleted_at"] and result["number"] == task["number"] and result["title"] == task["title"]
    else:
        assert output == f"deleted task:{task['number']}  {task['title']}\n"


def test_import_and_export(brain, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "todo.org").write_text(ORG_TODO)
    (work / "inbox.org").write_text(WORK_INBOX)
    public = tmp_path / "public-org"
    public.mkdir()
    (public / "inbox.org").write_text(PUBLIC_INBOX)
    radicale = tmp_path / "radicale"
    radicale.mkdir()
    # The phone's copy of an Org entry, completed there before org-caldav synced it back.
    (radicale / "a.ics").write_text(RADICALE.format(uid="6f1c0d6e-public-2", summary="Buy stamps",
                                                    extra="STATUS:COMPLETED\r\n"))
    # Made on the phone and never synced to Org.
    (radicale / "b.ics").write_text(RADICALE.format(uid="phone-only", summary="Call mum", extra="PRIORITY:1\r\n"))
    control = tmp_path / "tasks.json"
    control.write_text(json.dumps([
        {"id": "task-abc", "title": "Bump flake", "prompt": "nix flake update", "status": "backlog",
         "targetSession": "codex-computer"},
        {"id": "task-old", "title": "Gone", "status": "trash"},
    ]))
    sources = [f"{radicale}", f"{work / 'todo.org'}=prv,import", f"{work / 'inbox.org'}=prv,import",
               f"{public}", f"{control}=prv,import"]

    dry = brain("import-tasks", *sources)
    assert "8 to add, 0 already in brain, 1 differing" in dry.stdout, dry.stdout
    assert "Nothing was written" in dry.stdout
    assert "no tasks" in brain("tasks", "--tag", "import").stdout

    applied = brain("import-tasks", *sources, "--apply", "--report", str(tmp_path / "report.json"))
    assert "8 added" in applied.stdout, applied.stdout
    assert "Buy stamps: state 'todo' vs 'done'" in applied.stdout
    again = brain("import-tasks", *sources, "--apply")
    assert "0 added, 8 already in brain" in again.stdout, again.stdout
    bump = json.loads(brain("--json", "show", "control-task:task-abc").stdout)
    assert bump["tags"] == ["control", "import", "prv"]

    passport = json.loads(brain("--json", "show", "org-entry:" + str((work / "todo.org").resolve())
                                + "::Inbox / Renew passport").stdout)
    assert passport["props"]["due"] == "2026-11-01" and passport["props"]["scheduled"] == "2026-10-20T09:30"
    assert passport["props"]["priority"] == "A" and passport["tags"] == ["admin", "import", "prv"]
    assert f"task:{passport['number']} todo" in applied.stdout
    assert passport["body"].endswith("Bring the old one.")
    rent = json.loads(brain("--json", "show", "org-entry:" + str((work / "todo.org").resolve())
                            + "::Inbox / Pay rent").stdout)
    assert rent["props"]["state"] == "done" and rent["props"]["recur"] == "+1m"
    plants = json.loads(brain("--json", "show", "org-id:6f1c0d6e-public-1").stdout)
    assert plants["tags"] == [] and plants["props"]["recur"] == ".+3d"
    assert any(i["scheme"] == "ical-uid" for i in plants["identifiers"])
    pdf = json.loads(brain("--json", "show", "org-entry:" + str((work / "inbox.org").resolve())
                           + "::Inbox / Look into PDF cards").stdout)
    assert pdf["tags"] == ["import", "inbox", "prv"]
    bump = json.loads(brain("--json", "show", "control-task:task-abc").stdout)
    assert bump["body"] == "nix flake update" and bump["props"]["target_session"] == "codex-computer"

    exported = tmp_path / "brain.org"
    brain("export", "org", "--output", str(exported))
    text = exported.read_text()
    assert "* TODO [#A] Renew passport :admin:import:prv:" in text
    assert "DEADLINE: <2026-11-01 Sun> SCHEDULED: <2026-10-20 Tue 09:30>" in text
    assert "SCHEDULED: <2026-10-19 Mon .+3d>" in text
    assert f":BRAIN_TASK: task:{passport['number']}\n" in text
    # The export reads back as the same tasks.
    import brain_org
    titles = {t["title"] for t in brain_org.tasks(exported)}
    assert {"Renew passport", "Water plants", "Call mum", "Bump flake"} <= titles


@pytest.mark.parametrize("recur", ["thu,tue", "dates:2026-10-01,2026-10-20,2027-01-02"])
def test_org_recurrence_property_round_trip(recur):
    import brain_org

    record = {"id": "practice", "title": "Practice",
              "props": {"scheduled": "2026-10-20", "due": "2026-10-31", "recur": recur}}
    text = brain_org.export([record], "2026-10-01")
    assert "DEADLINE: <2026-10-31 Sat> SCHEDULED: <2026-10-20 Tue>\n" in text
    assert f":BRAIN_RECUR: {recur}\n" in text
    [parsed] = brain_org.tasks("export.org", text=text)
    assert all(parsed[key] == value for key, value in record["props"].items())

    # Org's own repeaters remain on timestamps and do not need a property.
    record["props"]["recur"] = ".+2w"
    text = brain_org.export([record], "2026-10-01")
    assert "DEADLINE: <2026-10-31 Sat .+2w> SCHEDULED: <2026-10-20 Tue .+2w>\n" in text
    assert ":BRAIN_RECUR:" not in text
    [parsed] = brain_org.tasks("export.org", text=text)
    assert parsed["recur"] == ".+2w"


@pytest.mark.parametrize("closed_line,closed", [
    ("", None),
    ("CLOSED: [2026-10-22 Thu 19:30]\n", "2026-10-22T19:30"),
])
def test_org_drawer_after_consecutive_planning_lines(closed_line, closed):
    import brain_org

    text = ("* DONE Practice\nSCHEDULED: <2026-10-20 Tue>\n  DEADLINE: <2026-10-31 Sat 10:30>\n"
            + closed_line + ":PROPERTIES:\n:ID: practice\n:BRAIN_RECUR: tue,thu\n:END:\nBring the score.")
    [task] = brain_org.tasks("practice.org", text=text)
    assert (task["scheduled"], task["due"], task["closed"]) == ("2026-10-20", "2026-10-31T10:30", closed)
    assert (task["org_id"], task["recur"], task["body"]) == ("practice", "tue,thu", "Bring the score.")


@pytest.mark.parametrize("before", [
    "Example from the manual:\n",
    "Example: SCHEDULED: <2026-10-20 Tue>\n",
    "SCHEDULED: <2026-10-20 Tue>\nRead this example:\nDEADLINE: <2026-10-31 Sat>\n",
    ":PROPERTIES:\n:ID: actual\n:END:\n",
    ":LOGBOOK:\n:END:\n",
])
def test_org_body_drawer_is_text_not_task_metadata(before):
    import brain_org

    example = ":PROPERTIES:\n:BRAIN_RECUR: tue,thu\n:ID: example\n:END:"
    [task] = brain_org.tasks("example.org", text="* TODO Read\n" + before + example)
    assert task["recur"] is None and task["org_id"] != "example"
    assert task["body"].endswith(example)


def test_org_explicit_dates_keep_four_digit_years():
    import brain_org

    props = {"scheduled": "0001-01-01", "recur": "dates:0001-01-01,2027-02-10"}
    text = brain_org.task({"id": "early-date", "props": props})
    assert "SCHEDULED: <0001-01-01 Mon>" in text
    [parsed] = brain_org.tasks("export.org", text=text)
    assert all(parsed[key] == value for key, value in props.items())


def test_tag_command_retags_what_a_search_finds(brain):
    """notmuch's way: +a adds, -b removes, on every record the query finds."""
    for title, tags in (("Retag xkv one", ["old"]), ("Retag xkv two", ["old", "keep"]), ("Retag xkv three", [])):
        brain("add", "note", title, "-t", "retagcli", *(arg for tag in tags for arg in ("-t", tag)))
    dry = brain("tag", "+new", "-old", "--dry-run", "--", "tag:retagcli", "and", "tag:old")
    assert dry.stdout.strip() == "would retag 2 of 2 records"
    assert "Retag xkv" not in brain("search", "tag:new").stdout
    assert brain("tag", "+new", "-old", "--", "tag:retagcli", "tag:old").stdout.strip() == "retagged 2 of 2 records"
    found = brain("search", "tag:new", "tag:retagcli").stdout
    assert "Retag xkv one" in found and "Retag xkv two" in found and "three" not in found
    assert ":keep:new:retagcli:" in found
    # Said again, it has nothing left to do; the query may also come without --.
    again = brain("tag", "+new", "tag:retagcli")
    assert again.stdout.strip() == "retagged 1 of 3 records (2 already read so)"
    out = json.loads(brain("--json", "tag", "-retagcli", "--", "xkv", "tag:retagcli").stdout)
    assert (out["matched"], out["changed"], out["refused"]) == (3, 3, 0)
    assert "nothing found" in brain("search", "tag:retagcli").stdout
    # A hiding tag is a tag like any other to add, and the caller is told which there are.
    assert brain("tag", "+own", "--", "xkv", "tag:new").stdout.strip() == "retagged 3 of 3 records"
    who = brain("whoami").stdout
    assert "own" in who and "prv" in who and "from all but the owner" in who
    for bad in (["tag"], ["tag", "+x"], ["tag", "--", "words"], ["tag", "+a:b", "--", "xkv"]):
        assert brain(*bad, check=False).returncode != 0, bad


def test_import_reports_notes_tags_and_waiting(tmp_path):
    """A VTODO that differs from its Org entry only in what the phone added
    (notes, tags, who it waits on) is reported, not dropped unseen."""
    sys.path.insert(0, str(SRC))
    import brain_task_import

    (tmp_path / "a.org").write_text("* TODO Same task :home:\n:PROPERTIES:\n:ID: same-1\n:END:\n")
    (tmp_path / "a.ics").write_text(RADICALE.format(
        uid="same-1", summary="Same task",
        extra="CATEGORIES:home,phone\r\nDESCRIPTION:Added on the phone\r\nX-BRAIN-WAITING-ON:Sam\r\n"))
    (tmp_path / "b.org").write_text("* TODO Blank lines :home:\n:PROPERTIES:\n:ID: same-2\n:END:\n\n")
    (tmp_path / "b.ics").write_text(RADICALE.format(uid="same-2", summary="Blank lines", extra="CATEGORIES:home\r\n"))

    class Client:
        def call(self, method, path, query=None, body=None):
            raise RuntimeError("HTTP 404")

    report = brain_task_import.run(Client(), RuntimeError, [str(tmp_path / n) for n in
                                                            ("a.org", "b.org", "a.ics", "b.ics")], apply=False)
    assert [d["task"] for d in report["differs"]] == ["Same task"]
    assert set(report["differs"][0]["fields"]) == {"body", "tags", "waiting_on"}


def nodes_reference(nid, title, refs, **fields):
    return {"id": nid, "type": "article", "title": title, "url": None, "abstract": None, "body": None,
            "published_date": None, "language": None, "accessed_at": None, "serial": None, "monograph": None,
            "media": None, "creators": [], "refs": [{"type": t, "ref": r} for t, r in refs], "tags": [],
            "attachments": [], "notes": [], "cited_by": [], **fields}


def test_import_nodes(brain, api, tmp_path):
    api.ok("POST", "/v1/projection", token="projector", body={"path": "axon.org", "tags": ["ref"], "notes": [
        {"id": "0b9a6c1e-axon-1", "title": "Axon guidance"},
        {"id": "heading-in-axon", "title": "Netrin", "parent": "0b9a6c1e-axon-1"}]})
    export = {"references": [
        nodes_reference(
            "nodes-1", "Spelling interface", [("cite", "chaudhary2022"), ("doi", "10.1038/ABC"),
                                              ("issn", "2041-1723"), ("zotero", "6ACBNVDU")],
            abstract="Locked-in patients spell.", body="extra: Number: 1", published_date="2022-03-00 2022-03",
            language="en", serial={"journal": "Nature Communications", "journal_abbrev": "Nat Commun",
                                   "volume": "13", "issue": "1", "pages": "1236"},
            creators=[{"given": "Ujwal", "family": "Chaudhary", "display": "Ujwal Chaudhary", "role": "author"},
                      {"given": None, "family": None, "display": "BCI Lab", "role": "author"}],
            tags=["BCI", "ALS"],
            attachments=[{"id": "nodes-att-1", "title": "Full text", "url": None, "mime_type": "application/pdf",
                          "file_path": "storage:example-paper.pdf"}],
            notes=[{"id": "nodes-note-1", "title": "Reading notes", "body": "auditory neurofeedback"}],
            cited_by=["0b9a6c1e-axon-1", "heading-in-axon", "not-in-brain"]),
        nodes_reference("nodes-2", "Spelling interface (duplicate)", [("doi", "10.1038/abc")]),
    ], "flashcards": [
        {"id": "nodes-card-1", "title": "What guides axons?", "front": "What guides axons?", "back": "Netrin",
         "extra": None, "deck": "Knowledge Base", "card_kind": "basic", "status": "active",
         "anki_guid": "F}T60`4}te", "anki_note_id": "1791035763664", "org_id": "heading-in-axon",
         "tags": ["flashcard"]},
    ]}
    path = tmp_path / "nodes.json"
    path.write_text(json.dumps(export))

    dry = brain("import-nodes", str(path))
    assert "nodes: 4 would be added" in dry.stdout and "Nothing was written" in dry.stdout, dry.stdout
    assert "shares doi:10.1038/abc" in dry.stderr, dry.stderr
    assert brain("show", "citekey:chaudhary2022", check=False).returncode != 0

    out = brain("import-nodes", str(path), "--apply", "--flashcards", "--tag", "ref").stdout
    assert "nodes: 5 added, 0 updated, 0 unchanged; edges: 5 written, 0 held; 1 linked notes not in brain" in out, out
    card = json.loads(brain("--json", "show", "anki-guid:F}T60`4}te").stdout)
    assert (card["kind"], card["tags"], card["body"]) == ("flashcard", ["ref"], "What guides axons?\n\nNetrin"), card
    assert card["props"]["anki_note_id"] == "1791035763664" and card["props"]["tags"] == ["flashcard"], card
    assert [(link["rel"], link["title"]) for link in card["links"]] == [("part of", "Netrin")], card
    ref = json.loads(brain("--json", "show", "citekey:chaudhary2022").stdout)
    assert ref["kind"] == "reference" and ref["tags"] == ["ref"] and ref["body"] == "Locked-in patients spell."
    item = ref["props"]
    assert item["type"] == "article-journal" and item["issued"] == {"date-parts": [[2022, 3]]}, item
    assert item["author"] == [{"family": "Chaudhary", "given": "Ujwal"}, {"literal": "BCI Lab"}], item
    assert (item["container-title"], item["DOI"], item["ISSN"], item["keyword"]) \
        == ("Nature Communications", "10.1038/ABC", "2041-1723", "BCI, ALS"), item
    assert {i["scheme"] for i in ref["identifiers"]} == {"nodes-id", "citekey", "zotero-key", "doi"}, ref
    assert sorted((link["rel"], link["title"]) for link in ref["links"]) \
        == [("cited by", "Axon guidance"), ("cited by", "Netrin"), ("contains", "Reading notes"),
            ("has attachment", "Full text")], ref
    pdf = json.loads(brain("--json", "show", "nodes-id:nodes-att-1").stdout)
    assert pdf["kind"] == "file" and pdf["props"] == {
        "mime": "application/pdf", "filename": "example-paper.pdf", "location": {"kind": "unknown"},
        "source_path_hint": "storage:example-paper.pdf"}, pdf
    duplicate = json.loads(brain("--json", "show", "nodes-id:nodes-2").stdout)
    assert duplicate["props"]["DOI"] == "10.1038/abc" and len(duplicate["identifiers"]) == 1, duplicate

    out = brain("import-nodes", str(path), "--apply", "--flashcards", "--tag", "ref").stdout
    assert "nodes: 0 added, 0 updated, 5 unchanged; edges: 0 written, 5 held" in out, out

    bib = brain("export", "bib").stdout
    assert "@article{chaudhary2022,\n  title = {Spelling interface},\n  author = {Chaudhary, Ujwal and BCI Lab}," \
        in bib, bib
    assert "  year = {2022},\n  doi = {10.1038/ABC},\n  issn = {2041-1723},\n  journaltitle = {Nature Communications}," \
        in bib, bib
    assert "  keywords = {BCI, ALS}\n}" in bib and "date = " not in bib, bib
    assert "@article{nodede2,\n  title = {Spelling interface (duplicate)}," in bib, bib


FILE_SOURCE_HOST = "files.example.org"


def test_import_nodes_file_locations(brain, api, tmp_path):
    attachments = [
        {"id": "loc-linked", "file_path": "/synthetic/archive/linked.mp4"},
        {"id": "loc-text", "file_path": "/synthetic/archive/original.txt"},
        {"id": "loc-storage", "file_path": "storage:collection/scan.pdf"},
        {"id": "loc-unclean", "file_path": "/synthetic/../archive/bad.txt"},
        {"id": "loc-relative", "file_path": "docs/flyer.pdf"},
        {"id": "loc-windows", "file_path": r"C:\archive\clip.mkv"},
    ]
    export = {"references": [nodes_reference("loc-ref", "Synthetic media", [], attachments=attachments)]}
    source = tmp_path / "nodes.json"
    source.write_text(json.dumps(export))
    command = ("import-nodes", str(source), "--apply")

    def show(suffix):
        return api.ok("GET", f"/v1/nodes/nodes-id:loc-{suffix}")

    bad = brain(*command, "--source-host", f"https://{FILE_SOURCE_HOST}", check=False)
    assert bad.returncode != 0 and "--source-host" in bad.stderr
    assert api("GET", "/v1/nodes/nodes-id:loc-ref").status == 404

    brain(*command)
    linked = show("linked")
    assert linked["title"] == "linked.mp4"
    assert linked["props"] == {"filename": "linked.mp4", "location": {"kind": "unknown"},
                               "source_path_hint": attachments[0]["file_path"]}
    text = api.ok("PATCH", "/v1/nodes/nodes-id:loc-text", body={
        "body": "The original text.", "set_props": {"location": {"kind": "body"}, "reviewed": True}})
    ref = api.ok("PATCH", "/v1/nodes/nodes-id:loc-ref", body={"set_props": {"reviewed": True}})

    # A host explicitly supplied later establishes the path, not Zotero's
    # storage layout or a host-relative path. It also applies on first import.
    attachments.append({"id": "loc-new", "file_path": "/synthetic/new/film.webm"})
    source.write_text(json.dumps(export))
    brain(*command, "--source-host", FILE_SOURCE_HOST)
    for suffix in ("linked", "new"):
        raw = next(a["file_path"] for a in attachments if a["id"] == "loc-" + suffix)
        props = show(suffix)["props"]
        assert props["location"] == {"kind": "path", "host": FILE_SOURCE_HOST, "path": raw}
        assert "source_path_hint" not in props
    for suffix, basename in (("storage", "scan.pdf"), ("unclean", "bad.txt"),
                             ("relative", "flyer.pdf"), ("windows", "clip.mkv")):
        file = show(suffix)
        raw = next(a["file_path"] for a in attachments if a["id"] == "loc-" + suffix)
        assert file["title"] == basename and file["props"] == {
            "filename": basename, "source_path_hint": raw, "location": {"kind": "unknown"}}
    replayed_text = show("text")
    assert replayed_text["revision"] == text["revision"] and replayed_text["body"] == "The original text."
    assert show("ref")["revision"] == ref["revision"]

    observed = {"at": "2026-01-05T00:00:00+00:00", "mtime_ns": 10, "size": 20, "sha256": "ab" * 32}
    corrected = {"kind": "path", "host": "archive.example.org", "path": "/synthetic/archive/renamed.mp4",
                 "observed": observed}
    revised = api.ok("PATCH", "/v1/nodes/nodes-id:loc-linked", body={
        "body": "A description.", "set_props": {"location": corrected, "duration": 3.5}})
    for options in ((), ("--source-host", "other.example.org")):
        out = brain(*command, *options).stdout
        assert "0 added, 0 updated, 8 unchanged" in out, out
    replayed = show("linked")
    assert (replayed["revision"], replayed["props"], replayed["body"]) == (
        revised["revision"], revised["props"], "A description.")


def test_imported_file_publication_forgets_private_path_on_item_and_feed(brain, api, tmp_path):
    raw = "/synthetic/unpublished/footage.txt"
    source = tmp_path / "nodes.json"
    source.write_text(json.dumps({"references": [nodes_reference("pub-ref", "Public collection", [],
        attachments=[{"id": "pub-file", "file_path": raw}])]}))
    command = ("import-nodes", str(source), "--apply")
    brain(*command, "--source-host", FILE_SOURCE_HOST, "--tag", "own")
    file_url = "/v1/nodes/nodes-id:pub-file"
    saved = api.ok("GET", file_url)
    assert saved["props"]["location"] == {"kind": "path", "host": FILE_SOURCE_HOST, "path": raw}
    parent = api.ok("PATCH", "/v1/nodes/nodes-id:pub-ref", body={"remove_tags": ["own"]})
    item_url = "/v1/items/" + parent["id"]
    assert api.ok("GET", item_url, token="agents")["parts"] == []
    cursor = api.ok("GET", "/v1/changes?after=now", token="agents")["cursor"]
    api.ok("PATCH", file_url, body={"expect_revision": saved["revision"], "remove_tags": ["own"],
                                    "body": "Public transcript", "set_props": {"location": {"kind": "body"}}})
    part, = api.ok("GET", item_url, token="agents")["parts"]
    assert part["body"] == "Public transcript" and raw not in json.dumps(part)
    events = api.ok("GET", f"/v1/changes?after={cursor}&kind=file", token="agents")["changes"]
    assert any(e["node"]["id"] == saved["id"] for e in events) and raw not in json.dumps(events)
    # Replaying without a host must not reintroduce the old path as an unresolved hint.
    brain(*command)
    assert raw not in json.dumps(api.ok("GET", file_url, token="agents"))


@pytest.mark.parametrize(("title", "basename"), [
    ("/synthetic/private/old.pdf", "old.pdf"),
    (r"C:\synthetic\private" + "\\" + "x" * 1001, "x" * 1000),
    ("storage:private/\u202eold.pdf", None),
])
def test_import_path_titles_are_safe_bounded_basenames(title, basename):
    from brain_nodes_import import plan

    ref = nodes_reference("title-ref", "Files", [], attachments=[
        {"id": "title-file", "file_path": "/synthetic/current.pdf", "title": title}])
    (_, attachment), _ = plan(ref, [], FILE_SOURCE_HOST)
    assert attachment["title"] == basename


def test_import_replay_promotes_arbitrary_legacy_label_and_drops_duplicate(brain, api, tmp_path, service_config):
    import brain_server

    raw = "/synthetic/legacy/scan.pdf"
    path = {"kind": "path", "host": FILE_SOURCE_HOST, "path": raw}
    attachments = []
    for key, locator in (("desk", "desk"), ("primary", path)):
        file_id = "replay-" + key
        attachments.append({"id": file_id, "file_path": raw})
        row = api.ok("POST", "/v1/nodes", body={"kind": "file", "title": "scan.pdf",
            "identifiers": [{"scheme": "nodes-id", "value": file_id}]})
        # A previous importer wrote these synthetic rows, including a redundant path hint.
        with brain_server.connect(service_config) as conn, conn.cursor() as cur:
            brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR,
                                     list(service_config["hiding"]), "owner", "replay-test")
            cur.execute("UPDATE node SET props = %s::jsonb WHERE id = %s",
                        (json.dumps({"filename": "scan.pdf", "location": locator, "source_path_hint": raw}), row["id"]))
    source = tmp_path / "nodes.json"
    source.write_text(json.dumps({"references": [nodes_reference("replay-ref", "Scans", [], attachments=attachments)]}))
    brain("import-nodes", str(source), "--apply", "--source-host", FILE_SOURCE_HOST)
    for a in attachments:
        props = api.ok("GET", "/v1/nodes/nodes-id:" + a["id"])["props"]
        assert props == {"filename": "scan.pdf", "location": path}


def test_import_nodes_legacy_markers(brain, api, tmp_path, service_config):
    import brain_server

    def file_id(suffix):
        return api.ok("POST", "/v1/nodes", body={"kind": "file", "identifiers": [
            {"scheme": "nodes-id", "value": "legacy-loc-" + suffix}]})["id"]

    linked, storage, unrelated = (file_id(key) for key in ("linked", "storage", "unrelated"))
    raw = "/synthetic/cabinet/reel.mp4"
    # Only the synthetic fixture bypasses today's write rules to represent old import rows.
    with brain_server.connect(service_config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR,
                                 list(service_config["hiding"]), "owner", "legacy-import-test")
        for nid, marker in ((linked, "linked-path"), (storage, "zotero-storage"), (unrelated, "linked-path")):
            cur.execute("UPDATE node SET props = %s::jsonb WHERE id = %s",
                        (json.dumps({"filename": raw, "location": marker, "reviewed": True}), nid))
    before = api.ok("GET", f"/v1/nodes/{unrelated}")
    source = tmp_path / "nodes.json"
    source.write_text(json.dumps({"references": [nodes_reference("legacy-loc-ref", "Synthetic shelf", [],
        attachments=[{"id": "legacy-loc-linked", "file_path": raw},
                     {"id": "legacy-loc-storage", "file_path": "storage:reel.mp4"}])]}))
    command = ("import-nodes", str(source), "--source-host", FILE_SOURCE_HOST, "--apply")
    brain(*command)
    for nid, locator in ((linked, {"location": {"kind": "path", "host": FILE_SOURCE_HOST, "path": raw}}),
                         (storage, {"location": {"kind": "unknown"}, "source_path_hint": "storage:reel.mp4"})):
        row = api.ok("GET", f"/v1/nodes/{nid}")
        assert row["title"] == "reel.mp4" and row["props"] == {
            "filename": "reel.mp4", "reviewed": True, **locator}
    assert "0 added, 0 updated, 3 unchanged" in brain(*command).stdout
    assert api.ok("GET", f"/v1/nodes/{unrelated}")["revision"] == before["revision"]


def test_zotero_connector(brain, service, cluster):
    import socket
    import time
    import urllib.error
    import urllib.request

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = cluster["root"] / "owner.token"
    env = {**os.environ, "BRAIN_URL": service, "BRAIN_TOKEN_FILE": str(token), "BRAIN_OWNER_TOKEN_FILE": str(token)}
    server = subprocess.Popen([sys.executable, "-I", "-c",
                               f"import sys; sys.path.insert(0, {str(SRC)!r}); import brain_cli; brain_cli.main()",
                               "--owner", "zotero-connector", "--port", str(port), "--tag", "ref"],
                              env=env, stderr=subprocess.PIPE, text=True)

    def post(path, data, origin="chrome-extension://abcdef"):
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(data).encode(),
                                         headers={"Content-Type": "application/json", "Origin": origin})
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    try:
        for _ in range(50):
            try:
                if post("/connector/ping", {})[0] == 200:
                    break
            except OSError:
                time.sleep(0.1)
        item = {"itemType": "journalArticle", "title": "The Growth of Axons in a Dish", "date": "March 22, 2022",
                "DOI": "10.1000/AXON", "url": "https://example.org/axon", "publicationTitle": "Neuron",
                "accessDate": "2026-10-25 10:00:00",
                "creators": [{"creatorType": "author", "firstName": "Ana", "lastName": "Núñez"},
                             {"creatorType": "editor", "name": "Neuro Lab"}],
                "tags": [{"tag": "axons"}],
                "attachments": [{"title": "Full Text PDF", "mimeType": "application/pdf",
                                 "url": "https://example.org/axon.pdf"}],
                "notes": [{"note": "<p>Read &amp; summarise</p>"}]}
        code, out = post("/connector/saveItems", {"items": [item]})
        assert code == 201, out
        ref = json.loads(brain("--json", "show", "citekey:nunezGrowthAxonsDish2022").stdout)
        assert ref["id"] == out["items"][0]["id"] and ref["tags"] == ["ref"] and ref["trust"] == "owner", ref
        props = ref["props"]
        assert (props["type"], props["container-title"], props["issued"], props["accessed"]) \
            == ("article-journal", "Neuron", {"date-parts": [[2022, 3, 22]]}, {"date-parts": [[2026, 10, 25]]})
        assert props["author"] == [{"family": "Núñez", "given": "Ana"}] and props["editor"] == [{"literal": "Neuro Lab"}]
        assert sorted((link["rel"], link["kind"]) for link in ref["links"]) \
            == [("contains", "note"), ("has attachment", "file")], ref
        [note] = [link["id"] for link in ref["links"] if link["rel"] == "contains"]
        assert json.loads(brain("--json", "show", note).stdout)["body"] == "Read & summarise"

        # Saved again (by DOI, then by URL), it is the same reference.
        assert post("/connector/saveItems", {"items": [item]})[1]["items"][0]["id"] == ref["id"]
        code, out = post("/connector/saveSnapshot", {"uri": "https://example.org/axon", "title": "Axons"})
        assert code == 201 and out["items"][0]["id"] == ref["id"], out
        # Another work with the same key gets the next one.
        post("/connector/saveItems", {"items": [{**item, "DOI": "", "url": "https://example.org/other"}]})
        assert json.loads(brain("--json", "show", "citekey:nunezGrowthAxonsDish2022a").stdout)["id"] != ref["id"]

        # A web page cannot write.
        code, out = post("/connector/saveSnapshot", {"uri": "https://evil.example/"}, origin="https://evil.example")
        assert code == 403, out
        assert brain("show", "url:https://evil.example/", check=False).returncode != 0
    finally:
        server.terminate()
        server.wait(timeout=10)


def made(api, title):
    return [r for r in api.ok("GET", "/v1/titles?kind=note&q=" + title.replace(" ", "+"))["results"]
            if r["title"] == title]


def test_cat_prints_the_body_as_it_is(brain, api):
    body = "Line one\r\nΩ line two, no newline at the end"
    memory = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Cat body", "body": body})
    done = brain("cat", memory["id"], text=False)
    assert done.stdout == body.encode(), done.stdout
    project(api, "p/cat.org", {"id": "p-cat", "title": "Cat file"})
    done = brain("cat", "org-id:p-cat", check=False)
    assert done.returncode == 1 and "p/cat.org" in done.stderr and done.stdout == "", done.stderr
    empty = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Cat nothing"})
    done = brain("cat", empty["id"], check=False)
    assert done.returncode == 1 and "no body" in done.stderr, done.stderr


def test_new_and_edit_need_a_terminal(brain, api):
    held = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "No terminal", "body": "kept"})
    for args in (["new", "No", "terminal", "note"], ["edit", held["id"]]):
        done = brain(*args, check=False)
        assert done.returncode == 1 and "terminal" in done.stderr, (args, done.stderr)
    assert not made(api, "No terminal note")
    assert api.ok("GET", f"/v1/nodes/{held['id']}")["revision"] == 1
    # Any option given, even a revision of 0, is a change sent as it is, not a body to edit.
    done = brain("edit", held["id"], "--expect-revision", "0", check=False)
    assert done.returncode == 1 and "terminal" not in done.stderr and "nothing to change" in done.stderr, done.stderr


def test_new_writes_a_note_in_the_editor(editing, api, tmp_path):
    text = "A held note\n\nIts text, written in the editor.\n"
    status, output, seen = editing("new", "Held", "from", "the", "editor", write=text, BRAIN_NOTE_TAGS="prv, cli-new")
    assert status == 0 and "Held from the editor" in output, output
    assert (seen["text"], seen["mode"], seen["dir_mode"]) == ("", 0o600, 0o700), seen
    assert Path(seen["path"]).parent.parent == tmp_path / "state" / "brain" / "drafts"
    assert not Path(seen["path"]).parent.exists()
    [note] = made(api, "Held from the editor")
    held = api.ok("GET", f"/v1/nodes/{note['id']}")
    assert (held["kind"], held["body"], held["tags"], held["props"]) == ("note", text, ["cli-new", "prv"], {})
    # Tags named with -t are its tags instead.
    status, output, _ = editing("new", "Tagged", "held", "-t", "named", write="x", BRAIN_NOTE_TAGS="prv")
    assert status == 0 and made(api, "Tagged held")[0]["tags"] == ["named"], output
    # Nothing written, nothing made.
    status, output, seen = editing("new", "Never", "written", write=" \n")
    assert status == 1 and "nothing was written" in output and not Path(seen["path"]).exists(), output
    assert not made(api, "Never written")


def test_new_with_a_tag_the_token_is_not_cleared_for_keeps_the_text(editing, api, tmp_path):
    status, output, seen = editing("new", "Refused", "held", write="private text", token="chatbots",
                                   BRAIN_NOTE_TAGS="prv")
    assert status == 1 and seen["path"] in output and "brain --owner new" in output, output
    assert "not saved" in output and "may not" not in output, output
    assert Path(seen["path"]).read_text() == "private text"
    assert not made(api, "Refused held")
    # Kept where a logout or a reboot leaves it, for the user alone.
    drafts = tmp_path / "state" / "brain" / "drafts"
    assert Path(seen["path"]).parent.parent == drafts, seen
    assert (seen["dir_mode"], drafts.stat().st_mode & 0o777) == (0o700, 0o700)
    # Refused for another reason than the token: no hint of it.
    status, output, seen = editing("new", "x" * 1001, write="a long title's text")
    assert status == 1 and "HTTP 400" in output and seen["path"] in output and "--owner" not in output, output
    # Not answered at all: it may have been saved, so look first; the text is kept, and the token is not the reason.
    status, output, seen = editing("new", "Unsent", "held", write="unsent text", BRAIN_URL="http://127.0.0.1:9")
    assert status == 1 and seen["path"] in output and "--owner" not in output, output
    assert "may not have been saved" in output and "brain recent" in output, output
    assert Path(seen["path"]).read_text() == "unsent text"


def test_edit_in_the_editor_sends_the_revision_it_read(editing, api):
    held = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Edited held", "body": "first\n"})
    status, output, seen = editing("edit", held["id"], write="second\n")
    assert status == 0 and "(revision 2)" in output and seen["text"] == "first\n", output
    assert not Path(seen["path"]).parent.exists()
    assert api.ok("GET", f"/v1/nodes/{held['id']}")["body"] == "second\n"
    status, output, seen = editing("edit", held["id"], write="second\n")
    assert status == 0 and "unchanged" in output, output
    assert api.ok("GET", f"/v1/nodes/{held['id']}")["revision"] == 2
    # Changed by someone else while the editor was open: refused, and the text kept.
    status, output, seen = editing("edit", held["id"], write="third\n", MEANWHILE=held["id"])
    assert status == 1 and "changed meanwhile" in output and seen["path"] in output, output
    assert Path(seen["path"]).read_text() == "third\n"
    after = api.ok("GET", f"/v1/nodes/{held['id']}")
    assert (after["title"], after["body"], after["revision"]) == ("Changed meanwhile", "second\n", 3)
    # A note kept in a file is changed in its file.
    project(api, "p/edit.org", {"id": "p-edit", "title": "Edit file"})
    status, output, seen = editing("edit", "org-id:p-edit", write="x")
    assert status == 1 and "p/edit.org" in output and seen is None, output
    # A deleted record is restored first, not edited as a tombstone.
    api.ok("PATCH", f"/v1/nodes/{held['id']}", body={"deleted": True})
    status, output, seen = editing("edit", held["id"], write="fourth\n")
    assert status == 1 and "is deleted" in output and "--undelete" in output and seen is None, output
    assert api.ok("GET", f"/v1/nodes/{held['id']}")["body"] == "second\n"
