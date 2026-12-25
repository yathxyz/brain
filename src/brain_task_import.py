"""`brain import-tasks`: every task store from before brain, read once into
brain (docs/API.md, the cutover runbook). Standard library only.

Sources, each SOURCE or SOURCE=TAG,TAG (tags for all its tasks, beside each
task's own; a hiding tag keeps them from the tokens not cleared for it):
  an Org file, or a directory of them      TODO headings (brain_org)
  a directory of .ics files, or one file   VTODOs, e.g. a copy of Radicale's
                                           collection (brain_ical)
  a tasks.json                             a control panel's work items

Each task is keyed by an identifier (org-id, ical-uid, org-entry,
control-task), so a second run adds only what the first did not. A VTODO
whose UID is an Org entry's ID is the same task: if the two differ, the Org
entry is imported and the difference reported, for a person to settle.
Without --apply nothing is written, only reported.
"""

import json
from pathlib import Path

import brain_ical
import brain_org
import brain_tasks

STATES = {"backlog": "todo", "failed": "todo", "dispatched": "done"}
# Every field a person edits on either side: a difference in any of them is
# reported, since the copy not kept is archived at the cutover.
COMPARED = ("title", "body", "state", "priority", "due", "scheduled", "recur", "tags", "waiting_on")


def comparable(fields, key):
    """A field as both stores mean it: no body or tags is the same as an
    empty one, tags are a set, and a body's surrounding blank lines are not
    the text."""
    value = fields.get(key)
    if key == "body":
        return (value or "").strip() or None
    if key == "tags":
        return sorted(set(value or [])) or None
    return value


def parse_spec(spec):
    path, _, tags = spec.partition("=")
    return Path(path).expanduser(), [tag for tag in tags.split(",") if tag]


def org_candidates(path, tags):
    files = sorted(path.rglob("*.org")) if path.is_dir() else [path]
    for file in files:
        if ".sync-conflict-" in file.name or "/archive" in str(file).lower():
            continue
        for entry in brain_org.tasks(file):
            if entry["unread"]:
                yield {"error": f"{file}:{entry['line']}: cannot read the date {entry['unread']}"}
                continue
            if entry["org_id"]:
                identifiers = [("org-id", entry["org_id"]), ("ical-uid", entry["org_id"])]
            else:
                where = " / ".join([*entry["outline"], entry["title"]])
                identifiers = [("org-entry", f"{file.resolve()}::{where}")]
            fields = {k: entry[k] for k in ("title", "body", "state", "priority", "due", "scheduled",
                                            "recur", "tags")}
            yield {"fields": fields, "tags": tags, "identifiers": identifiers, "closed": entry["closed"],
                   "source": {"file": str(file), "line": entry["line"], "outline": entry["outline"]}}


def ics_candidates(path, tags):
    files = sorted(path.glob("*.ics")) if path.is_dir() else [path]
    for file in files:
        try:
            todos = brain_ical.todos(file.read_text(errors="replace"))
        except brain_ical.Invalid as error:
            yield {"error": f"{file}: {error}"}
            continue
        for todo in todos:
            fields = {k: todo[k] for k in ("title", "body", "state", "priority", "due", "scheduled", "recur",
                                           "tags", "waiting_on")}
            props = {"ical_extra": todo["extra"]} if todo["extra"] else {}
            yield {"fields": fields, "tags": tags, "identifiers": [("ical-uid", todo["uid"])],
                   "closed": todo["completed"], "props": props, "source": {"file": str(file)}}


def control_candidates(path, tags):
    for item in json.loads(path.read_text()):
        if item.get("status") == "trash":
            continue
        state = STATES.get(item.get("status"), "todo")
        own = ["control"] + (["failed"] if item.get("status") == "failed" else [])
        yield {"fields": {"title": item.get("title") or "(untitled)", "body": item.get("prompt"),
                          "state": state, "tags": own},
               "tags": tags, "identifiers": [("control-task", item["id"])],
               "closed": item.get("dispatchedAt") if state == "done" else None,
               "props": {k: v for k, v in (("target_session", item.get("targetSession")),
                                           ("dispatch_result", item.get("dispatchResult"))) if v},
               "source": {"file": str(path), "id": item["id"]}}


def candidates(specs):
    """Org sources first, whatever the order given, so a VTODO copy of an
    Org entry is compared with it rather than imported beside it."""
    org, other = [], []
    for spec in specs:
        path, tags = parse_spec(spec)
        if not path.exists():
            other.append({"error": f"{path}: no such file or directory"})
        elif path.name.endswith(".json"):
            other += control_candidates(path, tags)
        elif path.suffix == ".ics" or (path.is_dir() and any(path.glob("*.ics"))):
            other += ics_candidates(path, tags)
        else:
            org += org_candidates(path, tags)
    return org + other


def run(client, error_type, specs, apply, report_path=None):
    """Import, or with apply False only report. Returns the report."""
    report = {"added": [], "held": [], "differs": [], "invalid": []}
    seen = {}
    for item in candidates(specs):
        if "error" in item:
            report["invalid"].append(item["error"])
            continue
        scheme, value = item["identifiers"][0]
        key = f"{scheme}:{value}"
        uid = next((v for s, v in item["identifiers"] if s == "ical-uid"), None)
        twin = seen.get(f"ical-uid:{uid}") if uid else None
        if twin is not None:
            diff = {k: (twin["fields"].get(k), item["fields"].get(k)) for k in COMPARED
                    if comparable(twin["fields"], k) != comparable(item["fields"], k)}
            if diff:
                report["differs"].append({"task": twin["fields"]["title"], "kept": twin["source"],
                                          "other": item["source"], "fields": diff})
            continue
        if key in seen:
            if item["source"] != seen[key]["source"]:
                report["invalid"].append(f"{item['source']}: the same title under the same headings as at {seen[key]['source']}"
                                         " (give one an :ID:)")
            continue
        seen[key] = item
        if uid:
            seen[f"ical-uid:{uid}"] = item
        try:
            brain_tasks.check({k: v for k, v in item["fields"].items() if k in brain_tasks.FIELDS and v})
        except brain_tasks.Invalid as error:
            report["invalid"].append(f"{item['source']}: {error}")
            continue
        try:
            client.call("GET", "/v1/resolve", {"scheme": scheme, "value": value})
            report["held"].append(key)
            continue
        except error_type as error:
            if "HTTP 404" not in str(error):
                raise
        tags = sorted({*(item["fields"].get("tags") or []), *item["tags"]})
        line = f"{item['fields']['state']:<9} {item['fields']['title']}" + (f"  :{':'.join(tags)}:" if tags else "")
        if apply:
            props = {**item.get("props", {}), "source": item["source"]}
            if item.get("closed") and item["fields"]["state"] in brain_tasks.CLOSED:
                props["closed"] = item["closed"]
            body = {**{k: v for k, v in item["fields"].items() if v is not None}, "tags": tags,
                    "props": props, "identifiers": [{"scheme": s, "value": v} for s, v in item["identifiers"]]}
            try:
                created = client.call("POST", "/v1/tasks", body=body)
                line = f"task:{created['number']} " + line
            except error_type as error:
                report["invalid"].append(f"{item['source']}: {error}")
                continue
        report["added"].append(line)
    if report_path:
        Path(report_path).write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return report


def summary(report, apply):
    verb = "added" if apply else "to add"
    lines = [f"{len(report['added'])} {verb}, {len(report['held'])} already in brain, "
             f"{len(report['differs'])} differing copies (Org kept), {len(report['invalid'])} refused"]
    lines += [f"  + {line}" for line in report["added"]]
    for diff in report["differs"]:
        lines.append(f"  ~ {diff['task']}: " + ", ".join(f"{k} {a!r} vs {b!r}" for k, (a, b) in diff["fields"].items()))
    lines += [f"  ! {line}" for line in report["invalid"]]
    if not apply:
        lines.append("Nothing was written; run again with --apply to import.")
    return "\n".join(lines)
