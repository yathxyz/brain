"""Tasks: what their props may hold, how a repeating task moves on when it
is done, and how a write made against an older revision merges with what
changed since. Pure functions, shared by the service and its CalDAV face.

A task's props (docs/API.md):
  state       todo, next, waiting, hold, someday (open); done, cancelled (closed)
  priority    A, B or C
  due         a date (2026-10-20) or a time (2026-10-20T10:00, with or
  scheduled   without an offset; without one it is local time, like Org's)
  recur       an Org repeater: +1w (from the old date), ++1w (from the old
              date, past today), .+1w (from the day it was done); h d w m y
              or weekdays: tue,thu (after both the scheduled and completion days)
              or dates:2026-12-04,2026-12-18 (one published date at a time)
  waiting_on  free text: who or what it waits on
  closed      set by brain when the task is done or cancelled
"""

import calendar
import re
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from heapq import merge as merge_sorted
from itertools import groupby, islice
from math import gcd
from typing import NamedTuple

OPEN = ("todo", "next", "waiting", "hold", "someday")
CLOSED = ("done", "cancelled")
STATES = OPEN + CLOSED
PRIORITIES = ("A", "B", "C")
# Writable fields, and service-owned marks set by transitions.
FIELDS = ("state", "priority", "due", "scheduled", "recur", "waiting_on")
EXHAUSTED_THROUGH = "date_list_exhausted_through"
STAMPS = ("closed", "last_done", EXHAUSTED_THROUGH)
WHEN = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?)?$")
RECUR = re.compile(r"^(\+|\+\+|\.\+)([1-9]\d{0,3})([hdwmy])$")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DATE_LIST_LIMIT = 366
BATCH_LIMIT = 500  # operations, not source lines
PROJECTION_LIMIT = 64  # per task, across due and scheduled together
DEPTH_LIMIT = 32  # nested lists and quotes; what is deeper is read as text
FENCE = re.compile(r"(`{3,}|~{3,})([^\r\n]*)")
LIST_ITEM = re.compile(r"(?:[-+*]|(?P<number>[0-9]{1,9})[.)])(?P<space> +|$)")
THEMATIC_BREAK = re.compile(r"([-*_])(?:[ \t]*\1){2,}[ \t]*[\r\n]*$")
ATX_HEADING = re.compile(r"#{1,6}(?= |$)")
SETEXT_UNDERLINE = re.compile(r"(?:=+|-+) *")
BLOCK_QUOTE = re.compile(r" {0,3}>[ \t]?")
CHECKBOX = re.compile(r"\[([ xX])\](?=[ \t\r\n]|$)")
BACKTICKS = re.compile(r"`+")
SPACES = re.compile(" *")
RAW_HTML = re.compile(r"<(pre|script|style|textarea)(?=[ >]|$)", re.I)
BLOCK_TAG = re.compile(
    r"</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|"
    r"details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|"
    r"head|header|hgroup|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|"
    r"optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|"
    r"track|ul)(?= |/?>|$)", re.I)
TAG_NAME = r"[a-zA-Z][a-zA-Z0-9-]*"
ATTRIBUTE = r"""[ \t]+[a-zA-Z_:][a-zA-Z0-9_:.-]*(?:[ \t]*=[ \t]*(?:'[^']*'|"[^"]*"|[^ \t\r\n"'=<>`]+))?"""
COMPLETE_TAG = re.compile(rf"(?:<{TAG_NAME}(?:{ATTRIBUTE})*[ \t]*/?>|</{TAG_NAME}[ \t]*>)[ \t]*")
INLINE_MARK = re.compile(rf"`+|<!--|{COMPLETE_TAG.pattern}")


class Invalid(ValueError):
    """A task field brain cannot take; the message says which and why."""


class OrgInterval(NamedTuple):
    kind: str
    count: int
    unit: str


class Weekdays(NamedTuple):
    days: tuple[int, ...]

    def contains(self, day):
        return day.weekday() in self.days

    def after(self, day):
        weekday = day.weekday()
        return day + timedelta(days=min((target - weekday) % 7 or 7 for target in self.days))


class DateList(NamedTuple):
    days: tuple[date, ...]

    def contains(self, day):
        idx = bisect_right(self.days, day)
        return idx > 0 and self.days[idx - 1] == day

    def after(self, day):
        idx = bisect_right(self.days, day)
        return self.days[idx] if idx < len(self.days) else None


def check_date_list_size(value):
    if value.count(",") >= DATE_LIST_LIMIT:
        raise Invalid(f"a date list may hold at most {DATE_LIST_LIMIT} dates")


def parse_recur(value):
    if isinstance(value, str):
        if match := RECUR.fullmatch(value):
            return OrgInterval(match[1], int(match[2]), match[3])
        if value.startswith("dates:"):
            check_date_list_size(value)
            days = []
            for text in value.removeprefix("dates:").split(","):
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
                    raise Invalid("dates: needs dates written YYYY-MM-DD, separated by commas")
                day = parse_when(text)
                if days and day <= days[-1]:
                    raise Invalid("list dates once each, in increasing order")
                days.append(day)
            return DateList(tuple(days))
        names = value.split(",")
        if all(name in WEEKDAYS for name in names):
            if len(set(names)) != len(names):
                raise Invalid("list each weekday only once")
            return Weekdays(tuple(WEEKDAYS.index(name) for name in names))
    raise Invalid("recur needs an Org repeater (+1w, ++1d, .+2m), weekdays (tue,thu), "
                  "or listed dates (dates:2026-12-04,2026-12-18)")


def parse_when(value):
    """A date or a datetime; a datetime without an offset stays naive (local)."""
    if not isinstance(value, str) or not WHEN.match(value):
        raise Invalid(f"{value!r} is not a date (2026-10-20) or a time (2026-10-20T10:00)")
    try:
        if "T" not in value:
            return date.fromisoformat(value)
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if when.tzinfo:
            when.astimezone(timezone.utc)
        return when
    except (ValueError, OverflowError):
        raise Invalid(f"{value!r} is not a real date") from None


def format_when(value):
    if isinstance(value, datetime):
        text = value.isoformat(timespec="minutes" if value.second == 0 else "seconds")
        return text.replace("+00:00", "Z")
    return value.isoformat()


def check(props):
    """Validate the task and return its parsed repeater. Unknown keys belong
    to the writer (an importer's source, say)."""
    state = props.get("state", "todo")
    if state not in STATES:
        raise Invalid(f"state must be one of {', '.join(STATES)}")
    if props.get("priority") not in (None, *PRIORITIES):
        raise Invalid("priority must be A, B or C")
    for key in ("due", "scheduled"):
        if props.get(key) is not None:
            parse_when(props[key])
    recur = props.get("recur")
    rule = None
    if recur is not None:
        rule = parse_recur(recur)
        if isinstance(rule, OrgInterval):
            if props.get("due") is None and props.get("scheduled") is None:
                raise Invalid("a repeating task needs a due or scheduled date")
            if rule.unit == "h" and not any("T" in str(props.get(k) or "") for k in ("due", "scheduled")):
                raise Invalid("an hourly repeater needs a time, not a date")
        else:
            scheduled = props.get("scheduled")
            if not scheduled or "T" in scheduled:
                raise Invalid("this repeater needs a scheduled date without a time")
            if not rule.contains(parse_when(scheduled)):
                raise Invalid("scheduled must be one of the listed days")
    if props.get("waiting_on") is not None and not isinstance(props["waiting_on"], str):
        raise Invalid("waiting_on is text")
    return rule


def shift(value, count, unit):
    """value moved count units on; months and years keep the day where they
    can and clamp it where they cannot (Jan 31 + 1m = Feb 28)."""
    if unit in "hdw":
        hours = {"h": 1, "d": 24, "w": 24 * 7}[unit] * count
        if unit == "h":
            return value + timedelta(hours=hours)
        return value + timedelta(days=hours // 24)
    months = count * (12 if unit == "y" else 1)
    year, month = divmod(value.month - 1 + months, 12)
    year += value.year
    day = min(value.day, calendar.monthrange(year, month + 1)[1])
    return value.replace(year=year, month=month + 1, day=day)


def now_like(value, now):
    """now, as the same kind of value as value: a date, a naive or an aware time."""
    if not isinstance(value, datetime):
        return now.date()
    if value.tzinfo is None:
        return now.replace(tzinfo=None)
    return now.astimezone(value.tzinfo)


def _subday_date(value, count, unit):
    return unit == "h" and count < 24 and not isinstance(value, datetime)


def restart(old, now, count, unit):
    """The .+ value after completion at now, in the field's original precision."""
    if _subday_date(old, count, unit):
        return (now.astimezone(timezone.utc) if now.tzinfo else now).date()
    here = now_like(old, now)
    if isinstance(old, datetime) and unit != "h":
        here = old.replace(year=here.year, month=here.month, day=here.day)
    return shift(here, count, unit)


def repeat(props, now, rule=None):
    """Fields for the next occurrence, or None at the end of a date list.
    For an Org interval, both due and scheduled advance:
      +N   once, from the old date (catching up one step at a time)
      ++N  from the old date, as many steps as it takes to pass now
      .+N  from the completion day, keeping the old clock (hours: from now)
    """
    if rule is None:
        rule = parse_recur(props["recur"])
    if not isinstance(rule, OrgInterval):
        day = parse_when(props["scheduled"])
        if isinstance(rule, Weekdays):
            day = max(day, now.astimezone(timezone.utc).date())
        following = rule.after(day)
        return {"scheduled": following.isoformat()} if following is not None else None
    kind, count, unit = rule
    moved = {}
    for key in ("due", "scheduled"):
        if props.get(key) is None:
            continue
        old = parse_when(props[key])
        if kind == ".+":
            new = restart(old, now, count, unit)
        elif _subday_date(old, count, unit):
            new = old
        elif kind == "+":
            new = shift(old, count, unit)
        else:  # ++
            here = now_like(old, now)
            while True:
                new = shift(old, count, unit)
                if new <= old:
                    raise Invalid("repeater did not advance the date")
                if new > here:
                    break
                if unit in "hdw":
                    # Fixed stride: skip missed occurrences without losing phase.
                    stride = new - old
                    new += ((here - new) // stride + 1) * stride
                    break
                old = new  # months and years must keep intermediate clamps
        moved[key] = format_when(new)
    return moved


def markdown_fence(content, opened=None):
    """The open fence after this line, starting after any container/indent."""
    marker = FENCE.match(content)
    if opened:
        if marker and marker[1].startswith(opened) and not marker[2].strip(" \t"):
            return None
    elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
        return marker[1]
    return opened


def _html_end(content, paragraph):
    """HTML block terminator: a delimiter, '' for a blank line, or None for prose."""
    if content.startswith("<"):
        if raw := RAW_HTML.match(content):
            return f"</{raw[1].lower()}>"
        for opener, closer in (("<!--", "-->"), ("<?", "?>"), ("<![CDATA[", "]]>")):
            if content.startswith(opener):
                return closer
        if re.match(r"<![A-Z]", content):
            return ">"
        # A complete standalone tag, unlike a block tag such as <div>, does
        # not interrupt a paragraph. Neither form ends at a matching end tag.
        if BLOCK_TAG.match(content) or (not paragraph and COMPLETE_TAG.fullmatch(content)):
            return ""
    return None


def _closes_html(content, end):
    if end == "-->":
        # After a close, a real comment can reopen on the same line, but
        # a complete tag's attribute values are literal.
        pos = 0
        while (close := content.find(end, pos)) >= 0:
            for token in INLINE_MARK.finditer(content, close + len(end)):
                if content.startswith("<!--", token.start()):
                    pos = token.end()
                    break
            else:
                return True
        return False
    return end in content.lower() if end else not content.strip(" ")


def _container_prefix(line, containers):
    """Consume the existing quote markers (None) and list indents (widths)
    in order. Parent prefixes still count inside a literal block, but new
    quote/list markers there are just text. Columns use expanded tabs."""
    pos = 0
    for i, indent in enumerate(containers):
        if indent is None:
            if not (quote := BLOCK_QUOTE.match(line, pos)):
                return i, pos
            pos = quote.end()
        elif line.startswith(" " * indent, pos):
            pos += indent
        elif not line[pos:].strip(" "):
            pos = len(line)  # a blank continuation needs no list indentation
        else:
            return i, pos
    return len(containers), pos


def _heading(content, paragraph):
    return ATX_HEADING.match(content) or (paragraph and SETEXT_UNDERLINE.fullmatch(content))


def _list_item(line, pos, paragraph):
    item = LIST_ITEM.match(line, pos)
    if item and paragraph and item["number"] and int(item["number"]) != 1:
        return None  # ordered lists must start at 1 to interrupt a paragraph
    return item


def _last_backticks(lines, start, containers):
    """Last delimiter of each width in this paragraph. Thus an unmatched
    opener is literal, without searching the rest of the body per run."""
    last = {}
    end = start
    while end < len(lines):
        line = lines[end]
        if end > start:
            layout = line.rstrip("\r\n").expandtabs(4)
            matched, pos = _container_prefix(layout, containers)
            offset = SPACES.match(layout, pos).end()
            content = layout[offset:]
            if matched != len(containers) or not content:
                break
            # Blocks take precedence over inline code.
            if offset <= pos + 3 and (
                THEMATIC_BREAK.fullmatch(content) or _heading(content, True) or content.startswith(">")
                or markdown_fence(content) or _html_end(content, True) is not None
                or _list_item(layout, offset, True)
            ):
                break
        for run in BACKTICKS.finditer(line):
            last[run.end() - run.start()] = (end, run.start())
        end += 1
    return end, last


def _body_lines(text):
    # Markdown line endings only (unlike str.splitlines), kept byte for byte.
    return re.findall(r"[^\r\n]+(?:\r\n?|\n|$)|\r\n?|\n", text)


def _checkboxes(lines):
    """Yield (line index, tick offset, inline comment ranges) for real items.
    A comment with no end on the step line has an open-ended range."""
    containers = []
    fence = html = None
    span = paragraph_end = 0
    paragraph = False
    inline_comment = False
    for i, line in enumerate(lines):
        layout = line.rstrip("\r\n").expandtabs(4)
        matched, pos = _container_prefix(layout, containers)
        if matched < len(containers):
            # A block cannot outlive its container. Re-read the remainder
            # of *this line* for new containers, fences and HTML openers.
            del containers[matched:]
            fence = html = None
            paragraph = False
            span = 0
            paragraph_end = i
        if fence:
            offset = SPACES.match(layout, pos).end()
            if offset <= pos + 3:
                fence = markdown_fence(layout[offset:], fence)
            continue
        if html is not None:
            if _closes_html(layout[pos:], html):
                html = None
            continue
        mark = None
        cursor = 0
        if inline_comment:
            # Comments in prose (including step text) can hide subsequent
            # lines. Never publish their contents because an indent changed.
            close = line.find("-->")
            if close < 0:
                continue
            inline_comment = False
            cursor = close + 3
            paragraph = bool(line[cursor:].strip())
        elif not span:
            while True:
                offset = SPACES.match(layout, pos).end()
                in_paragraph, paragraph = paragraph, False
                content = layout[offset:]
                if (not content or offset > pos + 3 or len(containers) >= DEPTH_LIMIT or THEMATIC_BREAK.fullmatch(content)
                        or _heading(content, in_paragraph)):
                    break
                if quote := BLOCK_QUOTE.match(layout, pos):
                    containers.append(None)
                    pos = quote.end()
                    continue
                if item := _list_item(layout, offset, in_paragraph):
                    padding = len(item["space"])
                    if not 1 <= padding <= 4 or item.end() == len(layout):
                        padding = 1  # extra spaces may start indented code
                    indent = item.start("space") - pos + padding
                    containers.append(indent)
                    pos = min(pos + indent, len(layout))
                    if CHECKBOX.match(layout, pos):
                        # Only spaces, list markers and '>' precede this box.
                        mark = line.index("[") + 1
                    continue
                if fence := markdown_fence(content):
                    break
                if (end := _html_end(content, in_paragraph)) is not None:
                    if not _closes_html(content, end):
                        html = end
                    break
                paragraph = True
                break
            if not paragraph:
                paragraph_end = i + 1
                continue
        comments = []
        if "`" in line and i >= paragraph_end:
            paragraph_end, last = _last_backticks(lines, i, containers)
        while token := (BACKTICKS if span else INLINE_MARK).search(line, cursor):
            start = token.start()
            cursor = token.end()
            back = start
            while back and line[back - 1] == "\\":
                back -= 1
            escaped = (start - back) % 2
            if line[start] == "<":
                if escaped:
                    cursor = start + 1  # the escaped '<' does not start a tag
                    continue
                if not line.startswith("<!--", start):
                    continue
                close = line.find("-->", cursor)
                if mark is not None:
                    comments.append((start, None if close < 0 else close + 3))
                if close < 0:
                    inline_comment = True
                    paragraph = False
                    paragraph_end = i + 1
                    break
                cursor = close + 3
            else:
                length = cursor - start
                if span:
                    if length == span:
                        span = 0
                elif last.get(length - escaped, (-1, -1)) > (i, start):
                    span = length - escaped
        if mark is not None:
            yield i, mark, comments


def reset_checklist(text):
    """Untick Markdown list markers, leaving code and all other bytes alone."""
    if "[x]" not in text and "[X]" not in text:
        return text
    lines = _body_lines(text)
    for i, mark, _ in _checkboxes(lines):
        line = lines[i]
        if line[mark] != " ":
            lines[i] = line[:mark] + " " + line[mark + 1:]
    return "".join(lines)


def _unchecked_step(line, mark, comments):
    start = mark + 2
    if not comments:
        return "- [ ]" + line[start:].rstrip("\r\n")
    parts = ["- [ ]"]
    for begin, end in comments:
        parts.append(line[start:begin])
        if end is None:
            return "".join(parts)
        start = end
    parts.append(line[start:].rstrip("\r\n"))
    return "".join(parts)


def replace_checklist(text, source):
    """Copy only step text, as a flat unchecked list: context lines from the
    note (a parent bullet, quote, or an explanation) do not come with it."""
    note = _body_lines(source)
    steps = [_unchecked_step(note[i], mark, comments) for i, mark, comments in _checkboxes(note)]
    lines = _body_lines(text or "")
    old = list(_checkboxes(lines))
    if not steps and not old:
        return text
    first = old[0][0] if old else 0
    for i, _, comments in old:
        # Do not turn a task's multiline annotation into live Markdown by
        # removing its opener along with the old step.
        lines[i] = lines[i][comments[-1][0]:] if comments and comments[-1][1] is None else ""
    if old:
        lines = list(filter(None, lines))
    if not steps:
        return "".join(lines)
    # A new list before indented task text could turn a code example into
    # live nested items. Prefer the end in that case, unless the end itself
    # is inside a protected block; then isolate the list in its own quote.
    following = next((i for i in range(first, len(lines)) if lines[i].strip(" \t\r\n")), None)
    at = first
    if following is not None and lines[following].startswith(("  ", "\t", " \t")):
        lines.append("- [ ]")
        can_append = any(i == len(lines) - 1 for i, _, _ in _checkboxes(lines))
        lines.pop()
        if can_append:
            at = len(lines)
        else:
            steps = ["> " + step for step in steps]
            if first and lines[first - 1].strip(" \t\r\n"):
                steps.insert(0, "")  # don't rejoin a preceding quoted block
            if first == following:
                steps.append("")  # blank line ends the quotation before the example
    elif first == following:
        content = lines[first].strip(" \t\r\n").expandtabs(4)
        if _html_end(content, False) == "" and not BLOCK_TAG.match(content):
            steps.append("")  # a standalone custom tag cannot interrupt a paragraph
    ending = re.search(r"\r\n?|\n", text or "")
    newline = ending[0] if ending else "\n"
    block = newline.join(steps)
    if at and not lines[at - 1].endswith(("\r", "\n")):
        block = newline + block
    if at < len(lines) or (text or "").endswith(("\r", "\n")):
        block += newline
    lines.insert(at, block)
    return "".join(lines)


def apply(current, changes, now, *, resume_on_extension):
    """New props and the series transition: advanced, ended, or None."""
    props = {**current}
    for key, value in changes.items():
        if value is None:
            props.pop(key, None)
        else:
            props[key] = value
    props.setdefault("state", "todo")
    was_open = current.get("state", "todo") in OPEN
    rule = check(props)
    exhausted = None
    if props.get("recur") != current.get("recur") or props.get("scheduled") != current.get("scheduled"):
        exhausted = props.pop(EXHAUSTED_THROUGH, None)
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    if props["state"] in CLOSED and was_open:
        if rule is not None:
            try:
                moved = repeat(props, now, rule)
            except Invalid:
                raise
            except (OverflowError, ValueError):
                # timedelta overflows; replacing a month or year raises ValueError.
                raise Invalid("next occurrence is outside the calendar range") from None
            props["last_done"] = stamp
            if moved is None:
                props["closed"] = stamp
                props[EXHAUSTED_THROUGH] = props["scheduled"]
                return props, "ended"
            props.update(moved, state="todo")
            return props, "advanced"
        props["closed"] = stamp
    elif props["state"] in OPEN:
        props.pop("closed", None)
        props.pop(EXHAUSTED_THROUGH, None)
    elif exhausted and isinstance(rule, DateList) and resume_on_extension:
        # Only a final completion stamps a list. Extending that exact list
        # starts its first new occurrence without recording another completion.
        previous = parse_recur(current["recur"]).days
        size = len(previous)
        if previous[-1].isoformat() == exhausted and len(rule.days) > size and rule.days[:size] == previous:
            props.update(scheduled=rule.days[size].isoformat(), state="todo")
            props.pop("closed")
            return props, "advanced"
    return props, None


def merge(base, current, incoming):
    """Fields of a write made against base, given that the task is now
    current. A field the writer left as it was in base is not written (so a
    stale copy does not undo a newer change); a field it changed is written,
    and where the task had changed it too, the write wins and the clash is
    reported. Returns (fields to write, clashes)."""
    write, clashes = {}, []
    for key, value in incoming.items():
        if value == base.get(key):
            continue
        if current.get(key) != base.get(key) and current.get(key) != value:
            clashes.append({"field": key, "was": current.get(key), "base": base.get(key), "now": value})
        write[key] = value
    return write, clashes


def sort_key(props, title):
    """Open before closed, then by priority, then by the earliest of due and
    scheduled, then by title."""
    when = min((str(props[k]) for k in ("due", "scheduled") if props.get(k)), default="9999")
    return (props.get("state", "todo") in CLOSED, props.get("priority") or "B", when, title or "")


def _seek_months(anchor, months, steps):
    """Jump whole intervals without regaining a day lost in a shorter month."""
    day = anchor.day
    if day > 28:
        # Inspect each visited month once; only February varies by year.
        period = 12 // gcd(12, months)
        for i in range(1, min(steps, period) + 1):
            y, m = divmod(anchor.month - 1 + i * months, 12)
            year, month = anchor.year + y, m + 1
            day = min(day, calendar.monthrange(year, month)[1])
            if month == 2 and day == 29:
                stride = period * months // 12  # years between visited Februaries
                visits = 1 + (steps - i) // period
                if any(not calendar.isleap(year + k * stride)
                       for k in range(min(visits, 400 // gcd(400, stride)))):
                    day = 28
            if day == 28:
                break
    return shift(anchor.replace(day=day), steps * months, "m")


def occurrence_key(when):
    """Group by the displayed day, then order times by instant. Floating
    times use their wall clock but aren't equal to offset times."""
    if not isinstance(when, datetime):
        return (when.toordinal(), False, 0, False)
    seconds = (when.hour * 60 + when.minute) * 60 + when.second
    offset = when.utcoffset()
    return (when.toordinal(), True, seconds - (offset.total_seconds() if offset else 0), offset is not None)


def projections(props, start, end):
    """Later due/scheduled occurrences in [start, end), assuming each cycle
    is completed on time. Never use the query date as a completion date."""
    rule = parse_recur(props["recur"])
    if not isinstance(rule, OrgInterval):
        # Seek into the window; a separate deadline isn't part of the series.
        day = date.fromordinal(max(parse_when(props["scheduled"]).toordinal(), start.toordinal() - 1))
        for _ in range(PROJECTION_LIMIT):
            try:
                day = rule.after(day)
            except OverflowError:
                return
            if day is None or day >= end:
                return
            yield occurrence_key(day), day, "scheduled"
        return
    kind, count, unit = rule
    fields = {k: parse_when(props[k]) for k in ("scheduled", "due") if props.get(k)}
    # A date-only reminder cannot drive a subday series.
    moving = {k: v for k, v in fields.items() if not _subday_date(v, count, unit)}
    if not moving:
        return
    driver = next(iter(moving))

    def dates(field):
        companion = kind == ".+" and field != driver
        anchor = moving[driver if companion else field]
        try:
            if field not in moving:
                # A subday restart completes at least once on each UTC day.
                # Seek and emit those days directly, not once per clock tick.
                first = restart(fields[field], anchor, count, unit)
                for ordinal in range(max(first, start).toordinal(), end.toordinal()):
                    when = date.fromordinal(ordinal)
                    yield occurrence_key(when), when, field
                return
            # For a restart the companion's calendar day may differ across offsets.
            floor = date.fromordinal(max(1, start.toordinal() - (2 if companion else 0)))
            if isinstance(anchor, datetime):
                floor = datetime.combine(floor, datetime.min.time(), anchor.tzinfo)
            if unit in "hdw" and floor > anchor:
                step = shift(anchor, count, unit) - anchor
                anchor += step * max(0, (floor - anchor) // step - 1)
            elif unit in "my" and floor > anchor:
                months = count * (12 if unit == "y" else 1)
                elapsed = (floor.year - anchor.year) * 12 + floor.month - anchor.month
                # Keep the preceding completion, including a companion across a month boundary.
                skipped = elapsed // months - 2
                if skipped > 0:
                    anchor = _seek_months(anchor, months, skipped)
            while True:
                following = shift(anchor, count, unit)
                when = following
                if companion:
                    clock = anchor if isinstance(anchor, datetime) else datetime.combine(anchor, datetime.min.time())
                    now = clock.astimezone(timezone.utc) if clock.tzinfo else clock.replace(tzinfo=timezone.utc)
                    when = restart(moving[field], now, count, unit)
                if when.toordinal() >= end.toordinal():
                    return
                if when.toordinal() >= start.toordinal():
                    yield occurrence_key(when), when, field
                anchor = following
        except (OverflowError, ValueError):
            return  # next occurrence past the last representable date

    by_time = lambda item: item[0]
    projected = fields if kind == ".+" else moving
    streams = merge_sorted(*(dates(k) for k in projected), key=by_time)
    for key, group in islice(groupby(streams, key=by_time), PROJECTION_LIMIT):
        _, when, field = next(group)
        yield key, when, "due+scheduled" if next(group, None) is not None else field


def finished(blocker, last_done):
    """Whether what a task waits for has happened: BLOCKER (state, last_done,
    deleted_at) is done, or, as a repeating task never stays done, was
    completed since the wait was set, when its stamp was LAST_DONE. Cancelled
    or deleted, it will not happen, and its waiters stay blocked until the
    owner says what then."""
    if blocker["deleted_at"] is not None or blocker["state"] == "cancelled":
        return False
    return blocker["state"] == "done" or blocker["last_done"] != last_done


def may(waits):
    """What a task with these waits may do now: go, prepare (read, research
    and write documents, but build nothing) or wait."""
    holding = [wait for wait in waits if not wait["finished"] and wait["ahead"] is None]
    if not holding:
        return "go"
    return "prepare" if all(wait["prepare"] for wait in holding) else "wait"


def utcnow():
    return datetime.now(timezone.utc)
