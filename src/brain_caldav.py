"""brain's tasks over CalDAV (RFC 4791), for phone and desktop task apps.

Two calendar collections. /dav/tasks/ holds the tasks the caller's token
sees as VTODOs. A task's tags are its CATEGORIES, a tag that hides it among
them, so a task made in an app is open to every client of brain unless it is
given such a category there. /dav/calendar/ holds the dates of the open ones
among them as VEVENTs, for a calendar app: a view, read only, so a date is
changed on its task. Clients sign in with HTTP Basic: any user name, a brain
token as the password.

A write carries the ETag it was made against (If-Match). When the task has
changed since, the write is merged field by field instead of refused
(brain_tasks.merge), so an offline phone neither loses its change nor
undoes a newer one. Weekday and date-list completions may only act on
the occurrence the phone saw. A PUT never returns an ETag, since brain
may store something other than what was sent; clients fetch it again.

Supported: OPTIONS, PROPFIND (depth 0 and 1), REPORT calendar-query and
calendar-multiget, GET, HEAD, and PUT and DELETE of a task. Not:
sync-collection (clients fall back to comparing ETags under the collection's
ctag), MKCALENDAR, MOVE, writing an event.
"""

import re
import uuid
import xml.etree.ElementTree as ET
from datetime import timezone
from email.utils import format_datetime
from urllib.parse import quote, unquote, urlsplit

import brain_ical
import brain_server as core
import brain_tasks

DAV, CAL, CS = "DAV:", "urn:ietf:params:xml:ns:caldav", "http://calendarserver.org/ns/"
ET.register_namespace("D", DAV)
ET.register_namespace("C", CAL)
ET.register_namespace("CS", CS)
# The collections' paths and the names apps show for them.
LIST, LIST_NAME = "tasks", "Tasks"
CALENDAR, CALENDAR_NAME = "calendar", "Calendar"
# Closed tasks stay in a list this long, so a phone shows what was just done.
CLOSED_DAYS = 30
CONTENT_TYPE = "text/calendar; charset=utf-8; component=VTODO"
EVENT_CONTENT_TYPE = "text/calendar; charset=utf-8; component=VEVENT"
PREFIX = "/dav/"
# An event's resource name: the task's node id and which of its dates.
EVENT_NAME = re.compile(r"^([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})-(%s)\.ics$"
                        % "|".join(brain_ical.EVENT_DATES))


def q(namespace, name):
    return f"{{{namespace}}}{name}"


class Fail(core.Fail):
    pass


# --- the database side --------------------------------------------------------

COLLECTION = (
    "n.kind = 'task' AND n.deleted_at IS NULL"
    " AND (coalesce(n.props->>'state', 'todo') <> ALL(%s)"
    "      OR (n.props->>'closed') IS NULL"
    f"      OR (n.props->>'closed')::timestamptz > now() - interval '{CLOSED_DAYS} days')"
)
HREF_COLUMNS = (
    ", (SELECT i.value FROM identifier i WHERE i.node_id = n.id AND i.scheme = 'ical-uid' ORDER BY i.created_at, i.value LIMIT 1) AS uid"
    ", (SELECT i.value FROM identifier i WHERE i.node_id = n.id AND i.scheme = 'ical-href' ORDER BY i.created_at, i.value LIMIT 1) AS href_name"
)


def collection_tasks(cur):
    cur.execute(f"SELECT {core.NODE_COLUMNS}{HREF_COLUMNS} {core.NODE_FROM} WHERE {COLLECTION} ORDER BY n.id",
                (list(brain_tasks.CLOSED),))
    return cur.fetchall()


def ctag(cur):
    cur.execute(f"SELECT count(*) AS n, coalesce(md5(string_agg(n.id::text || ':' || n.revision, ','"
                f" ORDER BY n.id)), '') AS digest FROM node n WHERE {COLLECTION}",
                (list(brain_tasks.CLOSED),))
    row = cur.fetchone()
    return f"{row['n']}-{row['digest']}"


def uid_of(task):
    return task.get("uid") or str(task["id"])


def name_of(task):
    return task.get("href_name") or f"{uid_of(task)}.ics"


def etag_of(task):
    return f'"{task["revision"]}"'


def find_by_name(cur, name):
    """The task a resource name stands for: one a client named itself, one
    by its UID, or one by its node id. None when there is none."""
    for scheme, value in (("ical-href", name), ("ical-uid", name.removesuffix(".ics"))):
        cur.execute("SELECT node_id FROM identifier WHERE scheme = %s AND value = %s", (scheme, value))
        row = cur.fetchone()
        if row:
            return row["node_id"]
    try:
        nid = str(uuid.UUID(name.removesuffix(".ics")))
    except ValueError:
        return None
    cur.execute("SELECT id FROM node WHERE id = %s AND kind = 'task'", (nid,))
    row = cur.fetchone()
    return row and row["id"]


def find_by_uid(cur, uid):
    cur.execute("SELECT node_id FROM identifier WHERE scheme = 'ical-uid' AND value = %s", (uid,))
    row = cur.fetchone()
    if row:
        return row["node_id"]
    try:
        nid = str(uuid.UUID(uid))
    except ValueError:
        return None
    cur.execute("SELECT id FROM node WHERE id = %s AND kind = 'task'", (nid,))
    row = cur.fetchone()
    return row and row["id"]


def task_with_href(cur, nid, lock=False):
    cur.execute(f"SELECT {core.NODE_COLUMNS}{HREF_COLUMNS} {core.NODE_FROM} WHERE n.id = %s"
                + (" FOR UPDATE OF n" if lock else ""), (nid,))
    return cur.fetchone()


def calendar_events(cur):
    """Every event of the calendar as (task, which of its dates)."""
    return [(task, which) for task in collection_tasks(cur) for which in brain_ical.event_dates(task["props"])]


# --- XML ----------------------------------------------------------------------

def element(tag, *children, text=None):
    node = ET.Element(tag)
    node.text = text
    node.extend(children)
    return node


def href(path):
    return element(q(DAV, "href"), text=path)


def multistatus(responses):
    root = element(q(DAV, "multistatus"))
    root.extend(responses)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root)


def response(path, found, missing=()):
    """One <response>: the properties found (200) and those not (404)."""
    node = element(q(DAV, "response"), href(path))
    if found:
        node.append(element(q(DAV, "propstat"), element(q(DAV, "prop"), *found),
                            element(q(DAV, "status"), text="HTTP/1.1 200 OK")))
    if missing:
        node.append(element(q(DAV, "propstat"), element(q(DAV, "prop"), *(ET.Element(m) for m in missing)),
                            element(q(DAV, "status"), text="HTTP/1.1 404 Not Found")))
    return node


def privileges(*names):
    return element(q(DAV, "current-user-privilege-set"),
                   *(element(q(DAV, "privilege"), ET.Element(q(DAV, n))) for n in names))


def home_props(caller):
    return {
        q(DAV, "resourcetype"): lambda: element(q(DAV, "resourcetype"), ET.Element(q(DAV, "collection")),
                                                ET.Element(q(DAV, "principal"))),
        q(DAV, "displayname"): lambda: element(q(DAV, "displayname"), text="brain"),
        q(DAV, "current-user-principal"): lambda: element(q(DAV, "current-user-principal"), href(PREFIX)),
        q(DAV, "principal-URL"): lambda: element(q(DAV, "principal-URL"), href(PREFIX)),
        q(DAV, "owner"): lambda: element(q(DAV, "owner"), href(PREFIX)),
        q(CAL, "calendar-home-set"): lambda: element(q(CAL, "calendar-home-set"), href(PREFIX)),
        q(CAL, "calendar-user-address-set"): lambda: element(q(CAL, "calendar-user-address-set")),
        q(DAV, "current-user-privilege-set"): lambda: privileges("read"),
    }


def collection_props(cur, name=LIST_NAME, description="brain's tasks", component="VTODO", writable=True):
    """A collection's properties. The calendar shares the tasks' ctag: what
    it holds follows from them."""
    tag = []

    def get_ctag():
        if not tag:
            tag.append(ctag(cur))
        return tag[0]

    return {
        q(DAV, "resourcetype"): lambda: element(q(DAV, "resourcetype"), ET.Element(q(DAV, "collection")),
                                                ET.Element(q(CAL, "calendar"))),
        q(DAV, "displayname"): lambda: element(q(DAV, "displayname"), text=name),
        q(CAL, "calendar-description"): lambda: element(q(CAL, "calendar-description"), text=description),
        q(CAL, "supported-calendar-component-set"): lambda: element(
            q(CAL, "supported-calendar-component-set"), ET.Element(q(CAL, "comp"), name=component)),
        q(CS, "getctag"): lambda: element(q(CS, "getctag"), text=get_ctag()),
        q(DAV, "getetag"): lambda: element(q(DAV, "getetag"), text=f'"{get_ctag()}"'),
        q(DAV, "owner"): lambda: element(q(DAV, "owner"), href(PREFIX)),
        q(DAV, "current-user-principal"): lambda: element(q(DAV, "current-user-principal"), href(PREFIX)),
        q(DAV, "current-user-privilege-set"): lambda: privileges(
            *(("read", "write", "write-content", "write-properties", "bind", "unbind") if writable else ("read",))),
        q(DAV, "supported-report-set"): lambda: element(q(DAV, "supported-report-set"), *(
            element(q(DAV, "supported-report"), element(q(DAV, "report"), ET.Element(q(CAL, r))))
            for r in ("calendar-multiget", "calendar-query"))),
    }


def calendar_props(cur):
    return collection_props(cur, CALENDAR_NAME, "the dates of brain's open tasks", "VEVENT", writable=False)


def task_props(task, which=None):
    """A task's properties as a resource; as the event of WHICH date when given."""
    def data():
        text = brain_ical.event(task, which) if which else brain_ical.calendar(task, uid_of(task))
        return element(q(CAL, "calendar-data"), text=text)

    return {
        q(DAV, "resourcetype"): lambda: ET.Element(q(DAV, "resourcetype")),
        q(DAV, "getetag"): lambda: element(q(DAV, "getetag"), text=etag_of(task)),
        q(DAV, "getcontenttype"): lambda: element(q(DAV, "getcontenttype"),
                                                  text=EVENT_CONTENT_TYPE if which else CONTENT_TYPE),
        q(DAV, "getlastmodified"): lambda: element(q(DAV, "getlastmodified"),
                                                   text=format_datetime(task["updated_at"].astimezone(timezone.utc),
                                                                        usegmt=True)),
        q(CAL, "calendar-data"): data,
    }


def answer(path, available, wanted):
    """The requested properties (all but calendar-data when none were named)."""
    if wanted is None:
        wanted = [name for name in available if name != q(CAL, "calendar-data")]
    found = [available[name]() for name in wanted if name in available]
    missing = [name for name in wanted if name not in available]
    return response(path, found, missing)


def wanted_props(body):
    """The property names a PROPFIND or REPORT asks for; None for allprop."""
    if not body.strip():
        return None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise Fail(400, "the request body is not XML") from None
    prop = root.find(q(DAV, "prop"))
    if prop is None:
        return None
    return list(dict.fromkeys(child.tag for child in prop))


# --- the requests ---------------------------------------------------------------

COLLECTION_PATH = f"{PREFIX}{LIST}/"
CALENDAR_PATH = f"{PREFIX}{CALENDAR}/"
READ_ONLY = "the calendar is read only: change the date on the task"


def parse_path(path):
    """('home', None), ('collection', None), ('task', name), ('calendar', None) or ('event', name)."""
    rest = path[len(PREFIX):].strip("/")
    if not rest or rest == "principal":
        return "home", None
    parts = rest.split("/")
    if parts[0] not in (LIST, CALENDAR) or len(parts) > 2:
        raise Fail(404, f"no {path}")
    if len(parts) == 1:
        return ("collection" if parts[0] == LIST else "calendar"), None
    return ("task" if parts[0] == LIST else "event"), unquote(parts[1])


def task_path(task):
    return COLLECTION_PATH + quote(name_of(task), safe="")


def event_path(task, which):
    return f"{CALENDAR_PATH}{brain_ical.event_uid(task, which)}.ics"


def event_in(cur, name):
    """The (task, which of its dates) an event's resource name stands for."""
    match = EVENT_NAME.match(name)
    task = match and task_with_href(cur, match.group(1))
    if not task or task["kind"] != "task" or task["deleted_at"] or \
            match.group(2) not in brain_ical.event_dates(task["props"]):
        raise Fail(404, f"no event {name}")
    return task, match.group(2)


def resource(cur, kind, name):
    """The path and properties of the task or event NAME names."""
    if kind == "event":
        task, which = event_in(cur, name)
        return event_path(task, which), task_props(task, which)
    task = task_in(cur, name)
    return task_path(task), task_props(task)


def propfind(cur, caller, path, depth, body):
    wanted = wanted_props(body)
    kind, name = parse_path(path)
    if kind == "home":
        out = [answer(PREFIX, home_props(caller), wanted)]
        if depth != "0":
            out.append(answer(COLLECTION_PATH, collection_props(cur), wanted))
            out.append(answer(CALENDAR_PATH, calendar_props(cur), wanted))
        return 207, multistatus(out)
    if kind == "collection":
        out = [answer(COLLECTION_PATH, collection_props(cur), wanted)]
        if depth != "0":
            out += [answer(task_path(t), task_props(t), wanted) for t in collection_tasks(cur)]
        return 207, multistatus(out)
    if kind == "calendar":
        out = [answer(CALENDAR_PATH, calendar_props(cur), wanted)]
        if depth != "0":
            out += [answer(event_path(t, which), task_props(t, which), wanted) for t, which in calendar_events(cur)]
        return 207, multistatus(out)
    return 207, multistatus([answer(*resource(cur, kind, name), wanted)])


def report(cur, caller, path, body):
    kind, _ = parse_path(path)
    events = kind in ("calendar", "event")
    if kind == "home":
        raise Fail(403, "REPORT a calendar collection")
    try:
        request = ET.fromstring(body)
    except ET.ParseError:
        raise Fail(400, "the request body is not XML") from None
    wanted = wanted_props(body) or [q(DAV, "getetag"), q(CAL, "calendar-data")]
    if request.tag == q(CAL, "calendar-multiget"):
        out, asked, named = [], set(), set()
        for ref in request.iter(q(DAV, "href")):
            target = urlsplit(ref.text or "").path
            if target in asked:
                continue
            asked.add(target)
            try:
                # A collection answers for its own members only.
                member, name = parse_path(target)
                found = resource(cur, member, name) if member == ("event" if events else "task") else None
            except Fail:
                found = None
            if found is None:
                node = element(q(DAV, "response"), href(target),
                               element(q(DAV, "status"), text="HTTP/1.1 404 Not Found"))
                out.append(node)
            elif found[0] not in named:  # two names of one task
                named.add(found[0])
                out.append(answer(*found, wanted))
        return 207, multistatus(out)
    if request.tag == q(CAL, "calendar-query"):
        # Every member of the kind the collection holds: a time range is not
        # applied, and a client drops what falls outside the one it asked for.
        comps = [c.get("name") for c in request.iter(q(CAL, "comp-filter"))]
        if any(c not in ("VCALENDAR", "VEVENT" if events else "VTODO") for c in comps):
            return 207, multistatus([])
        if events:
            return 207, multistatus([answer(event_path(t, which), task_props(t, which), wanted)
                                     for t, which in calendar_events(cur)])
        return 207, multistatus([answer(task_path(t), task_props(t), wanted) for t in collection_tasks(cur)])
    raise Fail(403, f"unsupported report {request.tag}")


def task_in(cur, name):
    nid = find_by_name(cur, name)
    task = nid and task_with_href(cur, nid)
    if not task or task["kind"] != "task" or task["deleted_at"]:
        raise Fail(404, f"no task {name}")
    return task


def get(cur, caller, path):
    kind, name = parse_path(path)
    if kind == "event":
        task, which = event_in(cur, name)
        return 200, brain_ical.event(task, which).encode(), {"ETag": etag_of(task),
                                                             "Content-Type": EVENT_CONTENT_TYPE}
    if kind != "task":
        raise Fail(405, "GET a task or an event; PROPFIND lists collections")
    task = task_in(cur, name)
    return 200, brain_ical.calendar(task, uid_of(task)).encode(), {"ETag": etag_of(task),
                                                                   "Content-Type": CONTENT_TYPE}


def check_occurrence(cur, existing, todo, if_match, revision):
    """Under the row lock, bind an actual close to the current list occurrence."""
    current = existing["props"]
    if (todo.state not in brain_tasks.CLOSED or current.get("state") in brain_tasks.CLOSED
            or if_match == etag_of(existing)):
        return
    try:
        start = todo.when_of("DTSTART")
    except brain_ical.Invalid:
        start = None
    # A UTC instant can cross midnight relative to the all-day occurrence.
    # Only a written local date can substitute for the current revision.
    if start and not start.endswith("Z") and start[:10] == current["scheduled"]:
        return
    if revision is not None and revision != existing["revision"]:
        # In a stale save an unchanged state is not written (three-way
        # merge). Editing a formerly closed copy must not require a day.
        cur.execute("SELECT 1 FROM revision WHERE node_id = %s AND revision = %s AND props->>'state' = %s",
                    (existing["id"], revision, todo.state))
        if cur.fetchone():
            return
    raise Fail(412 if if_match is not None else 409,
               "no match for the current occurrence; fetch the task again before completing it")


def base_of(cur, existing, revision):
    """The task as the client last fetched it."""
    if revision is None or revision == existing["revision"]:
        return existing
    cur.execute("SELECT title, body, tags, props FROM revision WHERE node_id = %s AND revision = %s",
                (existing["id"], revision))
    row = cur.fetchone()
    return row and {**existing, **row}


def fields_served(base, todo, stored_list):
    """BASE as it reads after the way to the client and back, without brain's lines that the client dropped."""
    try:
        lines = [line for line in brain_ical.unfold(brain_ical.calendar(base, uid_of(base)))
                 if not line.startswith("X-BRAIN-") or line.split(":", 1)[0] in todo.first]
        return brain_ical.VTodo("\n".join(lines)).fields(stored_list=stored_list, had=base["props"])
    except ValueError:
        return {}  # an old version that brain can no longer serve: compare with what is stored


def put(cur, caller, path, body, headers):
    kind, name = parse_path(path)
    if kind in ("calendar", "event"):
        raise Fail(403, READ_ONLY)
    if kind != "task":
        raise Fail(405, "PUT a task into a collection")
    if_match = headers.get("If-Match")
    match = re.fullmatch(r'(?:W/)?"(\d+)"', if_match or "")
    revision = int(match.group(1)) if match else None
    try:
        text = body.decode("utf-8")
        todo = brain_ical.VTodo(text)
        nid = find_by_name(cur, name) or find_by_uid(cur, todo.uid)
        existing = nid and task_with_href(cur, nid, lock=True)
        stored_list = None
        if existing:
            if existing["kind"] != "task":
                raise Fail(409, f"{name} names a {existing['kind']}, not a task")
            if headers.get("If-None-Match") == "*" and not existing["deleted_at"]:
                raise Fail(412, f"{name} exists")
            if existing["deleted_at"] and if_match is not None:
                raise Fail(412, f"{name} was deleted")
            if not existing["deleted_at"] and find_by_name(cur, name) != existing["id"]:
                raise Fail(403, f"the UID is in use by {task_path(existing)}")
            recur = existing["props"].get("recur")
            if recur and not brain_tasks.RECUR.fullmatch(recur):
                stored_list = existing["props"]
        base = existing and base_of(cur, existing, revision)
        fields = todo.fields(stored_list=stored_list, had=base and base["props"])
        if existing and todo.detached and (existing["props"].get("recur") or fields.get("recur")):
            raise Fail(403, "brain keeps no exception of one occurrence (RECURRENCE-ID)")
        if stored_list is not None:
            check_occurrence(cur, existing, todo, if_match, revision)
    except (brain_ical.Invalid, UnicodeDecodeError) as error:
        raise Fail(400, f"not a VTODO brain can read: {error}") from None

    write = {key: fields[key] for key in ("title", "body", "tags", *brain_tasks.FIELDS) if key in fields}
    extra = {"ical_extra": fields["extra"]}
    if not existing:
        identifiers = [{"scheme": "ical-uid", "value": fields["uid"]}]
        if name != f"{fields['uid']}.ics":
            identifiers.append({"scheme": "ical-href", "value": name})
        if write["state"] in brain_tasks.CLOSED and fields.get("completed"):
            extra["closed"] = fields["completed"]
        core.create_task(cur, caller, {}, {**{k: v for k, v in write.items() if v is not None},
                                           "props": {k: v for k, v in extra.items() if v},
                                           "identifiers": identifiers})
        return 201, b"", {}

    current = existing["props"]
    served = fields_served(base, todo, stored_list) if base else {}
    write = {k: v for k, v in write.items() if k not in served or v != served[k]}
    for key, line in (("scheduled", "DTSTART"), ("due", "DUE")):
        # The same moment, written in the app's own zone, is no change.
        if key in write and (served.get(key) or "").endswith("Z") and \
                todo.moment_of(line) == brain_tasks.parse_when(served[key]):
            del write[key]
    if write.get("state") == "todo" and current.get("state", "todo") in brain_tasks.OPEN and \
            todo.text_of("X-BRAIN-STATE") is None:
        # NEEDS-ACTION says open, not which open state: keep waiting, hold, ...
        del write["state"]
    # A list task's stored extras may hold recurrence lines from before it had its list: tidied with another change.
    tidy = write and base is existing and stored_list is not None and brain_ical.list_fragment(current.get("ical_extra"))
    request = write if served and served["extra"] == fields["extra"] and not tidy else {**write, "set_props": extra}
    if existing["deleted_at"]:
        request["deleted"] = False
    if revision is not None:
        request["base_revision"] = revision
    task = core.update_task(cur, caller, {}, request, existing["id"], occurrence_checked=stored_list is not None)
    if name != name_of(existing) and existing.get("href_name") is None and name != f"{fields['uid']}.ics":
        core.add_identifiers(cur, existing["id"], [{"scheme": "ical-href", "value": name}])
    return 204, b"", {"X-Brain-Warning": task["warning"]} if task.get("warning") else {}


def delete(cur, caller, path, headers):
    kind, name = parse_path(path)
    if kind in ("calendar", "event"):
        raise Fail(403, READ_ONLY)
    if kind != "task":
        raise Fail(405, "DELETE a task")
    task = task_in(cur, name)
    expect = headers.get("If-Match")
    if expect and expect not in ("*", etag_of(task)):
        raise Fail(412, f"{name} changed since {expect}; fetch it again")
    core.update_node(cur, caller, {}, {"deleted": True}, task["id"])
    return 204, b"", {}


# --- the HTTP side -------------------------------------------------------------

def serve(handler, method):
    """Answer one request under /dav/ or /.well-known/caldav."""
    url = urlsplit(handler.path)
    status, label, route = 500, "-", "/dav/"
    try:
        body = handler.raw_body()
        if url.path.rstrip("/") == "/.well-known/caldav":
            status, route = 301, "/.well-known/caldav"
            return send(handler, 301, b"", {"Location": PREFIX})
        if method == "OPTIONS":
            status = 200
            return send(handler, 200, b"", {
                "Allow": "OPTIONS, GET, HEAD, PUT, DELETE, PROPFIND, REPORT",
                "DAV": "1, 3, calendar-access"})
        if not (url.path + "/").startswith(PREFIX):
            raise Fail(404, f"no {url.path}")
        caller = handler.caller()
        label = caller.label
        path = url.path if url.path.startswith(PREFIX) else PREFIX
        kind, _ = parse_path(path)
        route = {"task": COLLECTION_PATH + "{ref}", "event": CALENDAR_PATH + "{ref}",
                 "collection": COLLECTION_PATH, "calendar": CALENDAR_PATH, "home": PREFIX}[kind]
        with core.connect(handler.server.config) as conn, conn.transaction(), conn.cursor() as cur:
            core.set_context(cur, handler.server.config, caller.actor, caller.clearance, caller.trust,
                             f"caldav:{caller.label}")
            if method in ("PUT", "DELETE"):
                core.lock_changes(cur)
            try:
                if method == "PROPFIND":
                    status, data, headers = *propfind(cur, caller, path, handler.headers.get("Depth", "1"),
                                                      body), {}
                elif method == "REPORT":
                    status, data, headers = *report(cur, caller, path, body), {}
                elif method in ("GET", "HEAD"):
                    status, data, headers = get(cur, caller, path)
                elif method == "PUT":
                    status, data, headers = put(cur, caller, path, body, handler.headers)
                elif method == "DELETE":
                    status, data, headers = delete(cur, caller, path, handler.headers)
                else:
                    raise Fail(405, f"{method} is not supported")
            except core.psycopg.Error as error:
                failure = core.database_error(error)
                if failure is None:
                    raise
                raise failure from error
        if status == 207:
            headers = {"Content-Type": 'application/xml; charset="utf-8"'}
        send(handler, status, data, headers)
    except core.Fail as failure:
        status = failure.status
        headers = {"WWW-Authenticate": 'Basic realm="brain"'} if status == 401 else {}
        send(handler, status, failure.message.encode(), {"Content-Type": "text/plain; charset=utf-8", **headers})
    except Exception as error:  # exception messages may contain request data
        print(f"error {method} {route}: {type(error).__name__}", file=core.sys.stderr, flush=True)
        send(handler, 500, b"internal error; see the brain service log", {})
    finally:
        print(f"{method} {route} {status} {label}", flush=True)


def send(handler, status, data, headers):
    handler.send_response(status)
    for key, value in headers.items():
        handler.send_header(key, value)
    handler.send_header("Content-Length", str(len(data)))
    if handler.close_connection:
        handler.send_header("Connection", "close")
    handler.end_headers()
    if data and handler.command != "HEAD":
        handler.wfile.write(data)
