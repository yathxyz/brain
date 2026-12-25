"""Org files and brain tasks: reading the task headings out of Org files
(for the one-time import), and writing tasks as Org (`brain export org`).
Standard library only.

Read: a heading is a task when it has a TODO keyword, or when it sits
under a top-level "Inbox" heading in a file named inbox.org (capture
there leaves the keyword out). Its planning line, :ID: and tags come along;
the text under it, up to the next heading, is its body.
"""

import re
from datetime import date, datetime
from pathlib import Path

import brain_tasks

KEYWORDS = {"TODO": "todo", "NEXT": "next", "WAITING": "waiting", "HOLD": "hold", "SOMEDAY": "someday",
            "DONE": "done", "CANCELLED": "cancelled", "CANCELED": "cancelled"}
HEADING = re.compile(r"^(\*+)\s+(?:(" + "|".join(KEYWORDS) + r")\s+)?(?:\[#([A-C])\]\s+)?(.*?)"
                     r"(?:\s+(:[\w@#%:.-]+:))?\s*$")
STAMP = re.compile(r"[<\[](\d{4}-\d{2}-\d{2})(?:\s+[^\W\d_]+\.?)?(?:\s+(\d{1,2}:\d{2}))?"
                   r"(?:-\d{1,2}:\d{2})?((?:\s+(?:\.\+|\+\+|\+)\d+[hdwmy])?)(?:/\d+[hdwmy])?(?:\s+-+\d+[hdwmy])?[>\]]")
PLANNING = re.compile(r"\b(SCHEDULED|DEADLINE|CLOSED):\s*([<\[][^>\]]*[>\]])")
PROPERTY = re.compile(r"^\s*:([\w-]+):\s*(.*?)\s*$")


def parse_stamp(text):
    """An Org timestamp as (brain date or time, repeater or None)."""
    match = STAMP.match(text.strip())
    if not match:
        return None, None
    day, clock, repeater = match.groups()
    value = day
    if clock:
        hours, minutes = clock.split(":")
        value = f"{day}T{int(hours):02d}:{minutes}"
    return value, (repeater.strip() or None)


def tasks(path, text=None):
    """The task headings of one Org file, in order, as dicts of task fields
    plus: org_id, outline (the parent headings' titles), line, closed."""
    path = Path(path)
    lines = (text if text is not None else path.read_text(errors="replace")).splitlines()
    found, outline = [], []
    inbox = path.name == "inbox.org"
    current = None
    in_drawer = False
    for number, line in enumerate(lines, 1):
        match = HEADING.match(line) if line.startswith("*") else None
        if match:
            stars, keyword, priority, title, tags = match.groups()
            level = len(stars)
            outline = outline[:level - 1] + [title]
            under_inbox = inbox and level >= 2 and outline[0].strip().lower() == "inbox"
            if keyword or under_inbox:
                current = {
                    "title": title.strip() or "(untitled)", "state": KEYWORDS.get(keyword, "todo"),
                    "priority": priority, "tags": [t for t in (tags or "").split(":") if t] or None,
                    "outline": outline[:-1], "line": number, "body": [], "org_id": None,
                    "due": None, "scheduled": None, "recur": None, "closed": None, "unread": None, "level": level,
                }
                if under_inbox and not keyword:
                    current["tags"] = sorted({*(current["tags"] or []), "inbox"})
                found.append(current)
            else:
                current = None
            in_drawer = False
            drawer_line = number + 1
            continue
        if current is None:
            continue
        stripped = line.strip()
        if (stripped == ":PROPERTIES:" and number == drawer_line) or stripped.upper() == ":LOGBOOK:":
            in_drawer = stripped
            continue
        if in_drawer:
            if stripped == ":END:":
                in_drawer = False
                continue
            prop = PROPERTY.match(line) if in_drawer == ":PROPERTIES:" else None
            if prop and prop.group(1).upper() == "ID":
                current["org_id"] = prop.group(2)
            elif prop and prop.group(1).upper() == "BRAIN_RECUR" and not current["recur"]:
                current["recur"] = prop.group(2)
            continue
        planning = PLANNING.findall(line) if number == drawer_line else []
        if planning and not PLANNING.sub("", line).strip():
            drawer_line = number + 1
            for word, stamp in planning:
                value, repeater = parse_stamp(stamp)
                if value is None:
                    current["unread"] = stamp
                if word == "DEADLINE":
                    current["due"] = value
                elif word == "SCHEDULED":
                    current["scheduled"] = value
                else:
                    current["closed"] = value
                if repeater and word != "CLOSED":
                    current["recur"] = repeater
            continue
        current["body"].append(line)
    for task in found:
        body = "\n".join(task["body"]).strip("\n")
        task["body"] = body or None
    return found


# --- writing ------------------------------------------------------------------

def stamp(value, repeater=None, active=True):
    when = brain_tasks.parse_when(value)
    day = when if isinstance(when, date) and not isinstance(when, datetime) else when.date()
    text = f"{day.isoformat()} {day:%a}"
    if isinstance(when, datetime):
        text += when.strftime(" %H:%M")
    if repeater:
        text += f" {repeater}"
    return f"<{text}>" if active else f"[{text}]"


def task(record, level=2):
    """One task as an Org entry."""
    props = record["props"]
    keyword = props.get("state", "todo").upper()
    head = "*" * level + f" {keyword} "
    if props.get("priority"):
        head += f"[#{props['priority']}] "
    head += (record.get("title") or "(untitled)").replace("\n", " ")
    if record.get("tags"):
        head += " :" + ":".join(record["tags"]) + ":"
    lines = [head]
    planning = []
    recur = props.get("recur")
    native = recur if recur and isinstance(brain_tasks.parse_recur(recur), brain_tasks.OrgInterval) else None
    if props.get("closed") and props.get("state") in brain_tasks.CLOSED:
        closed = datetime.fromisoformat(props["closed"].replace("Z", "+00:00"))
        planning.append("CLOSED: " + closed.strftime("[%Y-%m-%d %a %H:%M]"))
    if props.get("due"):
        planning.append("DEADLINE: " + stamp(props["due"], native))
    if props.get("scheduled"):
        planning.append("SCHEDULED: " + stamp(props["scheduled"], native))
    if planning:
        lines.append(" ".join(planning))
    lines.append(":PROPERTIES:")
    if record.get("number") is not None:
        lines.append(f":BRAIN_TASK: task:{record['number']}")
    lines.append(f":BRAIN_ID: {record['id']}")
    if recur and not native:
        lines.append(f":BRAIN_RECUR: {recur}")
    if props.get("waiting_on"):
        lines.append(f":WAITING_ON: {props['waiting_on']}")
    lines.append(":END:")
    if record.get("body"):
        lines += [("  " + line if line.startswith("*") else line) for line in record["body"].splitlines()]
    return "\n".join(lines)


def export(records, exported_at):
    """Tasks as one Org file. Read-only: brain stays the source, and nothing
    reads this back."""
    out = ["#+TITLE: brain tasks", f"#+DATE: {exported_at}",
           "# Exported by `brain export org`; edits here are not read back.", ""]
    out += [task(r, level=1) for r in records]
    return "\n".join(out) + "\n"
