"""Tasks as iCalendar VTODOs (RFC 5545), for brain's CalDAV collections and
for importing a CalDAV server's copy, and an open task's dates as VEVENTs,
for the calendar brain serves beside them. Standard library only: the
command line imports it too.

What maps (docs/API.md):
  SUMMARY title, DESCRIPTION body, CATEGORIES tags, DUE due, DTSTART
  scheduled, PRIORITY 1-4 A, 5 B, 6-9 C, RRULE interval. A stored list's
  scheduled dates are projected as weekly BYDAY or as future RDATEs;
  STATUS state (NEEDS-ACTION an open state, IN-PROCESS next, COMPLETED done,
  CANCELLED cancelled), COMPLETED closed.
brain also writes X-BRAIN-* properties for the exact state, recurrence,
waiting_on and task ID. Not all clients retain them.
A time with a TZID is read as local time, the zone dropped: brain keeps
times as Org does, local unless they say otherwise.
"""

import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import brain_query
import brain_tasks

FREQ = {"HOURLY": "h", "DAILY": "d", "WEEKLY": "w", "MONTHLY": "m", "YEARLY": "y"}
UNIT = {unit: freq for freq, unit in FREQ.items()}
DAY_CODES = tuple(day[:2].upper() for day in brain_tasks.WEEKDAYS)


class Invalid(ValueError):
    """Not a calendar object brain can take."""


# --- reading ----------------------------------------------------------------

def unfold(text):
    return re.sub(r"\r?\n[ \t]", "", text).replace("\r\n", "\n").split("\n")


def unescape(value):
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def split_line(line):
    """NAME;PARAM=V;PARAM="V":VALUE -> (NAME, {PARAM: V}, VALUE)."""
    match = re.fullmatch(r'([A-Za-z0-9-]+)((?:;[A-Za-z0-9-]+=(?:"[^"]*"|[^";:,]*)(?:,(?:"[^"]*"|[^";:,]*))*)*):(.*)',
                         line)
    if not match or "\r" in line:
        raise Invalid(f"not a content line: {line[:60]!r}")
    params = {}
    for param in re.findall(r';([A-Za-z0-9-]+)=((?:"[^"]*"|[^";:])*)', match.group(2)):
        params[param[0].upper()] = param[1].strip('"')
    return match.group(1).upper(), params, match.group(3)


class Component:
    """Ordered direct properties and child components; a child's span keeps its original lines."""

    def __init__(self, name, start):
        self.name = name
        self.start = start
        self.members = []

    def children(self, name):
        return (m for m in self.members if isinstance(m, Component) and m.name == name)

    def properties(self):
        return (m for m in self.members if not isinstance(m, Component))


def parse_content(text):
    """Parse a calendar object or a fragment of stored extra lines with the same delimiters."""
    lines = [line for line in unfold(text) if line.strip()]
    root = Component(None, 0)
    stack = [root]
    for i, line in enumerate(lines):
        name, params, value = split_line(line)
        if name not in ("BEGIN", "END"):
            stack[-1].members.append((name, params, value, line))
            continue
        value = value.rstrip(" \t")
        lines[i] = line.rstrip(" \t")
        if params or not re.fullmatch(r"[A-Za-z0-9-]+", value):
            raise Invalid(f"invalid component delimiter: {line[:60]!r}")
        if name == "BEGIN":
            child = Component(value.upper(), i)
            stack[-1].members.append(child)
            stack.append(child)
        elif stack[-1].name == value.upper():
            stack.pop().stop = i + 1
        else:
            raise Invalid(f"END:{value} does not close {stack[-1].name or 'anything'}")
    if len(stack) != 1:
        raise Invalid(f"{stack[-1].name} is not closed")
    return lines, root


def parse_when(params, value):
    value = value.strip()
    kind = params["VALUE"].upper() if "VALUE" in params else None
    try:
        if kind in (None, "DATE") and re.fullmatch(r"[0-9]{8}", value):
            return date.fromisoformat(value).isoformat()
        if kind in (None, "DATE-TIME") and re.fullmatch(r"[0-9]{8}T[0-9]{6}Z?", value):
            return brain_tasks.format_when(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        pass  # Same error for an out-of-range field as for the wrong syntax.
    raise Invalid(f"not a valid {kind or 'date or time'}: {value!r}")


def parse_rrule(value, exact):
    """The supported RRULE, keeping X-BRAIN-RECUR's spelling if it agrees."""
    rule = dict(part.split("=", 1) for part in value.upper().split(";") if "=" in part)
    if set(rule) - {"FREQ", "INTERVAL", "WKST"} or rule.get("FREQ") not in FREQ:
        return None
    try:
        interval = int(rule.get("INTERVAL", "1"))
    except ValueError:
        raise Invalid("RRULE INTERVAL must be an integer") from None
    recur = f"+{interval}{FREQ[rule['FREQ']]}"
    return exact if exact in (recur, "+" + recur, "." + recur) else recur


STATUS = {"done": "COMPLETED", "cancelled": "CANCELLED", "next": "IN-PROCESS"}


class VTodo:
    """Parse once, then interpret a PUT's recurrence against the task identified by its UID."""

    def __init__(self, text):
        self.lines, root = parse_content(text)
        todos = list(root.children("VTODO"))
        for calendar in root.children("VCALENDAR"):
            todos.extend(calendar.children("VTODO"))
        if not todos:
            raise Invalid("no VTODO in the calendar object")
        # The task is the one that is not a moved occurrence of another.
        whole = [t for t in todos if not any(p[0] == "RECURRENCE-ID" for p in t.properties())]
        self.detached = len(whole) < len(todos)
        first, *self.others = whole or todos
        self.take(first)

    def take(self, todo):
        """Read TODO, one of the file's."""
        self.todo, self.first = todo, {}
        for name, params, value, _ in self.todo.properties():
            self.first.setdefault(name, (params, value))
        self.uid = self.text_of("UID")
        if not self.uid:
            raise Invalid("a VTODO needs a UID")
        status = (self.text_of("STATUS") or "NEEDS-ACTION").upper()
        self.state = {"COMPLETED": "done", "CANCELLED": "cancelled", "IN-PROCESS": "next"}.get(status, "todo")
        exact = (self.text_of("X-BRAIN-STATE") or "").lower()
        if exact in brain_tasks.STATES and (STATUS.get(exact, "NEEDS-ACTION") == status if "STATUS" in self.first
                                            else exact in brain_tasks.OPEN):
            self.state = exact

    def text_of(self, name):
        return unescape(self.first[name][1]) if name in self.first else None

    def when_of(self, name):
        return parse_when(*self.first[name]) if name in self.first else None

    def moment_of(self, name):
        """The moment of a time that the client wrote in a zone of its own."""
        params, value = self.first.get(name, ({}, ""))
        try:
            return datetime.strptime(value.strip(), "%Y%m%dT%H%M%S").replace(tzinfo=ZoneInfo(params["TZID"].strip('"')))
        except (KeyError, ValueError, OSError):  # none given, or none that is known here
            return None

    def fields(self, *, stored_list=None, had=None):
        if stored_list is not None and self.detached:
            raise Invalid("RECURRENCE-ID is not supported for weekday or date-list tasks")
        priority = None
        if "PRIORITY" in self.first and re.fullmatch(r"\s*[0-9]{1,9}\s*", self.first["PRIORITY"][1]):
            number = int(self.first["PRIORITY"][1])
            priority = None if number == 0 else "A" if number <= 4 else "B" if number == 5 else "C"
        dates = {}
        if stored_list is None:
            dates = {"scheduled": self.when_of("DTSTART"), "due": self.when_of("DUE"),
                     "recur": parse_rrule(self.first["RRULE"][1], self.text_of("X-BRAIN-RECUR"))
                     if "RRULE" in self.first else None}
        defaults = default_triggers(dates if stored_list is None else stored_list) + default_triggers(had or {})
        extra = "\n".join(extra_lines(self.lines, self.todo, stored_list is not None, defaults))
        categories = [unescape(c).strip() for name, _, value, _ in self.todo.properties() if name == "CATEGORIES"
                      for c in re.split(r"(?<!\\),", value) if c.strip()]
        # What a tag cannot hold becomes _, as for a projected note's Org tags.
        tags = sorted({tag for tag in map(brain_query.as_tag, categories) if tag})
        return {
            "extra": extra if 0 < len(extra) <= EXTRA_LIMIT else None,
            "uid": self.uid,
            "title": " ".join((self.text_of("SUMMARY") or "").splitlines()) or "(untitled)",
            "body": self.text_of("DESCRIPTION"),
            "state": self.state,
            "priority": priority,
            **dates,
            "tags": tags,
            "waiting_on": self.text_of("X-BRAIN-WAITING-ON"),
            "completed": self.when_of("COMPLETED"),
        }


def todos(text):
    """Every VTODO of a file, as todo() reads one."""
    todo = VTodo(text)
    found = [todo.fields()]
    for other in todo.others:
        todo.take(other)
        found.append(todo.fields())
    return found


def todo(text):
    """The first VTODO as task fields, plus its UID. Omitted fields are None."""
    return VTodo(text).fields()


# What brain reads into fields or writes itself; anything else in a VTODO
# (a client's alarms, subtask links, its own X- properties) is kept as written.
HANDLED = {"UID", "SUMMARY", "DESCRIPTION", "STATUS", "PRIORITY", "DUE", "DTSTART", "RRULE", "CATEGORIES",
           "COMPLETED", "PERCENT-COMPLETE", "DTSTAMP", "CREATED", "LAST-MODIFIED", "SEQUENCE",
           "X-BRAIN-STATE", "X-BRAIN-RECUR", "X-BRAIN-WAITING-ON", "X-BRAIN-TASK"}
# On these tasks the client edits an occurrence, not the series definition.
LIST_HANDLED = HANDLED | {"RDATE", "EXDATE", "EXRULE", "RECURRENCE-ID"}
EXTRA_LIMIT = 20000


# --- alarms -----------------------------------------------------------------
#
# An open task with a date and no alarm of its own is given one, so that a
# phone reminds its owner whatever its task app does by default: at the time
# when the date has one, at 09:00 on the day when it has none. The trigger is
# relative to the date (DTSTART for scheduled, DUE for due), so brain needs no
# time zone for it and it moves with the date. It is brain's alarm, made anew
# each time the task is read: when a client sends it back it is not kept as
# the client's, or it would outlive the date it was made for.

ALARM_MARK = "X-BRAIN-ALARM"
ALARM_DAY_SECONDS = 9 * 3600
DURATION = re.compile(r"^([+-])?P(?:([0-9]{1,9})W)?(?:([0-9]{1,9})D)?(?:T(?:([0-9]{1,9})H)?(?:([0-9]{1,9})M)?(?:([0-9]{1,9})S)?)?$")


def default_triggers(props):
    """[(RELATED, seconds after it)] for the dates in PROPS: one alarm for
    each date, and one when the two are the same moment."""
    found = []
    for field, related in (("scheduled", "START"), ("due", "END")):
        value = props.get(field)
        if value and not (field == "scheduled" and value == props.get("due")):
            timed = isinstance(brain_tasks.parse_when(value), datetime)
            found.append((related, 0 if timed else ALARM_DAY_SECONDS))
    return found


def default_alarms(props, title):
    """The VALARM lines brain adds to an open task with no alarm of its own."""
    if props.get("state", "todo") in brain_tasks.CLOSED:
        return []
    lines = []
    for related, seconds in default_triggers(props):
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{escape(title)}",
                  f"TRIGGER;RELATED={related}:PT{seconds // 3600}H" if seconds else f"TRIGGER;RELATED={related}:PT0S",
                  f"{ALARM_MARK}:default", "END:VALARM"]
    return lines


def is_default_alarm(alarm, defaults):
    """Is this VALARM one of brain's? It says so, or a
    client that rewrites alarms in its own words sent back nothing but what
    brain would write for the task's dates (DEFAULTS, from default_triggers)."""
    names, action, trigger = set(), "", None
    for name, params, value, _ in alarm.properties():
        names.add(name)
        if name == "ACTION":
            action = value.strip().upper()
        elif name == "TRIGGER":
            trigger = (params, value.strip().upper())
    if ALARM_MARK in names:
        return True
    if (action != "DISPLAY" or trigger is None or not names <= {"ACTION", "DESCRIPTION", "TRIGGER"}
            or any(isinstance(m, Component) for m in alarm.members)):
        return False
    params, value = trigger
    match = DURATION.match(value)
    if not match or params.get("VALUE", "DURATION").upper() != "DURATION":
        return False
    weeks, days, hours, minutes, seconds = (int(n or 0) for n in match.groups()[1:])
    after = (((weeks * 7 + days) * 24 + hours) * 60 + minutes) * 60 + seconds
    if match.group(1) == "-":
        after = -after
    return (params.get("RELATED", "START").upper(), after) in defaults


def extra_lines(lines, component, list_form, defaults=None):
    """Keep client properties and complete nested components, in received order."""
    handled = LIST_HANDLED if list_form else HANDLED
    for member in component.members:
        if isinstance(member, Component):
            if defaults is not None and member.name == "VALARM" and is_default_alarm(member, defaults):
                continue
            yield from lines[member.start:member.stop]
        elif member[0] not in handled:
            yield member[3]


def list_fragment(extra):
    """Only a parseable stored fragment can be filtered for a list-form GET."""
    if isinstance(extra, str):
        try:
            return parse_content(extra)
        except Invalid:
            pass
    return None


# --- writing ----------------------------------------------------------------

# What neither a TEXT value (RFC 5545, 3.1) nor XML 1.0 can hold.
CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f\ufffe\uffff]")


def escape(value):
    value = CONTROLS.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line):
    """Lines of at most 75 octets, continued with a space, not splitting a character."""
    data = line.encode()
    if len(data) <= 75:
        return line
    parts, start, limit = [], 0, 75
    while start < len(data):
        end = min(start + limit, len(data))
        while end < len(data) and (data[end] & 0xC0) == 0x80:
            end -= 1
        parts.append(data[start:end].decode())
        start, limit = end, 74
    return "\r\n ".join(parts)


def stamp(value):
    """A timestamp from the database as iCalendar UTC."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def when_line(name, value):
    when = brain_tasks.parse_when(value)
    if not isinstance(when, datetime):
        return f"{name};VALUE=DATE:{when.isoformat().replace('-', '')}"
    if when.tzinfo is None:
        return f"{name}:{when.strftime('%Y%m%dT%H%M%S')}"
    return f"{name}:{stamp(when)}"


def recurrence_line(props, which="scheduled"):
    """The standard recurrence property, if this date moves with the series."""
    if not props.get("recur"):
        return None
    rule = brain_tasks.parse_recur(props["recur"])
    if isinstance(rule, brain_tasks.OrgInterval):
        return f"RRULE:FREQ={UNIT[rule.unit]};INTERVAL={rule.count}"
    if which != "scheduled":
        return None
    if isinstance(rule, brain_tasks.Weekdays):
        return "RRULE:FREQ=WEEKLY;BYDAY=" + ",".join(DAY_CODES[day] for day in rule.days)
    start = date.fromisoformat(props["scheduled"])
    future = ",".join(day.isoformat().replace("-", "") for day in rule.days if day > start)
    return "RDATE;VALUE=DATE:" + future if future else None


def calendar(task, uid):
    """A task as a VCALENDAR holding one VTODO."""
    props = task["props"]
    state = props.get("state", "todo")
    status = STATUS.get(state, "NEEDS-ACTION")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//brain//tasks//EN", "BEGIN:VTODO",
             f"UID:{escape(uid)}", f"DTSTAMP:{stamp(task['updated_at'])}",
             f"CREATED:{stamp(task['created_at'])}", f"LAST-MODIFIED:{stamp(task['updated_at'])}",
             f"SUMMARY:{escape(task['title'] or '(untitled)')}", f"STATUS:{status}",
             f"X-BRAIN-STATE:{state}"]
    if task.get("body"):
        lines.append(f"DESCRIPTION:{escape(task['body'])}")
    if props.get("priority"):
        lines.append(f"PRIORITY:{ {'A': 1, 'B': 5, 'C': 9}[props['priority']] }")
    if props.get("scheduled"):
        lines.append(when_line("DTSTART", props["scheduled"]))
    if props.get("due"):
        lines.append(when_line("DUE", props["due"]))
    if props.get("recur"):
        if recurrence := recurrence_line(props):
            lines.append(recurrence)
        lines.append(f"X-BRAIN-RECUR:{escape(props['recur'])}")
    if task.get("tags"):
        lines.append("CATEGORIES:" + ",".join(escape(t) for t in task["tags"]))
    if props.get("waiting_on"):
        lines.append(f"X-BRAIN-WAITING-ON:{escape(props['waiting_on'])}")
    if props.get("closed") and state in brain_tasks.CLOSED:
        lines.append(f"COMPLETED:{stamp(props['closed'])}")
        if state == "done":
            lines.append("PERCENT-COMPLETE:100")
    if task.get("number") is not None:
        lines.append(f"X-BRAIN-TASK:task:{task['number']}")
    has_alarm = False
    extra = props.get("ical_extra")
    if isinstance(extra, str) and extra:
        if props.get("recur") and not brain_tasks.RECUR.fullmatch(props["recur"]):
            if parsed := list_fragment(extra):
                raw, fragment = parsed
                lines.extend(extra_lines(raw, fragment, list_form=True))
                has_alarm = any(fragment.children("VALARM"))
        else:
            lines.extend(extra.split("\n"))
            has_alarm = "BEGIN:VALARM" in extra.upper()
    if not has_alarm:
        lines += default_alarms(props, task["title"] or "(untitled)")
    lines += ["END:VTODO", "END:VCALENDAR"]
    return "\r\n".join(fold(line) for line in lines) + "\r\n"


# --- the calendar -----------------------------------------------------------
#
# A calendar app shows events, not tasks, so brain serves each date of an
# open task as an event as well: read only, a view of the task and nothing
# stored. It carries no alarm, since the task has one (above) and a phone
# with both a task app and a calendar would ring twice.

EVENT_DATES = ("scheduled", "due")
# How long a date with a time lasts on a calendar: a task has no end.
EVENT_MINUTES = 30


def event_dates(props):
    """The dates of a task that are events, of EVENT_DATES: each date of an
    open task, and only scheduled when the two are the same moment."""
    if props.get("state", "todo") in brain_tasks.CLOSED:
        return []
    return [which for which in EVENT_DATES
            if props.get(which) and not (which == "due" and props["due"] == props.get("scheduled"))]


def event_uid(task, which):
    return f"{task['id']}-{which}"


def event(task, which):
    """One date of a task (WHICH, of event_dates) as a VCALENDAR holding one
    VEVENT: at the time for EVENT_MINUTES when the date has one, the whole
    day when it has none, repeating as the task does."""
    props = task["props"]
    title = task["title"] or "(untitled)"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//brain//calendar//EN", "BEGIN:VEVENT",
             f"UID:{event_uid(task, which)}", f"DTSTAMP:{stamp(task['updated_at'])}",
             f"CREATED:{stamp(task['created_at'])}", f"LAST-MODIFIED:{stamp(task['updated_at'])}",
             f"SUMMARY:{escape(title if which == 'scheduled' else 'Due: ' + title)}",
             when_line("DTSTART", props[which])]
    if isinstance(brain_tasks.parse_when(props[which]), datetime):
        lines.append(f"DURATION:PT{EVENT_MINUTES}M")
    if task.get("body"):
        lines.append(f"DESCRIPTION:{escape(task['body'])}")
    hourly_day = props.get("recur", "").endswith("h") and "T" not in props[which]  # brain leaves such a date in place
    if not hourly_day and (recurrence := recurrence_line(props, which)):
        lines.append(recurrence)
    if task.get("number") is not None:
        lines.append(f"X-BRAIN-TASK:task:{task['number']}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(fold(line) for line in lines) + "\r\n"
