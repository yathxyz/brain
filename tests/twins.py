"""Two brains that differ only in what is hidden, for test_twins.py.

A case is a list of steps, each one literal HTTP request. Twin A plays them
all, twin B all but the hidden ones (side "a"). Whatever a client that is not
cleared for the hidden records asks, both must answer alike, byte for byte.

Two databases differ in things that say nothing: ids, times, cursors. They are
not replaced in the answers, where a rule too wide would hide a fault; each
step makes them the same on both twins before it runs:

- The clock. now() is shadowed in the twins' databases, and
  brain_tasks.utcnow in the service: both give the step's own time.
- Record and edge ids. uuidv7() is shadowed: the id follows from the step's
  time and from how many ids the step has made so far.
- The change feed's and the reviews' cursors. Before each step both sequences
  are set to the step's number times 1000, so that the numbers a hidden write
  uses up shift no later one.
- brain_server.PAGE_KEY, which signs page tokens: one fixed key.

So a hidden record's id, time or cursor is one that B never gives out, and it
shows as a difference wherever it leaks. What this cannot show is what follows
from the real clock and the bare sequences, all known (docs/API.md): gaps in
the cursors, and a task number moved on by a hidden task of the same second.

One thing is left out of the comparison: the Date header of HTTP, which the
standard library takes from the real clock.

Requests that are not made, and why:
- A write that claims an identifier, client_id or import key which a hidden
  record holds: "already exists" is known and the owner's to decide. After it
  the twins would differ in what is visible, too. test_twins.py has it as
  a case of its own.
- A retag of all a search finds, by a client that sees hidden records: it
  gives the visible ones other cursors, by the known gaps.
- What answers 500 or worse because of faults already reported in the same
  hunt: wrong types in MCP arguments, half surrogates, control characters in
  tasks, a `closed` that is no time, two ical-uid on one task, very deep JSON,
  very long texts of `-eyJ` or `- - -`. (The databases run in UTC, so that
  CalDAV's getlastmodified answers.)
"""

import base64
import http.client
import json
import random
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode, urlsplit

import psycopg
from psycopg.rows import dict_row

import brain_server
from conftest import TOKENS, secret

START = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
CURSORS = 1_000_000  # Cursors of seven digits throughout, so that no answer changes length.
SETTINGS = "-c search_path=public,pg_catalog -c timezone=UTC -c twins.now={}"
SHADOWS = """
CREATE FUNCTION public.now() RETURNS timestamptz LANGUAGE sql STABLE
    AS $$ SELECT current_setting('twins.now')::timestamptz $$;
CREATE FUNCTION public.uuidv7() RETURNS uuid LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    n int := coalesce(nullif(current_setting('twins.ids', true), ''), '0')::int + 1;
    ms bigint := floor(extract(epoch FROM public.now()) * 1000);
BEGIN
    PERFORM set_config('twins.ids', n::text, false);
    RETURN (lpad(to_hex(ms), 12, '0') || '7' || lpad(to_hex(n), 3, '0') || '8'
            || substr(md5(ms || ':' || n), 1, 15))::uuid;
END $$;
"""

# What a client that is not cleared for %(veil)s can see, table by table.
SEEN = "(SELECT * FROM node WHERE NOT tags && %(veil)s::text[])"
VISIBLE = {
    "nodes": f"SELECT n::text AS x FROM {SEEN} n",
    "identifiers": f"SELECT i::text AS x FROM identifier i JOIN {SEEN} n ON n.id = i.node_id",
    "revisions": f"SELECT r::text AS x FROM revision r JOIN {SEEN} n ON n.id = r.node_id"
                 " WHERE NOT r.tags && %(veil)s::text[]",
    "edges": f"SELECT e::text AS x FROM edge e JOIN {SEEN} s ON s.id = e.src JOIN {SEEN} d ON d.id = e.dst",
    "changes": f"SELECT c::text AS x FROM change c JOIN {SEEN} n ON n.id = c.node_id"
               " LEFT JOIN revision r ON r.node_id = c.node_id AND r.revision = c.revision"
               " WHERE r.node_id IS NULL OR NOT r.tags && %(veil)s::text[]",
    "links in the feed": "SELECT c::text AS x FROM change c JOIN edge e ON e.id = c.edge_id"
                         f" JOIN {SEEN} s ON s.id = e.src JOIN {SEEN} d ON d.id = e.dst"
                         " WHERE NOT c.endpoint_tags && %(veil)s::text[]",
    "reviews": f"SELECT r::text AS x FROM review r JOIN {SEEN} n ON n.id = r.card_id",
    # An artifact is seen up to a change, which in A may be a hidden one. No answer gives it.
    "acknowledged": "SELECT (to_jsonb(a) - CASE WHEN n.kind = 'artifact' THEN 'digest' ELSE '' END)::text AS x"
                    f" FROM acknowledged a JOIN {SEEN} n ON n.id = a.node_id",
}


class Unfair(Exception):
    """The steps made the twins differ in more than hidden records: no case."""


class Parted(Exception):
    """The twins may differ in what is visible from here on."""


@dataclass
class Step:
    n: int                      # Gives the step's cursors.
    at: str                     # Gives the step's time and ids.
    side: str = "both"          # "a": a hidden write.
    token: str = "owner"
    method: str = "GET"
    path: str = "/"
    body: object = None         # JSON, or text as it is.
    headers: dict = field(default_factory=dict)
    other: object = None        # B's body, where hidden texts or cursors differ.

    def reads(self):
        return self.method in ("GET", "HEAD", "PROPFIND", "REPORT", "OPTIONS")

    def label(self):
        """The route or the tool, without the record it names."""
        if self.path == "/mcp" and isinstance(self.body, dict):
            params = self.body.get("params") or {}
            return f"mcp {params.get('name') or self.body.get('method')}"
        path = re.sub(r"^(/v1/(?:nodes|items|edges|decks|tasks)/)(?!batch|waits)[^/]+", r"\1{ref}",
                      urlsplit(self.path).path)
        return f"{self.method} " + re.sub(r"^(/dav/\w+/)[^/]+$", r"\1{ref}", path)

    def script(self):
        text = f"{'A only' if self.side == 'a' else 'both  '} {self.at} {self.token}: {self.method} {self.path}"
        if self.headers:
            text += f"\n    headers {json.dumps(self.headers)}"
        if self.body is not None:
            text += "\n    " + (self.body if isinstance(self.body, str) else json.dumps(self.body, ensure_ascii=False))
        if self.other is not None:
            text += "\n    B sends " + json.dumps(self.other, ensure_ascii=False)
        return text


@dataclass
class Difference:
    steps: list                 # The last one is the one answered differently.
    what: str                   # Of what sort, for telling two differences apart.
    detail: str

    def script(self):
        return "\n".join([f"{self.what}: {self.detail}", *(step.script() for step in self.steps)])


def eligible(veil):
    """The tokens that are cleared for none of the tags in VEIL."""
    return [label for label, token in TOKENS.items() if not {*token["clearance"]} & {*veil}]


class Twins:
    """The two databases, their services, and playing steps on them."""

    def __init__(self, cluster, service_config, model=None):
        self.cluster, self.clock = cluster, START
        self.served, self.admins, self.played = {}, {}, 0
        base = f"host={cluster['sockets']} dbname={{}} user=brain options='" + SETTINGS + "'"
        self.configs = {twin: {**service_config, "database": base.format(f"twin_{twin}", START.isoformat())}
                        for twin in "ab"}
        self.base, self.model = base, model
        if model:
            for config in self.configs.values():
                config["meaning"] = {"socket": model}
        psql = cluster["psql"]
        psql("CREATE DATABASE twins OWNER brain")
        psql("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm;" + SHADOWS, db="twins")
        template = {**service_config, "database": base.format("twins", (START - timedelta(days=1)).isoformat())}
        brain_server.migrate(template)
        with brain_server.make_server(template):  # Gives the tokens their actors, the same on both twins.
            pass
        self.fresh()

    def fresh(self):
        """Both twins as they were before the first step."""
        for twin in "ab":
            if twin in self.admins:
                self.admins.pop(twin).close()
            self.cluster["psql"](f"DROP DATABASE IF EXISTS twin_{twin} WITH (FORCE)")
            self.cluster["psql"](f"CREATE DATABASE twin_{twin} TEMPLATE twins OWNER brain")
            self.admins[twin] = psycopg.connect(
                f"host={self.cluster['sockets']} dbname=twin_{twin} user=postgres", autocommit=True, row_factory=dict_row)

    def set_time(self, step):
        self.clock = datetime.fromisoformat(step.at)
        for twin in "ab":
            self.configs[twin]["database"] = self.base.format(f"twin_{twin}", step.at)

    def sql(self, twin, query, params=None):
        return self.admins[twin].execute(query, params).fetchall()

    def visible(self, twin, veil):
        """A digest of each table of what is visible without VEIL."""
        query = " UNION ALL ".join(
            f"SELECT '{name}' AS name, md5(coalesce(string_agg(x, E'\\n' ORDER BY x), '')) AS digest FROM ({rows}) t"
            for name, rows in VISIBLE.items())
        return {row["name"]: row["digest"] for row in self.sql(twin, query, {"veil": list(veil)})}

    def ask(self, twin, step):
        """The answer as (status, headers, body), without the Date header."""
        body = step.other if twin == "b" and step.other is not None else step.body
        data = body.encode() if isinstance(body, str) else None if body is None else json.dumps(body).encode()
        headers = dict(step.headers)
        if step.path.startswith(("/dav", "/.well-known")):
            headers["Authorization"] = "Basic " + base64.b64encode(f"x:{secret(step.token)}".encode()).decode()
        else:
            headers["Authorization"] = "Bearer " + secret(step.token)
            if data is not None:
                headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.served[twin], timeout=60)
        try:
            connection.request(step.method, step.path, body=data, headers=headers)
            response = connection.getresponse()
            return (response.status, [(k, v) for k, v in response.getheaders() if k != "Date"], response.read())
        finally:
            connection.close()

    def play(self, step, veil):
        """Run a step on both twins. Returns A's answer and what differs, None
        where nothing does."""
        self.set_time(step)
        if step.method == "INDEX":  # Read all new records for their meaning.
            for config in self.configs.values():
                worker = brain_server.meaning_worker(config)
                while worker.step():
                    pass
            return None, None
        twins = "a" if step.side == "a" else "ab"
        writes = not step.reads()
        before = self.visible("a", veil) if step.side == "a" else None
        for twin in twins if writes else ():
            self.sql(twin, "SELECT setval('change_seq_seq', %(n)s), setval('review_seq_seq', %(n)s)",
                     {"n": CURSORS + step.n * 1000})
        answers = {twin: self.ask(twin, step) for twin in twins}
        if step.side == "a":
            if self.visible("a", veil) != before:
                raise Unfair("a hidden step changed something visible: " + step.script())
            return answers["a"], None
        seen = answers["a"] != answers["b"]
        if step.token in eligible(veil) and seen:
            return answers["a"], first_difference(step, *answers.values())
        if answers["a"][0] != answers["b"][0]:
            raise Unfair(f"a visible step was answered {answers['a'][0]} and {answers['b'][0]}: "
                         f"{step.script()}\n{answers['a'][2][:300]}\n{answers['b'][2][:300]}")
        if writes:
            here, there = self.visible("a", veil), self.visible("b", veil)
            if here != there:
                tables = ", ".join(name for name in here if here[name] != there[name])
                return answers["a"], (f"what is stored after {step.label()}", tables)
        return answers["a"], None

    def differs(self, steps, veil, what):
        """Play STEPS from the start: does the last one still show WHAT?"""
        self.fresh()
        self.played += 1
        try:
            for step in steps[:-1]:
                _, found = self.play(step, veil)
                if found and found[0].startswith("what is stored"):
                    return None  # They differ already before the last step.
            _, found = self.play(steps[-1], veil)
        except (Unfair, OSError, http.client.HTTPException):
            return None
        return found if found and found[0] == what else None

    def shrink(self, difference, veil, tries=400):
        """The fewest steps, and the least in them, that show DIFFERENCE, as
        far as TRIES go."""
        steps, what, first = list(difference.steps), difference.what, self.played
        writes = [step for step in steps[:-1] if step.side == "a" or not step.reads()] + steps[-1:]
        if self.differs(writes, veil, what):
            steps = writes
        size = max(1, len(steps) // 2)
        while True:
            smaller, i = False, 0
            while i < len(steps) - 1 and self.played < first + tries:
                shorter = steps[:i] + steps[min(i + size, len(steps) - 1):]
                if self.differs(shorter, veil, what):
                    steps, smaller = shorter, True
                else:
                    i += size
            if size == 1 and not smaller:
                break
            size = max(1, size // 2)
        for i in range(len(steps)):
            changed = True
            while changed:
                changed = False
                # What makes B's record A's again as it is shown stays whole.
                whole = steps[i].other is not None or "remove_tags" in str(steps[i].body) and steps[i].token == "owner"
                for body in () if whole or self.played >= first + tries else less(steps[i].body):
                    shorter = [*steps[:i], Step(**{**asdict(steps[i]), "body": body}), *steps[i + 1:]]
                    if self.differs(shorter, veil, what):
                        steps, changed = shorter, True
                        break
        found = self.differs(steps, veil, what)
        return Difference(steps, what, found[1]) if found else difference


def less(value):
    """VALUE with one thing left out, at any depth."""
    if isinstance(value, dict):
        for key in value:
            yield {k: v for k, v in value.items() if k != key}
            yield from ({**value, key: smaller} for smaller in less(value[key]))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield value[:i] + value[i + 1:]
            yield from ([*value[:i], smaller, *value[i + 1:]] for smaller in less(item))


def first_difference(step, here, there):
    """(what, detail) of two answers that are not the same."""
    label = step.label()
    if here[0] != there[0]:
        return f"status of {label}", f"A {here[0]} {here[2][:300]!r}, B {there[0]} {there[2][:300]!r}"
    if here[2] != there[2]:
        try:
            place, one, two = json_difference(json.loads(here[2]), json.loads(there[2]))
        except (ValueError, TypeError):
            place, one, two = "", here[2].decode(errors="replace"), there[2].decode(errors="replace")
        if isinstance(one, str) and isinstance(two, str):
            at = next((i for i, (x, y) in enumerate(zip(one, two)) if x != y), min(len(one), len(two)))
            one, two = one[max(0, at - 60):at + 160], two[max(0, at - 60):at + 160]
        return f"body of {label} at {re.sub(r'[0-9]+', '#', place)}", f"{place}: A {one!r:.400}, B {two!r:.400}"
    return f"headers of {label}", f"A {here[1]}, B {there[1]}"


def json_difference(here, there, place=""):
    if type(here) is type(there) and isinstance(here, dict):
        if [*here] != [*there]:
            return place + " keys", [*here], [*there]
        for key in here:
            if here[key] != there[key]:
                return json_difference(here[key], there[key], f"{place}.{key}")
    if type(here) is type(there) and isinstance(here, list):
        for i, (one, two) in enumerate(zip(here, there)):
            if one != two:
                return json_difference(one, two, f"{place}[{i}]")
        return place + " length", len(here), len(there)
    return place, here, there


# --- what is asked ----------------------------------------------------------

WORDS = ("axon growth cone outage blackout diesel generator bread loaf bicycle bike invoice garden tunnel "
         "harbour lantern doctor physician").split()
SECRET = "zebra quokka narwhal".split()  # In hidden records only.
TAGS = "home week49 bio deck project closing-record Straße".split()
ODD = ("", "0", "-1", "99999999999999999999", "x", "%", "null", "a b", "ü", "2026-13-45", "*", "now", "true", "1e3")
ZONES = ("UTC", "Europe/Dublin", "Asia/Tokyo", "Nowhere/None")
KINDS = "artifact note task memory reference file flashcard session message line person agent process".split()
STATES = "todo next waiting hold someday done cancelled".split()
RECUR = ("+1w", "++1d", ".+2d", "+3h", "tue,thu", "dates:2026-12-01,2026-12-03,2026-12-08")
DAV = ('<d:{0} xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:cs="http://calendarserver.org/ns/">'
       "<d:prop>{1}</d:prop>{2}</d:{0}>")
DAV_PROPS = ("<d:getetag/>", "<c:calendar-data/>", "<cs:getctag/>", "<d:sync-token/>", "<d:getlastmodified/>",
             "<d:displayname/>", "<d:resourcetype/>", "<d:current-user-principal/>", "<d:nothing/>")
WORLD = """
SELECT n.id::text, n.kind, n.title, n.tags, n.revision, n.deleted_at IS NOT NULL AS deleted, n.tags && %(veil)s::text[]
       AS hidden, task_id(n.id) AS number, n.props ? 'sources' AS filed, n.props ? 'page' AS page,
       n.props->>'scheduled' AS scheduled,
       ARRAY(SELECT scheme || ':' || value FROM identifier WHERE node_id = n.id) AS names
FROM node n WHERE n.kind NOT IN ('person', 'agent', 'process') ORDER BY n.id
"""
EDGES = """
SELECT e.id::text, e.src::text, e.dst::text, e.type, e.retracted_at IS NOT NULL AS retracted,
       (s.tags || d.tags) && %(veil)s::text[] AS hidden
FROM edge e JOIN node s ON s.id = e.src JOIN node d ON d.id = e.dst ORDER BY e.id
"""
CHANGES = """
SELECT c.seq, coalesce(n.tags, s.tags || d.tags) && %(veil)s::text[] AS hidden FROM change c
LEFT JOIN node n ON n.id = c.node_id LEFT JOIN edge e ON e.id = c.edge_id
LEFT JOIN node s ON s.id = e.src LEFT JOIN node d ON d.id = e.dst ORDER BY c.seq
"""


class Run:
    """One seed: makes steps, plays them, and keeps what differed."""

    def __init__(self, twins, seed):
        self.twins, self.rng = twins, random.Random(seed)
        rng = self.rng
        self.veil = rng.choice((["own"], ["own"], ["prv"], ["own", "prv"], ["log"], ["log", "own"], ["roam"],
                                ["roam", "own"]))
        self.clients = eligible(self.veil)
        # Who sees hidden records and writes them.
        self.keepers = ["owner"] + ["agents"] * ({*self.veil} <= {"prv", "log"})
        self.steps, self.found, self.asked, self.statuses = [], [], {}, {}
        self.sealed, self.differing, self.pending = set(), {}, []
        self.n, self.at, self.names = 0, START, 0
        self.world, self.stale, self.alone = [], True, False
        twins.fresh()

    # Playing

    def do(self, method, path, body=None, *, token="owner", side="both", headers=None, other=None):
        self.n += 1
        self.at += timedelta(seconds=self.rng.choice((31, 400, 1207, 1207, 5000)), microseconds=self.rng.randrange(1, 999))
        step = Step(self.n, self.at.isoformat(), side, token, method, path, body, headers or {}, other)
        self.steps.append(step)
        answer, found = self.twins.play(step, self.veil)
        if step.side == "both" and token in self.clients and method != "INDEX":
            self.asked[step.label()] = self.asked.get(step.label(), 0) + 1
            refused = answer[0] >= 400 or b'"isError": true' in answer[2]
            why = re.sub(r"[0-9a-f-]{8,}|[0-9]+", "#", answer[2].decode())[:150] if refused else ""
            key = (step.label(), token, answer[0], why)
            self.statuses[key] = self.statuses.get(key, 0) + 1
        if found:
            self.found.append(Difference(list(self.steps), *found))
            if found[0].startswith(("what is stored", "status")):
                raise Parted
        self.stale = self.stale or method not in ("GET", "PROPFIND", "REPORT")
        return answer

    def look(self):
        """What A holds now, and which of it B does not."""
        if self.stale:
            veil = {"veil": self.veil}
            self.world, self.edges = (self.twins.sql("a", q, veil) for q in (WORLD, EDGES))
            self.cursors = self.twins.sql("a", CHANGES, veil)
            common = {row["id"] for row in self.twins.sql("b", "SELECT id::text FROM node")}
            for row in self.world:
                row["extra"] = row["id"] not in common
            self.stale = False
        return self.world

    def pick(self, *kinds, hidden=None, extra=None, deleted=False, but=()):
        rows = [r for r in self.look() if (not kinds or r["kind"] in kinds) and (hidden is None or r["hidden"] == hidden)
                and (extra is None or r["extra"] == extra) and (deleted is None or r["deleted"] == deleted)
                and r["id"] not in but]
        return self.rng.choice(rows) if rows else None

    # Values

    def words(self, hidden=False, most=3):
        pool = WORDS + SECRET * 2 if hidden else WORDS
        return " ".join(self.rng.choices(pool, k=self.rng.randint(1, most)))

    def title(self, hidden=False):
        row = self.rng.random() < .3 and self.pick(deleted=None)
        # A visible record never takes a hidden title: that is for the hidden one to copy.
        if row and row["title"] and (hidden or not (row["hidden"] or row["extra"])):
            return row["title"]
        return self.words(hidden).capitalize()

    def link_name(self, hidden):
        """The same for the text of a record. A hidden one that both twins get
        links to no record that B has not: once shown, it would differ."""
        if hidden and not self.alone and (row := self.pick(extra=False, deleted=None)):
            return "brain:" + row["id"]
        return self.name(hidden=None if hidden and self.alone else False)

    def text(self, hidden=False):
        rng, parts = self.rng, []
        for _ in range(rng.randint(1, 3)):
            parts.append(self.words(hidden, 12))
            if rng.random() < .3:
                parts.append(f"see [{rng.choice(WORDS)}]({self.link_name(hidden)})")
            if rng.random() < .2:
                parts.append(f"- [{rng.choice(' x')}] {self.words(hidden)}")
        if rng.random() < .03:
            parts.append(self.words(hidden, 12) * rng.choice((200, 900)))
        return "\n\n".join(parts)

    def tags(self, hidden=False):
        """Tags, with a hiding one of the veil when HIDDEN."""
        tags = self.rng.sample(TAGS, self.rng.choice((0, 0, 1, 1, 2)))
        return tags + [self.rng.choice(self.veil_tags())] if hidden else tags

    def veil_tags(self):
        return [tag for tag in self.veil if tag != "log"] or ["own"]

    def day(self):
        return (self.at + timedelta(days=self.rng.randint(-3, 9))).date().isoformat()

    def when(self):
        return self.day() + self.rng.choice(("", "", "T10:00", "T18:30:00Z", "T09:00+02:00"))

    def name(self, hidden=None):
        """How a link in a text names a record."""
        row = self.pick(hidden=hidden, deleted=None)
        if not row:
            return "brain:" + self.uuid()
        names = ["brain:" + row["id"], *row["names"]]
        return self.rng.choice(names)

    def uuid(self):
        return "%08x-%04x-7%03x-8%03x-%012x" % tuple(self.rng.getrandbits(b) for b in (32, 16, 12, 12, 48))

    def ref(self, *kinds, hidden=None):
        """A record as a client names it, or something that is none. Hidden
        ones too, but where HIDDEN says otherwise."""
        rng = self.rng
        roll = rng.random()
        if hidden is None and roll < .04:
            return rng.choice(("x", "deadbeef", "task:20260101-000000", "doi:10.1/none", "0", self.uuid(), "a/b"))
        if hidden is None:
            hidden = rng.random() < .3
        row = self.pick(*(kinds if roll < .9 else ()), hidden=hidden, deleted=None if roll < .3 else False) \
            or self.pick(deleted=None)
        if not row:
            return self.uuid()
        forms = [row["id"]] * 4 + [row["id"][-8:]] + row["names"]
        return rng.choice(forms)

    def whole(self, cards):
        """A deck or, without CARDS, an item with parts, seen or hidden, or a
        record that is none."""
        kinds = {row["id"]: row["kind"] for row in self.look()}
        found = [e["src"] for e in self.edges if e["type"] == "contains" and not e["retracted"]
                 and (kinds.get(e["dst"]) == "flashcard") == cards]
        return self.rng.choice(found) if found and self.rng.random() < .85 else self.ref("note", "reference")

    def page(self):
        """A note that is an HTML page, seen or hidden, or a record that is none."""
        pages = [row["id"] for row in self.look() if row["page"]]
        return self.rng.choice(pages) if pages and self.rng.random() < .85 else self.ref("note")

    def cursor(self):
        """A place in the feed. Those of hidden writes only where the known
        gaps cannot tell: as a bound, never as what the answer counts from."""
        self.look()
        return str(self.rng.choice([0, *(c["seq"] for c in self.cursors)]))

    def limit(self):
        return self.rng.choice((1, 2, 3, 5, 20, 100, 200))

    def fresh_name(self, scheme=None, hidden=False):
        self.names += 1
        scheme, side = scheme or self.rng.choice(("doi", "project", "client", "note", "url")), "hid" if hidden else "vis"
        return {"scheme": scheme, "value": f"https://{side}.example.org/{self.names}" if scheme == "url" else f"{side}-{self.names}"}

    # Writes that make a record

    def make(self, token, side="both", hidden=False, other=False):
        """A new record of any kind. OTHER: B gets one with another text."""
        rng, tags = self.rng, self.tags(hidden)
        if not hidden and "own" not in self.veil and token == "owner" and rng.random() < .2:
            tags.append("own")
        elif not hidden and TOKENS[token]["clearance"] and rng.random() < .15:
            others = [tag for tag in TOKENS[token]["clearance"] if tag not in self.veil and tag != "log"]
            tags.append(rng.choice(others or ["home"]))
        kind = rng.choice("note note note html task task task reference file flashcard flashcard memory memory journal "
                          "session zotero batch mcp artifact artifact artifact".split())
        if other and kind in ("html", "session", "zotero", "batch", "mcp", "artifact"):
            kind = "note"
        visible = None if side == "a" else False
        names = [self.fresh_name(hidden=hidden)] if rng.random() < .4 else []
        links = []
        if rng.random() < .4:
            row = self.pick(hidden=visible)
            if row and row["kind"] not in ("line", "message"):
                links.append(rng.choice((
                    {"type": rng.choice(("about", "links_to", "supersedes")), "to": row["id"]},
                    {"type": rng.choice(("contains", "links_to")), "from": row["id"]})))
                if token not in ("owner", "laptop", "agents", "chatbots"):
                    links = []
        node = {"title": self.title(hidden), "tags": tags, "identifiers": names, "links": links}
        method, path, headers = "POST", "/v1/nodes", {}
        if rng.random() < .3:
            headers["X-Brain-Session"] = rng.choice(("s-one", "s-two"))
        if kind in ("note", "memory"):
            node |= {"kind": kind, "body": self.text(hidden)}
            if kind == "memory":
                node["force"] = token in self.keepers or rng.random() < .7
                node["props"] = rng.choice(({}, {"pinned": True}, {"project": "edwin"}))
            elif rng.random() < .3:
                node["props"] = {"aliases": [self.words(hidden)]}
        elif kind == "html":
            node |= {"kind": "note", "html": f"<!doctype html><title>{self.title(hidden)}</title>"
                                             f"<h1>{self.words(hidden)}</h1>"
                                             f"<p>{self.words(hidden, 20)}<a href='{self.name(hidden=visible)}'>x</a>"}
            if rng.random() < .5:
                self.names += 1
                node["source"] = {"url": f"https://{'hid' if hidden else 'vis'}.example.org/{self.names}"}
        elif kind == "task":
            path = "/v1/tasks"
            node |= self.task_fields()
            node["body"] = self.text(hidden)
            if rng.random() < .3 and (row := self.pick("note", hidden=visible)):
                node["checklist_source"] = row["id"]
            if rng.random() < .3 and (row := self.pick("task", hidden=visible)):
                node["links"].append({"type": "waits_for", "to": row["id"], "props": {"why": self.words(hidden)}})
        elif kind == "reference":
            node |= {"kind": kind, "props": {"author": [{"family": rng.choice(WORDS)}], "abstract": self.words(hidden, 9)}}
        elif kind == "file":
            node |= {"kind": kind, "props": {"filename": self.words(hidden) + ".pdf", "size": rng.randint(1, 9999)}}
        elif kind == "flashcard":
            node |= {"kind": kind, "props": {"front": self.words(hidden), "back": self.words(hidden),
                                             "deck": rng.choice(WORDS)}}
            if row := self.pick("note", hidden=visible):
                node["links"] = [{"type": "contains", "from": row["id"]}]
        elif kind == "journal":
            path, node = "/v1/journal", {"date": self.day(), "tz": rng.choice(ZONES[:3]), "title": node["title"],
                                         "body": self.text(hidden), "tags": tags}
        elif kind == "session":
            path = "/v1/sessions"
            name = self.fresh_name(hidden=hidden)["value"]
            node = {"harness": "claude", "id": name, "title": node["title"], "tags": tags,
                    "messages": [{"id": str(i), "role": rng.choice(("user", "assistant")), "body": self.words(hidden, 9)}
                                 for i in range(rng.randint(0, 3))]}
        elif kind == "zotero":
            path = "/v1/zotero/items"
            self.names += 1
            node = {"props": {"title": node["title"], "DOI": f"10.{'9' if hidden else '1'}/{self.names}"}, "tags": tags,
                    "citekey": f"{'hid' if hidden else 'vis'}{self.names}",
                    "parts": [{"kind": "note", "body": self.text(hidden), "position": 1},
                              {"kind": "file", "title": self.words(hidden), "props": {"filename": "a.pdf"}}]}
        elif kind == "batch":
            path = "/v1/tasks/batch"
            self.names += 1
            node = {"client_id": f"{'hid' if hidden else 'vis'}-{self.names}", "operations": [
                {"op": "add", "title": f"{self.title(hidden)} {i}", "tags": tags, **self.task_fields()}
                for i in range(rng.randint(1, 3))]}
        elif kind == "artifact":
            self.names += 1
            path, node = "/v1/artifacts", {
                "url": f"https://{'hid' if hidden else 'vis'}.example.org/{self.names}", "title": node["title"],
                "tags": tags, "about": self.words(hidden, 9), "version": "1", **self.artifact_fields(hidden)}
            if rng.random() < .5 and (row := self.pick("artifact", hidden=visible)):
                node["replaces"] = [row["id"]]
            urls = [name.partition(":")[2] for row in self.look() if row["kind"] == "note" and row["hidden"] == hidden
                    for name in row["names"] if name.startswith("url:")]
            if urls and rng.random() < .7:  # The note that has this address becomes the artifact.
                node["url"] = rng.choice(urls)
        if kind == "mcp":
            args = {"kind": rng.choice(("note", "memory", "flashcard")), "title": node["title"], "body": self.text(hidden),
                    "tags": tags, "force": True, "links": links,
                    "identifiers": [f"{i['scheme']}:{i['value']}" for i in names]}
            path, node = "/mcp", call("brain_add", args)
        there = None
        if other:
            # No links in the texts: B holds no hidden record to link to.
            there = {**node, "title": self.title(True), "body": self.words(True, 12) + " B"}
            node["body"] = self.words(True, 12) + " A"
        answer = self.do(method, path, node, token=token, side=side, headers=headers, other=there)
        if other and answer and answer[0] == 200:
            self.differing[json.loads(answer[2])["id"]] = kind
        return answer

    def artifact_fields(self, hidden=False):
        """What is told of an artifact; its project may be a hidden one, which must not show."""
        rng = self.rng
        names = [name.partition(":")[2] for row in self.look() for name in row["names"] if name.startswith("project:")]
        fields = {"project": rng.choice(names)} if names and rng.random() < .7 else {}
        return {**fields, **rng.choice(({}, {}, {"state": "waits", "question": self.words(hidden)}, {"state": "parked"},
                                        {"state": "outdated", "why": self.words(hidden)}, {"state": "current"},
                                        {"state": None}, {"version": rng.choice("123")},
                                        {"moved": {"version": rng.choice("123"), "revision": rng.randint(1, 4)}}))}

    def task_fields(self):
        rng, fields = self.rng, {}
        for key, value in (("due", self.when()), ("scheduled", self.when()), ("priority", rng.choice("ABC")),
                           ("waiting_on", self.words()), ("state", rng.choice(STATES))):
            if rng.random() < .4:
                fields[key] = value
        if rng.random() < .3:
            fields |= {"recur": rng.choice(RECUR), "scheduled": rng.choice(("2026-12-01", "2026-12-03"))}
        return fields

    # Writes that change one

    def edit(self, token, row, side="both", hidden=False):
        """A change to ROW, by any way there is."""
        rng = self.rng
        change = rng.choice(("title", "body", "props", "tags", "untag", "delete", "delete", "body", "title"))
        body = {"title": {"title": self.title(hidden)}, "body": {"body": self.text(hidden)},
                "props": {"set_props": {"colour": rng.choice(WORDS)}}, "tags": {"add_tags": self.tags()},
                "untag": {"remove_tags": rng.sample(TAGS, 2)}, "delete": {"deleted": not row["deleted"]}}[change]
        if rng.random() < .3:
            body["expect_revision"] = row["revision"] - (rng.random() < .1)
        ref = rng.choice([row["id"], row["id"], *row["names"]])
        if row["kind"] == "artifact" and rng.random() < .7:
            return self.do("POST", "/v1/artifacts", {"id": ref, "about": self.words(hidden, 9),
                                                     **self.artifact_fields(hidden)}, token=token, side=side)
        if row["kind"] == "task" and rng.random() < .8:
            if rng.random() < .6:
                body = self.task_fields() or {"state": "done"}
            if rng.random() < .2 and "tags" not in change and not {"add_tags", "remove_tags"} & {*body}:
                return self.do("POST", "/v1/tasks/batch", {"operations": [{"op": "set", "ref": ref, **body},
                                                                          {"op": "done", "ref": row["id"]}],
                                                           "dry_run": rng.random() < .3}, token=token, side=side)
            return self.do("PATCH", "/v1/tasks/" + quote(ref, safe=""), body, token=token, side=side)
        return self.do("PATCH", "/v1/nodes/" + quote(ref, safe=""), body, token=token, side=side)

    def link(self, token, src, dst, side="both"):
        rng = self.rng
        if src["kind"] == dst["kind"] == "task" and rng.random() < .7:
            kind, props = rng.choice((("waits_for", {"why": self.words(), "prepare": rng.random() < .5}),
                                      ("goes_ahead_of", {"why": self.words()})))
            return self.do("POST", "/v1/edges", {"src": src["id"], "dst": dst["id"], "type": kind, "props": props},
                           token=token, side=side, headers={"X-Brain-Session": "s-one"})
        if src["kind"] == dst["kind"] == "artifact" and rng.random() < .8:
            return self.do("POST", "/v1/edges", {"src": src["id"], "dst": dst["id"], "type": "supersedes"},
                           token=token, side=side)
        if dst["kind"] == "flashcard":
            return self.do("POST", f"/v1/decks/{src['id']}/cards", {"cards": [dst["id"]]}, token=token, side=side)
        body = {"src": src["id"], "dst": dst["id"], "type": rng.choice(("contains", "links_to", "about", "attached", "cites"))}
        if body["type"] == "contains" and rng.random() < .5:
            body["key"] = f"doc:{rng.randint(1, 9) * 10:06d}"
        return self.do("POST", "/v1/edges", body, token=token, side=side)

    def review(self, token, row, side="both"):
        # Few ids, so that the same writer has used one already for a hidden card.
        rng = self.rng
        ident = f"00000000-0000-4000-8000-{rng.randint(1, 40):012d}"
        review = {"id": ident, "card": row["id"], "grade": rng.randint(-2, 4),
                  "reviewed_at": (self.at - timedelta(hours=rng.randint(0, 60))).isoformat(timespec="seconds"),
                  "duration_ms": rng.choice((None, 900)), "mode": "type"}
        return self.do("POST", "/v1/reviews", {"reviews": [{k: v for k, v in review.items() if v is not None}]},
                       token=token, side=side)

    def line(self, token, side="both"):
        row = self.pick(hidden=None if side == "a" else False)
        body = {"text": self.words(side == "a", 9), "about": [row["id"]] if row and self.rng.random() < .5 else []}
        return self.do("POST", "/v1/log/lines", body, token=token, side=side)

    def compress(self, side):
        rows = self.twins.sql("a", "SELECT width, lo, generation FROM log_block WHERE live_id IS NULL"
                                   " ORDER BY width, lo LIMIT 1")
        if rows:
            row = rows[0]
            return self.do("POST", "/v1/log/blocks", {"lo": row["lo"], "hi": row["lo"] + row["width"] - 1,
                                                      "generation": row["generation"], "text": self.words(side == "a", 9)},
                           token="owner", side=side)

    def project(self, side="both", hidden=False):
        """A notes file, as the projector sends it."""
        rng, mark = self.rng, "hid" if hidden else "vis"
        path = f"{mark}/{rng.randint(1, 3)}.org"
        ids = rng.sample(range(1, 5), rng.randint(0, 3))
        notes = [{"id": f"{mark}-{path[4]}-{i}", "title": self.title(hidden), "tags": self.tags(),
                  "links": [self.link_name(hidden).replace("org-id:", "id:")
                            for _ in range(rng.randint(0, 2))]} for i in ids]
        tags = [rng.choice(self.veil_tags())] if hidden else ["roam"] if "roam" not in self.veil else []
        return self.do("POST", "/v1/projection", {"path": path, "tags": tags, "notes": notes},
                       token="projector", side=side)

    # What happens next

    def hidden_step(self):
        """A write that only A gets."""
        self.alone = True
        try:
            return self.a_hidden_step()
        finally:
            self.alone = False

    def a_hidden_step(self):
        rng, token = self.rng, self.rng.choice(self.keepers)
        logs = "log" in self.veil
        roll = rng.random()
        if logs and (self.veil == ["log"] or roll < .4):
            return self.compress("a") if rng.random() < .25 else self.line(token, "a")
        row = self.pick(extra=True, deleted=None) if rng.random() < .8 else self.pick(hidden=True, extra=False)
        if roll < .5 or not row:
            return self.make(token, "a", hidden=True)
        if not row["extra"]:
            if row["id"] in self.differing:
                return None
            self.sealed.add(row["id"])  # Never shown again: it is not what B holds.
        if roll < .62 and row["kind"] not in ("message", "line", "block") and not row["filed"]:
            return self.edit("owner", row, "a", hidden=True)
        if roll < .85 and (mate := self.pick(but=(row["id"],))):
            # A wait's end that is hidden must be its source.
            pair = (row, mate) if rng.random() < .6 or mate["kind"] == "task" else (mate, row)
            return self.link("owner", *pair, side="a")
        if roll < .93 and row["kind"] == "flashcard" and not row["deleted"]:
            return self.review("owner", row, "a")
        differing = {*self.sealed, *(r["id"] for r in self.world if r["extra"])}
        if roll < .97 and (edge := self.an_edge(hidden=True, of=differing)):
            return self.do("POST", f"/v1/edges/{edge['id']}/retract", {}, side="a")
        return self.project("a", hidden=True)

    def an_edge(self, hidden, of=None):
        self.look()
        edges = [e for e in self.edges if e["hidden"] == hidden and not e["retracted"]
                 and (of is None or {e["src"], e["dst"]} & of)]
        return self.rng.choice(edges) if edges else None

    def setup_step(self):
        """A write that both get, by a client that sees hidden records:
        records hidden for a time, or by a tag that is not the veil's."""
        rng, roll = self.rng, self.rng.random()
        hides = self.veil != ["log"]
        if roll < .2 and hides:
            return self.make("owner", hidden=True, other=rng.random() < .7)
        if roll < .4 and hides:
            row = self.pick(hidden=False)
            if row and row["kind"] not in ("line", "block", "message", "session") and not row["filed"]:
                return self.do("PATCH", "/v1/nodes/" + row["id"], {"add_tags": [rng.choice(self.veil_tags())]})
            return None
        if roll < .7 and hides:
            row = self.pick(hidden=True, extra=False)
            if row and row["id"] not in self.sealed and row["kind"] not in ("line", "block", "message", "session") \
                    and not row["filed"] and not row["page"]:
                path = "/v1/nodes/" + row["id"]
                if rng.random() < .4:
                    self.differing[row["id"]] = row["kind"]
                    return self.do("PATCH", path, {"title": self.words(True) + " A", "body": self.words(True, 9) + " A"},
                                   other={"title": self.words(True) + " B", "body": self.words(True, 9) + " B"})
                return self.do("PATCH", path, {"title": self.words(), "body": self.words(most=9) + f" {self.n}",
                                               "remove_tags": self.veil})
            return None
        if roll < .78:
            return self.project()
        if roll < .84 and "log" not in self.veil:
            return self.line("owner")
        if roll < .87 and "log" not in self.veil:
            return self.compress("both")
        if roll < .95 and self.look() and self.cursors:
            # The owner has read up to a write, which in A may be a hidden one.
            here = rng.choice(self.cursors)["seq"]
            there = self.twins.sql("b", "SELECT max(seq) AS seq FROM change WHERE seq <= %s", (here,))[0]["seq"]
            if there:
                return self.do("POST", "/v1/catchup/seen", {"cursor": str(here)}, other={"cursor": str(there)})
        row = self.pick("note", "artifact", hidden=False)
        if row and (row["kind"] == "artifact" or "closing-record" in row["tags"]):
            here = {"id": row["id"], "cursor": str(self.cursors[-1]["seq"])}
            if row["kind"] == "artifact" and rng.random() < .4:
                return self.do("POST", "/v1/artifacts/answered", here)
            return self.do("POST", "/v1/catchup/acknowledged", here)
        return self.make("owner")

    def client_write(self):
        """A write by a client that sees no hidden record; its answers are compared."""
        rng = self.rng
        writers = [c for c in self.clients if c in ("laptop", "chatbots", "agents")]
        if self.veil == ["roam"]:
            writers = ["laptop", "chatbots", "agents"]
        token, roll = rng.choice(writers), rng.random()
        if roll < .45:
            return self.make(token)
        if roll < .65:
            row = self.pick(hidden=False, deleted=None)
            return row and self.edit(token, row)
        if roll < .8:
            src, dst = self.pick("note", "task", "reference", hidden=False), self.pick(hidden=False)
            return src and dst and self.link(token, src, dst)
        if roll < .88:
            row = self.pick("flashcard", hidden=False)
            return row and self.review(token, row)
        if roll < .91 and (edge := self.an_edge(hidden=False)):
            return self.do("POST", f"/v1/edges/{edge['id']}/retract", {}, token=token)
        if roll < .94:
            query, headers = self.query(), {}
            return self.do("POST", "/v1/tag", {"query": query, "add": self.tags(), "remove": rng.sample(TAGS, 1),
                                               "dry_run": rng.random() < .5}, token=token, headers=headers)
        return self.guess_write(token)

    def guess_write(self, token):
        """A write that names records it may not see, or none."""
        rng, ref = self.rng, self.ref
        at = lambda *kinds: quote(ref(*kinds), safe="")  # noqa: E731
        title = {"title": self.words(), **({"expect_revision": rng.randint(1, 3)} if rng.random() < .3 else {})}
        task, body = self.task_fields() or {"state": "done"}, self.text()
        edge = rng.choice(self.edges)["id"] if self.look() and self.edges else self.uuid()
        review = {"id": self.uuid(), "card": ref("flashcard"), "grade": rng.randint(-2, 4),
                  "reviewed_at": "2026-12-01T10:00:00Z"}
        uid = self.dav_name()
        vtodo = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VTODO\r\nUID:" + (uid if uid.isascii() else "x") +
                 f"\r\nSUMMARY:{self.words()}\r\nDUE;VALUE=DATE:20261205\r\nEND:VTODO\r\nEND:VCALENDAR\r\n")
        match = rng.choice(({}, {}, {"If-Match": f'"{rng.randint(1, 3)}"'}, {"If-None-Match": "*"}))
        method, path, body, headers = rng.choice((
            lambda: ("PATCH", f"/v1/nodes/{at()}", title, {}),
            lambda: ("PATCH", f"/v1/nodes/{at()}", {"deleted": rng.random() < .5}, {}),
            lambda: ("PATCH", f"/v1/nodes/{at('note')}", {"body": body}, {}),
            lambda: ("PATCH", f"/v1/tasks/{at('task')}", task, {}),
            lambda: ("POST", "/v1/tasks/batch", {"operations": [{"op": "done", "ref": ref("task")}],
                                                 "dry_run": rng.random() < .5}, {}),
            lambda: ("POST", "/v1/tasks", {"title": self.words(), "checklist_source": ref("note")}, {}),
            lambda: ("POST", "/v1/tasks", {"title": self.words(), "body": f"[x]({self.name(hidden=True)})",
                                           "links": [{"type": "waits_for", "to": ref("task")}]}, {}),
            lambda: ("POST", "/v1/nodes", {"kind": "note", "title": self.words(), "body": f"[x]({self.name(hidden=True)})",
                                           "links": [{"type": "about", "to": ref()}] * rng.randint(0, 1)}, {}),
            lambda: ("POST", "/v1/nodes", {"kind": "memory", "title": self.any_title()}, {}),
            lambda: ("POST", "/v1/edges", {"src": ref(), "dst": ref(),
                                            "type": rng.choice(("about", "contains", "waits_for"))}, {}),
            lambda: ("POST", f"/v1/edges/{edge}/retract", {}, {}),
            lambda: ("POST", f"/v1/decks/{quote(self.whole(True), safe='')}/cards", {"cards": [ref("flashcard")]}, {}),
            lambda: ("POST", f"/v1/decks/{quote(self.whole(True), safe='')}/cards/remove",
                     {"cards": [ref("flashcard")]}, {}),
            lambda: ("POST", "/v1/reviews", {"reviews": [review]}, {}),
            lambda: ("POST", "/v1/catchup/seen", {"cursor": self.cursor()}, {}),
            lambda: ("POST", "/v1/catchup/acknowledged", {"id": ref("note", "artifact"), "cursor": self.cursor()}, {}),
            lambda: ("POST", "/v1/artifacts/answered", {"id": ref("artifact"), "cursor": self.cursor()}, {}),
            lambda: ("POST", "/v1/artifacts", {"id": ref("artifact"), **self.artifact_fields()}, {}),
            lambda: ("POST", "/v1/artifacts", {"id": ref("artifact"), "replaces": [ref("artifact")]}, {}),
            lambda: ("POST", "/mcp", call("brain_artifact", {"id": ref("artifact"), **self.artifact_fields()}), {}),
            lambda: ("POST", "/v1/log/lines", {"text": self.words()}, {}),
            lambda: ("POST", "/v1/log/redo", {"lo": 0, "hi": 1}, {}),
            lambda: ("POST", "/v1/projection", {"path": "vis/1.org", "notes": []}, {}),
            lambda: ("PUT", f"/dav/tasks/{quote(uid, safe='')}", vtodo, match),
            lambda: ("DELETE", f"/dav/tasks/{quote(uid, safe='')}", None, match),
            lambda: ("POST", "/mcp", call("brain_edit", {"id": ref(), "expect_revision": rng.randint(1, 3),
                                                             **title}), {}),
            lambda: ("POST", "/mcp", call("brain_task", {"id": ref("task"), **task}), {}),
            lambda: ("POST", "/mcp", call("brain_link", {"src": ref(), "dst": ref(), "type": "about"}), {}),
            lambda: ("POST", "/mcp", call("brain_review", {"tz": rng.choice(ZONES), **review}), {}),
            lambda: ("POST", "/mcp", call("brain_task_batch", {"operations": [
                {"op": "add", "title": self.words()}, {"op": "set", "ref": ref("task"), **task}]}), {}),
            lambda: ("POST", "/mcp", call("brain_journal_add", {"date": self.day(), "body": body, "tags": []}), {}),
        ))()
        return self.do(method, path, body, token=token, headers=headers)

    def any_title(self):
        row = self.pick(hidden=self.rng.random() < .7)
        return row["title"] if row and row["title"] else self.words()

    def dav_name(self):
        row = self.pick("task", hidden=self.rng.random() < .4)
        uids = [name.split(":", 1)[1] for name in row["names"] if name.startswith("ical")] if row else []
        name = self.rng.choice([row["id"], row["id"][-8:], row["number"], row["title"], *uids * 6]) if row else "new"
        return self.rng.choice((name, name, name, f"vis-{self.n}")).replace("/", "_") + ".ics"

    def query(self):
        """A search, in brain's language or not quite."""
        rng = self.rng
        def term():
            row = self.pick(deleted=None)
            return rng.choice((
                lambda: rng.choice(WORDS), lambda: rng.choice(WORDS), lambda: rng.choice(SECRET),
                lambda: f'"{self.words()}"', lambda: "-" + rng.choice(WORDS + SECRET), lambda: "tag:" + rng.choice(TAGS),
                lambda: "tag:" + rng.choice(("own", "prv", "roam", "log")), lambda: "kind:" + rng.choice(KINDS),
                lambda: f"date:{self.day()}..2026-12-20", lambda: "task:" + ((row or {}).get("number") or "3"),
                lambda: "*", lambda: "not " + rng.choice(WORDS), lambda: "(", lambda: "the"))()
        return rng.choice((" ", " or ", " and ")).join(term() for _ in range(rng.choice((1, 1, 2, 3))))

    def client_read(self):
        if self.pending and self.rng.random() < .7:
            token, method, path, body, headers = self.pending.pop()
        else:
            token = self.rng.choice(self.clients)
            method, path, body, headers = self.a_read(token)
        answer = self.do(method, path, body, token=token, headers=headers)
        if answer and answer[0] == 200 and len(self.pending) < 5:
            self.follow(token, method, path, body, headers, answer[2])

    def follow(self, token, method, path, body, headers, text):
        """The next page, where the answer names one."""
        def queue(path, body):
            self.pending.append((token, method, path, body, headers))
        if path == "/mcp":
            if token := re.search(r"Next page: ([\w.=-]+)", text.decode()):
                args = {**body["params"]["arguments"], "page": token[1]}
                queue(path, call(body["params"]["name"], args))
            return
        try:
            answer = json.loads(text)
        except ValueError:
            return
        url, query = urlsplit(path), dict(p.split("=", 1) for p in urlsplit(path).query.split("&") if "=" in p)
        after = answer.get("next_cursor") or (answer.get("cursor") if url.path not in ("/v1/catchup", "/v1/artifacts") else None)
        if after and query.get("after") != str(after):
            queue(f"{url.path}?" + "&".join(f"{k}={v}" for k, v in {**query, "after": quote(str(after))}.items()), None)
        if url.path == "/v1/catchup" and answer.get("more"):
            queue(f"{url.path}?" + "&".join(f"{k}={v}" for k, v in {
                **query, "before": answer["changes"][-1]["cursor"]}.items()), None)

        if url.path == "/v1/artifacts" and answer.get("more"):
            queue(f"{url.path}?" + "&".join(f"{k}={v}" for k, v in {
                **query, "offset": int(query.get("offset", 0)) + len(answer["results"])}.items()), None)

    def a_read(self, token):
        """(method, path, body, headers) of a request that reads."""
        rng, ref = self.rng, self.ref
        narrow = {"tasks": ("/v1/tasks", "/v1/tasks/waits", "/v1/agenda"), "notes": ("/v1/titles", "node"),
                  "agent-notes": ("/v1/titles", "node"),
                  "reviews": ("/v1/decks", "deck", "/v1/cards", "/v1/reviews", "/v1/due"),
                  "acknowledge": ()}.get(token)
        reads = {
            "/v1/whoami": dict, "/v1/kinds": dict,
            "/v1/resolve": lambda: dict(zip(("scheme", "value"), self.name(hidden=rng.random() < .5).split(":", 1))),
            "/v1/search": lambda: {"q": self.query(), "kind": rng.choice(KINDS), "tag": self.a_tag(), "limit": self.limit(),
                                   "by": rng.choice(("words", "meaning", "both"))},
            "/v1/titles": lambda: {"q": self.words(rng.random() < .3), "title": self.any_title(), "kind": rng.choice(KINDS),
                                   "tag": self.a_tag(), "limit": self.limit()},
            "/v1/recent": lambda: {"kind": rng.choice(KINDS), "tag": self.a_tag(), "limit": self.limit(),
                                   "session": rng.choice(("s-one", "s-two", "none"))},
            "/v1/wake": lambda: {"project": rng.choice(("edwin", "none")), "lines": self.limit(),
                                 "max_bytes": rng.choice((100, 600, 6000))},
            "/v1/journal": lambda: {"date": self.day(), "to": "2026-12-20", "tz": rng.choice(ZONES), "limit": self.limit()},
            "/v1/tasks": lambda: {"state": rng.choice(("open", "closed", "all", *STATES, "todo,next")), "tag": self.a_tag(),
                                  "q": self.query(), "limit": self.limit(), "offset": rng.randint(0, 6)},
            "/v1/tasks/waits": dict,
            "/v1/agenda": lambda: {"from": self.day(), "days": rng.choice((1, 7, 40, 366)), "tag": self.a_tag(),
                                   "projections": "1"},
            "/v1/changes": lambda: {"after": rng.choice((self.cursor(), "now", 0)), "kind": rng.choice(KINDS),
                                    "limit": self.limit()},
            "/v1/catchup": lambda: {"new": "1", "kind": rng.choice(KINDS), "tag": self.a_tag(), "limit": self.limit(),
                                    "before": self.cursor(), "after": self.cursor()},
            "/v1/artifacts": lambda: {"news": "1", "state": rng.choice(("waits", "current,parked", "replaced")),
                                      "limit": self.limit()},
            "/v1/log/blocks": dict, "/v1/log/zoom": lambda: {"lo": 0, "hi": rng.choice((1, 3, 7))},
            "/v1/log/recall": lambda: {"q": rng.choice(WORDS + SECRET)},
            "/v1/decks": dict, "/v1/cards": lambda: {"after": ref(), "limit": self.limit()},
            "/v1/reviews": lambda: {"after": self.cursor(), "card": ref("flashcard"), "limit": self.limit()},
            "/v1/due": lambda: {"deck": self.whole(True), "limit": rng.choice((1, 3, 100)), "new": rng.randint(0, 9),
                                "tz": rng.choice(ZONES)},
        }
        ways = [*reads, *reads] + ["/v1/search", "/v1/catchup", "/v1/artifacts"] * 3
        ways += ["node"] * 8 + ["item"] * 3 + ["like"] * 3 + ["html", "deck", "deck"]
        if token in ("laptop", "chatbots", "agents"):
            ways += ["mcp"] * 25 + ["dav"] * 9
        if narrow is not None and rng.random() < .85:
            ways = narrow or ["other"]
        way = rng.choice([*ways, "other"] if rng.random() < .1 else ways)
        if way in reads:
            keep = rng.choice((.2, .5, .9))
            must = {"/v1/search": "q", "/v1/journal": "date", "/v1/resolve": ("scheme", "value"),
                    "/v1/log/recall": "q"}.get(way, ())
            query = {k: v for k, v in reads[way]().items() if rng.random() < keep or k in must}
            if query and rng.random() < .06:
                query[rng.choice([*query])] = rng.choice(ODD)
            return "GET", way + ("?" + urlencode(query) if query else ""), None, {}
        at = quote(ref(), safe="")
        if way == "node":
            return "GET", f"/v1/nodes/{at}" + rng.choice(("", "", "/history")), None, {}
        if way == "item":
            return "GET", f"/v1/items/{quote(self.whole(False), safe='')}?limit={rng.choice((1, 2, 20))}", None, {}
        if way == "like":
            return "GET", f"/v1/nodes/{at}/like?limit={self.limit()}" + rng.choice(("", "&kind=note", "&tag=home")), None, {}
        if way == "html":
            return "GET", f"/v1/nodes/{quote(self.page(), safe='')}/html" + rng.choice(("", "?revision=1")), None, {}
        if way == "deck":
            return "GET", f"/v1/decks/{quote(self.whole(True), safe='')}?limit={self.limit()}", None, {}
        if way == "mcp":
            return "POST", "/mcp", self.a_tool(), {}
        if way == "dav":
            return self.a_dav()
        return rng.choice((
            ("GET", "/v1/nothing", None, {}), ("POST", "/v1/reviews", {"reviews": []}, {}),
            ("POST", "/v1/nodes", {"kind": "nothing", "title": "x"}, {}), ("GET", "/mcp", None, {}),
            ("PATCH", f"/v1/nodes/{at}", {"title": 3}, {}),
            ("POST", "/v1/catchup/acknowledged", {"id": ref("note"), "cursor": "0"}, {}),
            ("POST", "/v1/edges", {"src": ref(), "dst": ref(), "type": "nothing"}, {}),
            ("PROPFIND", "/dav/tasks/", None, {"Depth": "1"})))

    def a_tag(self):
        return self.rng.choice((*TAGS, "own", "prv", "roam", "log", "nothing"))

    def a_tool(self):
        rng, ref = self.rng, self.ref
        method = rng.random()
        if method < .04:
            asked = rng.choice(("initialize", "ping", "tools/list", "nothing"))
            return {"jsonrpc": "2.0", "id": 1, "method": asked, "params": {}}
        name, args = rng.choice((
            ("brain_wake", {"lines": self.limit(), "project": "edwin"}),
            ("brain_search", {"query": self.query(), "kind": rng.choice(KINDS), "limit": self.limit(),
                              "by": rng.choice(("words", "meaning", "both"))}),
            ("brain_like", {"id": ref(), "limit": self.limit()}),
            ("brain_show", {"id": ref(), "history": True}), ("brain_show", {"id": ref(), "history": True}),
            ("brain_item", {"id": self.whole(False), "limit": rng.choice((1, 2, 20))}),
            ("brain_read_field", {"id": self.page(), "field": "html", "revision": 1}),
            ("brain_read_field", {"id": ref(), "field": rng.choice(("body", "props", "tags")),
                                  "revision": rng.choice((1, 1, 1, 2, 3)), "offset": rng.choice((0, 0, 4096))}),
            ("brain_journal_list", {"date": self.day(), "to": "2026-12-20", "tz": rng.choice(ZONES), "limit": self.limit()}),
            ("brain_tasks", {"view": rng.choice(("agenda", "list")), "days": rng.choice((1, 7, 40)), "from": self.day(),
                             "state": rng.choice(("open", "all")), "tag": self.a_tag(), "query": self.query()}),
            ("brain_changes", {"new": rng.random() < .5, "kind": rng.choice(KINDS), "tag": self.a_tag(), "limit": self.limit(),
                               "before": self.cursor(), "after": self.cursor()}),
            ("brain_artifacts", {"news": rng.random() < .5, "limit": self.limit()}), ("brain_artifacts", {}),
            ("brain_changes", {"new": True}), ("brain_decks", {}),
            ("brain_due", {"decks": [self.whole(True)], "limit": rng.choice((1, 3, 100)), "new": rng.randint(0, 9),
                           "tz": rng.choice(ZONES)}),
            ("brain_nothing", {})))
        must = {"id", "field", "query", "date"}
        keep = rng.choice((.2, .6, 1))
        return call(name, {k: v for k, v in args.items() if k in must or rng.random() < keep})

    def a_dav(self):
        rng = self.rng
        name = quote(self.dav_name(), safe="")
        event = quote((self.pick("task", deleted=None) or {"id": "x"})["id"] + rng.choice(("-due.ics", "-scheduled.ics")))
        props = "".join(rng.sample(DAV_PROPS, rng.randint(1, 4)))
        place = rng.choice(("tasks", "calendar"))
        hrefs = "".join(f"<d:href>/dav/{place}/{quote(self.dav_name(), safe='')}</d:href>" for _ in range(2)) \
            + f"<d:href>/dav/{place}/{event}</d:href>"
        multiget = DAV.format("x", props, hrefs).replace("d:x", "c:calendar-multiget")
        find = DAV.format("propfind", props, "")
        asked = DAV.format("x", props, '<c:filter><c:comp-filter name="VCALENDAR"/></c:filter>')
        asked = asked.replace("d:x", "c:calendar-query")
        return rng.choice((
            ("PROPFIND", rng.choice(("/dav/", "/dav/tasks/", "/dav/calendar/")), rng.choice((find, find, "")),
             {"Depth": rng.choice("01")}),
            ("PROPFIND", f"/dav/tasks/{name}", find, {"Depth": "0"}),
            ("REPORT", f"/dav/{place}/", multiget, {}), ("REPORT", f"/dav/{place}/", asked, {}),
            ("GET", f"/dav/tasks/{name}", None, {}), ("HEAD", f"/dav/tasks/{name}", None, {}),
            ("GET", f"/dav/calendar/{event}", None, {}), ("OPTIONS", "/dav/", None, {}),
            ("PROPFIND", "/.well-known/caldav", None, {})))

    def run(self, writes, reads):
        """Fill both twins, then ask, with more writes in between."""
        rng = self.rng
        def write():
            roll = rng.random()
            (self.hidden_step if roll < .4 else self.setup_step if roll < .6 else self.client_write)()
        try:
            for i in range(writes):
                write()
            self.do("INDEX", "")
            for i in range(reads):
                self.client_read()
                if rng.random() < .15:
                    write()
                if self.twins.model and rng.random() < .05:
                    self.do("INDEX", "")
        except Parted:
            pass
        return self


def call(tool, arguments):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
