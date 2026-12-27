"""brain-wiki: brain's records as plain web pages, to read and not to write.

    brain-wiki serve CONFIG    answer requests (behind a sign-in proxy)
    brain-wiki copy CONFIG     write every page to a folder, for when brain is down

It asks brain's HTTP interface with a token that only reads and is cleared
for no hiding tag, so brain decides what is seen: nothing here filters. Its
own pages have no script. An HTML note runs in a frame of its own, locked by
RAW_POLICY below. Design, limits and settings: docs/wiki.md.
"""

import hashlib
import hmac
import html
import http.client
import json
import os
import re
import shutil
import stat
import sys
import time
import traceback
import urllib.error
import urllib.request
from collections import namedtuple
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from markdown_it import MarkdownIt
from markdown_it.token import Token

# The kinds that have a page, as their heading in a list. Cards are read from
# their decks and are in no list of their own. Whatever else brain holds
# (sessions, the memory log, people) is not shown.
KINDS = {"note": "Notes", "task": "Tasks", "reference": "References", "file": "Files", "memory": "Memories",
         "flashcard": "Flashcards"}
LISTED = [kind for kind in KINDS if kind != "flashcard"]
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
BRAIN_PAGE = 200  # the most rows brain gives at once
LINK_LIMIT = 500  # the most links brain gives with a record; it does not say when there are more
LOOKUPS = 100  # the most names one page's text may have looked up

COMMON = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
          "Cross-Origin-Resource-Policy": "same-origin", "X-DNS-Prefetch-Control": "off"}
# WIKI is the wiki's own address. Pictures come from /file/ alone: another address of this host may do
# something when it is fetched, such as sign the reader out.
PAGE_POLICY = ("default-src 'none'; style-src WIKI/wiki.css; img-src WIKI/file/; media-src WIKI/file/;"
               " form-action WIKI/search; base-uri 'none'; frame-ancestors 'none'")
# An HTML note is a stranger's program. These words and this policy were
# tried with hostile pages in three browsers (docs/wiki.md). They are
# fewer than brain_page.SANDBOX: allow-forms stays because a page's own submit
# handler does not run without it; form-action still stops every sending. The
# policy goes with the page itself, so it holds without the frame too.
SANDBOX = "allow-scripts allow-forms"
RAW_POLICY = (f"sandbox {SANDBOX}; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline';"
              " img-src data: blob:; media-src data: blob:; font-src data:; form-action 'none'; base-uri 'none';"
              " frame-ancestors 'self'")
FILE_POLICY = "sandbox; default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"

Answer = namedtuple("Answer", "status body type headers", defaults=("text/html; charset=utf-8", {}))


class Missing(Exception):
    """No such record, or one the wiki may not see: the reader is not told which."""


class Refused(Exception):
    """brain cannot read the question; the message is brain's."""


class Down(Exception):
    """brain cannot be reached or has failed."""


# --- brain


class Brain:
    def __init__(self, url, token):
        self.url, self.token = url.rstrip("/"), token
        # Straight to brain: no proxy from the environment sees the token, and a redirect is not followed.
        self.opener = urllib.request.OpenerDirector()
        for handler in (urllib.request.HTTPHandler, urllib.request.HTTPSHandler, urllib.request.HTTPErrorProcessor,
                        urllib.request.HTTPDefaultErrorHandler):
            self.opener.add_handler(handler())

    def text(self, path, **query):
        request = urllib.request.Request(self.url + path + ("?" + urlencode(query) if query else ""),
                                         headers={"Authorization": f"Bearer {self.token}"})
        try:
            with self.opener.open(request, timeout=20) as response:
                return response.read().decode()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise Missing from None
            if error.code == 400:
                raise Refused(json.loads(error.read()).get("error", "")) from None
            if error.code >= 500:
                raise Down from None
            raise RuntimeError(f"brain answered {error.code}") from None
        except (OSError, http.client.HTTPException):
            raise Down from None

    def get(self, path, **query):
        return json.loads(self.text(path, **query))

    def node(self, ref):
        """The record REF names, if it has a page here."""
        try:
            node = self.get("/v1/nodes/" + quote(ref, safe=""))
        except Refused:
            raise Missing from None
        if node["deleted_at"] or node["kind"] not in KINDS:
            raise Missing
        return node

    def every(self, kinds, **query):
        """Every record of some KINDS, by name."""
        rows = []
        for kind in kinds:
            after = ""
            while found := self.get("/v1/titles", kind=kind, limit=BRAIN_PAGE, after=after, **query)["results"]:
                if found[-1]["id"] <= after:
                    raise RuntimeError("brain gave the same titles again")  # one from before `after`
                rows += found
                after = found[-1]["id"]
        return rows


# --- words


def e(value):
    """VALUE as text in a page. Records hold what their writers put there."""
    return html.escape(str(value)) if isinstance(value, (str, int, float)) else ""


def name(row):
    """What names a record in an address: a task's number, or the id."""
    return f"task:{row['number']}" if row["kind"] == "task" and row.get("number") else row["id"]


def href(row):
    return "/r/" + quote(name(row), safe=":")


def html_page(node):
    """What brain says of the HTML page a note is, or None (docs/API.md §11)."""
    page = node["props"].get("page")
    return page if node["kind"] == "note" and isinstance(page, dict) and page.get("format") == "html" else None


def slug(text, taken):
    """A name for the heading TEXT that is not yet TAKEN, a dict from each
    name to the last number put behind it."""
    found = base = re.sub(r"[^\w]+", "-", text.lower()).strip("-") or "part"
    while found in taken:
        taken[base] += 1
        found = f"{base}-{taken[base]}"
    taken[found] = 0
    return found


# Raw HTML is off: what looks like a tag is shown as text. Every address is
# let through here and judged in Text.target, in one place.
MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
MARKDOWN.validateLink = lambda url: True


def excerpt(text):
    """A piece of a Markdown text without the addresses of its links, the marks
    of its headings and strong words and the bars of its tables; the piece may
    begin or end within a link."""
    text = re.sub(r"\*\*|(?:^|(?<=\s))\|(?:[\s:|-]*\|)?(?=\s|$)", "", text)
    text = re.sub(r"^([^\[\]]*)\]\([^()\s]*\)", r"\1", text)
    text = re.sub(r"!?\[([^\[\]]*)\]\([^()\s]*\)?", r"\1", text)
    text = re.sub(r"(^|\s)(?:brain:)?[0-9a-f-]{8,36}\)\s?", r"\1", text)
    return re.sub(r"(^|\s)#{1,6}\s", r"\1", re.sub(r"!?\[([^\[\]]{2,}?)(?= \.\.\. |$)", r"\1", text))


class Text:
    """Markdown from a record as HTML. LOOK_UP gives the address of the
    record a link name stands for, or None when the wiki cannot see it."""

    def __init__(self, source, look_up, title=None):
        self.look_up, self.headings = look_up, []
        tokens, taken = MARKDOWN.parse(source or ""), {"page": 0, "top": 0}
        if title and len(tokens) > 2 and tokens[0].tag == "h1" and tokens[1].content.strip() == title.strip():
            tokens = tokens[3:]
        for i, token in enumerate(tokens):
            if token.type == "inline":
                token.children = self.inline(token.children)
                if i > 1 and tokens[i - 2].type == "list_item_open":
                    self.step(token.children)
            elif token.type in ("heading_open", "heading_close"):
                token.tag = f"h{min(6, int(token.tag[1]) + 1)}"  # the title is the page's h1
                if token.type == "heading_open":
                    words = "".join(t.content for t in tokens[i + 1].children if t.type in ("text", "code_inline"))
                    token.attrSet("id", slug(words, taken))
                    self.headings.append((token.tag, token.attrGet("id"), words))
        self.html = MARKDOWN.renderer.render(tokens, MARKDOWN.options, {})

    def target(self, address):
        """Where a link in the text may lead: the web, this page or a record."""
        if len(address) > 2048:
            return None  # longer than any name brain keeps
        if re.match(r"(?:https?://|mailto:|#)", address, re.IGNORECASE):
            return address
        scheme, colon, value = unquote(address).partition(":")
        return self.look_up(scheme.lower(), value.strip()) if colon and value.strip() else None

    def inline(self, tokens):
        out, open_links = [], []
        for token in tokens:
            if token.type == "link_open":
                address = self.target(token.attrGet("href"))
                open_links.append(address)
                if address:
                    token.attrs = {"href": address}
                    out.append(token)
            elif token.type == "link_close":
                if open_links.pop():
                    out.append(token)
            elif token.type == "image":
                out.append(self.picture(token, any(open_links)))
            else:
                out.append(token)
        return out

    def picture(self, token, in_link):
        """A picture the wiki holds. One from elsewhere is a link: fetching it would tell that the page was read."""
        address, words = self.target(token.attrGet("src")), e(token.content)
        shown = Token("html_inline", "", 0)
        if address and address.startswith("/r/") and UUID.fullmatch(address[3:]):
            shown.content = f'<img src="/file/{address[3:]}" alt="{words}" loading="lazy">'
        elif address and not in_link:
            shown.content = f'<a href="{e(address)}">{words or "picture"}</a>'
        else:
            shown.content = words
        return shown

    @staticmethod
    def step(tokens):
        """`[ ] ` or `[x] ` at the start of a list item: a box."""
        found = tokens and tokens[0].type == "text" and re.match(r"\[([ xX])\] ", tokens[0].content)
        if found:
            tokens[0].content = tokens[0].content[4:]
            done = "" if found[1] == " " else " checked"
            tokens.insert(0, Token("html_inline", "", 0, content=f'<input type="checkbox" disabled{done}> '))

    def contents(self):
        rows = [f'<li><a href="#{e(anchor)}">{e(words)}</a></li>' for tag, anchor, words in self.headings if tag == "h2"]
        return f'<details class="toc"><summary>Contents</summary><ol>{"".join(rows)}</ol></details>' if len(rows) > 3 else ""


# --- pages


class Wiki:
    def __init__(self, config):
        self.brain = Brain(config["brain"], Path(config["tokenFile"]).read_text().strip())
        self.origin, self.start_id = config["origin"].rstrip("/"), config.get("start")
        self.zone, self.host = ZoneInfo(config.get("zone", "UTC")), config.get("host")
        self.roots = [os.path.realpath(root) for root in config.get("files", [])]
        self.folder, self.copy_hours = Path(config["copy"]) if config.get("copy") else None, config.get("copyHours", 24)
        self.ask_first = config.get("askFirst", False)
        self.notice, self.named = "", None

    # Where the words of a page come together.

    def link(self, row):
        """A record by its title: the one way a page names another. The copy
        notes whom its pages name, but for those without a title (an empty one is
        one), whom brain does not list."""
        if self.named is not None and row["title"] is not None:
            self.named.add(row["id"])
        return f'<a href="{e(href(row))}">{e(row["title"] or "Untitled")}</a>'

    def page(self, title, main, *, foot="", words="", status=200):
        notice = f'<p class="notice">{e(self.notice)}</p>' if self.notice else ""
        foot = f"<footer>{foot}</footer>" if foot else ""
        return Answer(status, f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>{e(title)}</title>
<link rel="stylesheet" href="/wiki.css">
</head>
<body id="top">
<header>
<a href="/">Start</a>
<a href="/all">All pages</a>
<form action="/search" role="search">
<input type="search" name="q" aria-label="Search words" value="{e(words)}">
<button>Search</button>
</form>
</header>
{notice}
<main>
{main}
</main>
{foot}
</body>
</html>
""".encode())

    def missing(self):
        return self.page("No such page", "<h1>No such page</h1><p>There is nothing here, or it is not shown in this "
                         'wiki. Search for it above, or go to the <a href="/">start page</a>.</p>', status=404)

    def when(self, value, short=False, clock=True):
        """A date or time in brain's form, in the reader's zone."""
        try:
            if len(value) == 10:
                day, clock = date.fromisoformat(value), ""
            else:
                moment = datetime.fromisoformat(value)
                moment = moment.astimezone(self.zone) if moment.tzinfo else moment
                day, clock = moment.date(), f", {moment:%H:%M}" if clock else ""
        except (TypeError, ValueError, OverflowError):
            return e(value)
        return f'<time datetime="{day}">{day.day} {day:%b}</time>' if short else \
            f'<time datetime="{day}">{day.day} {day:%B %Y}</time>{clock}'

    def day(self, value):
        """The day alone of an instant brain gives."""
        return self.when(value, clock=False)

    def rows(self, rows, dated=None, late=()):
        """A list of records, each with its kind and the date DATED gives it; those in LATE are overdue."""
        lines = [f'<li>{self.when(dated(row), short=True) if dated else ""} {self.link(row)} <small>{e(row["kind"])}'
                 f'{", <span class=late>overdue</span>" if row in late else ""}</small></li>' for row in rows]
        return f'<ul class="list">{"".join(lines)}</ul>'

    def text(self, node):
        """A record's body. Links in it that brain already gave with the record need no question."""
        known = {}
        for row in node["links"]:
            known["brain", row["id"]] = href(row) if row["kind"] in KINDS else None
            if row["kind"] == "task":
                known["task", row["number"]] = href(row)
        asked = 0

        def look_up(scheme, value):
            nonlocal asked
            if scheme == "id":
                scheme, value = "org-id", value.partition("::")[0]
            if (scheme, value) not in known:
                asked += 1
                if asked > LOOKUPS:
                    return None
                try:
                    known[scheme, value] = href(self.brain.node(value if scheme == "brain" else f"{scheme}:{value}"))
                except Missing:
                    known[scheme, value] = None
            return known[scheme, value]

        return Text(node["body"], look_up, node["title"])

    # The answers.

    def answer(self, path, query):
        """The page at PATH, asked of brain now."""
        section, _, rest = path[1:].partition("/")
        rest = unquote(rest)
        if path == "/":
            return self.start()
        if path == "/search":
            return self.search(query.get("q", "").strip(), query.get("kind"))
        if section == "all" and (not rest or rest in LISTED):
            return self.all(rest, self.brain.every([rest] if rest else LISTED))
        if section == "tag" and rest:
            return self.tag(rest, self.brain.every(LISTED, tag=rest))
        if section == "r" and rest:
            node = self.brain.node(rest)
            return self.record(node) if rest == name(node) else Answer(302, b"", headers={"Location": href(node)})
        if section in ("raw", "run", "text") and UUID.fullmatch(rest):
            node = self.brain.node(rest)
            if html_page(node):
                return {"raw": self.raw, "run": self.running, "text": self.as_text}[section](node)
        if section == "file" and UUID.fullmatch(rest):
            return self.file(self.file_path(self.brain.node(rest)))
        raise Missing

    def start(self):
        try:
            node = self.brain.node(self.start_id or "")
            title, body = node["title"], self.text(node).html
        except Missing:
            title, body = "Start", ""
        today = datetime.now(self.zone).date()
        agenda = self.brain.get("/v1/agenda", **{"from": today.isoformat(), "days": 14})
        due = agenda["overdue"] + [task for day in agenda["dated"] for task in day["tasks"]]
        recent = self.brain.get("/v1/recent", limit=BRAIN_PAGE)["results"]
        main = f"<h1>{e(title)}</h1>{body}"
        if due:
            main += "<h2>Due soon</h2>" + self.rows(due, lambda task: task["props"][task["why"]], agenda["overdue"])
        main += "<h2>Recently changed</h2>" + self.rows(
            [row for row in recent if row["kind"] in LISTED][:10],
            lambda row: datetime.fromisoformat(row["updated_at"]).astimezone(self.zone).date().isoformat())
        return self.page(title, main)

    def asks(self, node):
        """Whether an HTML note waits for a click: it says it was taken from elsewhere, and the settings want that."""
        return self.ask_first and bool((html_page(node) or {}).get("source"))

    def running(self, node):
        return self.record(node, run=True)

    def record(self, node, run=False):
        props, kind = node["props"], node["kind"]
        interactive = html_page(node)
        meta = [f'{kind.capitalize()}{", an HTML page" if interactive else ""}, changed {self.day(node["updated_at"])},'
                f' made {self.day(node["created_at"])}.']
        if node["tags"]:
            meta.append("Tags: " + ", ".join(f'<a href="/tag/{quote(tag, safe="")}">{e(tag)}</a>' for tag in node["tags"]))
        fields = {"task": self.task_fields, "reference": self.reference_fields, "file": self.file_fields,
                  "note": self.note_fields}.get(kind)
        fields = [f"<dt>{label}</dt><dd>{value}</dd>" for label, value in (fields(node) if fields else []) if value]
        main = [f'<h1>{e(node["title"] or "Untitled")}</h1><p class="meta">{"<br>".join(meta)}</p>']
        if fields:
            main.append(f'<dl>{"".join(fields)}</dl>')
        if interactive and self.asks(node) and not run:
            main.append('<p class="links"><span>This page was taken from elsewhere, and runs a program of its own.</span> '
                        f'<a href="/run/{node["id"]}">Run it</a> <a href="/text/{node["id"]}">Its text</a></p>')
        elif interactive:
            main.append(f"""<div id="page">
<p class="links"><span>Below is a page from the notes, not the wiki itself. Never type a password into it.</span>
<a href="/text/{node["id"]}">Its text</a> <a href="#page">Fill the window</a> <a href="#top">Back to the note</a></p>
<iframe sandbox="{SANDBOX}" src="/raw/{node["id"]}" title="{e(node["title"])}"></iframe>
</div>""")
        elif kind == "flashcard":
            main += [f"<h2>{side.capitalize()}</h2>{Text(words, lambda *_: None).html}"
                     for side in ("front", "back", "extra") if isinstance(words := props.get(side), str) and words]
        elif kind == "note" and "sources" in props:
            main.append("<p>This note is kept in a file, not in brain: only its title, tags and links are here.</p>")
        else:
            text = self.text(node)
            main += [text.contents(), text.html]
            if kind == "reference" and isinstance(props.get("abstract"), str):
                main.append(f'<h2>Abstract</h2><p>{e(props["abstract"])}</p>')
        main.append(self.links(node["links"], node["tags"]))
        by = f', last written by {e(node["updated_by_title"])}' if node.get("updated_by_title") else ""
        return self.page(node["title"] or "Untitled", "\n".join(main),
                         foot=f'Record {e(name(node))}, version {node["revision"]}{by}.')

    def links(self, links, tags):
        """What a record links to and what links to it, by kind, each record once with all that joins them and
        the tags it has beyond TAGS, those of the record itself."""
        out = []
        for heading, forward in (("Links from here", True), ("What links here", False)):
            found = {}
            for row in links:
                if row["forward"] == forward and row["kind"] in KINDS:
                    found.setdefault(row["id"], (row, set()))[1].update({row["rel"].replace("_", " ")} - {"links to", "linked from"})
            groups = []
            for kind, plural in KINDS.items():
                lines = [f"<li>{e(', '.join(sorted(rels)).capitalize() + ': ') if rels else ''}{self.link(row)}"
                         f" <small>{e(', '.join(sorted({*row['tags']} - {*tags})))}</small></li>"
                         for row, rels in found.values() if row["kind"] == kind]
                if lines:
                    groups.append(f'<dt>{plural}</dt><dd><ul class="list">{"".join(lines)}</ul></dd>')
            if groups:
                out.append(f'<h2>{heading}</h2><dl class="by-kind">{"".join(groups)}</dl>')
        if len(links) >= LINK_LIMIT:
            out.append(f"<p>These are {LINK_LIMIT} of this record's links; there may be more.</p>")
        return "\n".join(out)

    def note_fields(self, node):
        """What a note says of itself in single words: the plain values under the prop that has the name of one of its tags."""
        return [(e(label.replace("_", " ").capitalize()), e(str(value))) for tag in node["tags"]
                if isinstance(said := node["props"].get(tag), dict)
                for label, value in said.items() if isinstance(value, (str, int, float)) and not isinstance(value, bool)]

    def task_fields(self, node):
        props = node["props"]
        waits = ", ".join(self.link({**task, "kind": "task"}) for task in node.get("waits_for", ())
                          if not (task["finished"] or task["ahead"] or task["deleted_at"]))
        may = {"wait": "not yet", "prepare": "not yet, only be prepared"}.get(node.get("may"))
        return [("State", e(props.get("state") or "todo")),
                ("May start", f"{may}: waits for {waits}" if may and waits else ""), ("Due", self.when(props.get("due"))),
                ("Scheduled", self.when(props.get("scheduled"))), ("Priority", e(props.get("priority"))),
                ("Repeats", e(props.get("recur"))), ("Waits for", e(props.get("waiting_on"))),
                ("Closed", self.when(props.get("closed")))]

    def reference_fields(self, node):
        props, authors = node["props"], node["props"].get("author")
        people = [" ".join(e(person[part]) for part in ("given", "family", "literal") if person.get(part))
                  for person in (authors if isinstance(authors, list) else []) if isinstance(person, dict)]
        issued = props.get("issued")
        parts = issued.get("date-parts") if isinstance(issued, dict) else None
        year = parts[0][0] if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0] else None
        where = [f'<cite>{e(props.get("container-title"))}</cite>' if e(props.get("container-title")) else "",
                 e(props.get("volume")), f'({e(props["issue"])})' if e(props.get("issue")) else "",
                 f'pages {e(props["page"])}' if e(props.get("page")) else ""]
        doi, url = props.get("DOI"), props.get("URL")
        return [("Authors", ", ".join(people)), ("Year", e(year)), ("In", " ".join(filter(None, where))),
                ("Publisher", e(props.get("publisher"))),
                ("DOI", f'<a href="https://doi.org/{quote(doi)}">{e(doi)}</a>' if isinstance(doi, str) else ""),
                ("Address", f'<a href="{e(url)}">{e(url)}</a>'
                 if isinstance(url, str) and re.match(r"https?://", url, re.IGNORECASE) else "")]

    def as_text(self, node):
        return self.page(node["title"], f'<h1>{e(node["title"])}</h1><p class="meta">The text brain reads in '
                         f'<a href="{e(href(node))}">this page</a>.</p>{self.text(node).html}')

    def raw(self, node):
        """The HTML note itself, for the frame. RAW_POLICY goes with it (policy)."""
        return Answer(200, self.brain.text(f'/v1/nodes/{node["id"]}/html', revision=node["revision"]).encode())

    def search(self, words, kind):
        kind = kind if kind in KINDS else None
        if not words:
            return self.page("Search", "<h1>Search</h1><p>Write what to look for in the field above. "
                             "<code>tag:garden</code> finds a tag, <code>\"two words\"</code> a phrase.</p>")
        note = ""
        try:
            found = self.brain.get("/v1/search", q=words, limit=50, **({"kind": kind} if kind else {}))["results"]
        except Refused as error:
            found, note = [], f"<p>{e(str(error))}</p>"
        nav = "".join(f'<a href="{e("/search?" + urlencode({"q": words, **({"kind": k} if k else {})}))}"'
                      f'{" aria-current=page" if k == kind else ""}>{label}</a>'
                      for k, label in {None: "All", **KINDS}.items())
        return self.page(f"{words}, search", self.found(words, [row for row in found if row["kind"] in KINDS], nav) + note,
                         words=words)

    def found(self, words, rows, nav=""):
        near = sum(row.get("by") == "meaning" for row in rows)
        count = "Nothing" if len(rows) == near else "The first 50" if len(rows) == 50 and not near else len(rows) - near
        main = [f"<h1>{count} found for “{e(words)}”</h1>",
                f"<p>{near} more may be about the same.</p>" if near else "",
                f'<nav class="links" aria-label="Kind">{nav}</nav>' if nav else ""]
        for row in rows:
            snippet = re.sub(r"«([^«»]*)»", r"<mark>\1</mark>", e(excerpt(row.get("snippet") or "")))
            main.append(f'<h2>{self.link(row)}</h2><p><small>{e(row["kind"])}, {self.day(row["updated_at"])}'
                        f'{", near in meaning" if row.get("by") == "meaning" else ""}</small><br>{snippet}</p>')
        return "\n".join(main)

    def all(self, kind, rows):
        nav = "".join(f'<a href="/all{"/" + k if k else ""}"{" aria-current=page" if k == kind else ""}>{label}</a>'
                      for k, label in {"": "All", **{k: KINDS[k] for k in LISTED}}.items())
        letters = {}
        for row in sorted(rows, key=lambda row: (row["title"].casefold(), row["id"])):
            first = row["title"].lstrip()[:1].upper()
            letters.setdefault(first if "A" <= first <= "Z" else "other", []).append(row)
        jump = "".join(f'<a href="#{letter}">{letter}</a>' for letter in sorted(letters))
        parts = "".join(f'<h2 id="{letter}">{letter}</h2>{self.rows(letters[letter])}' for letter in sorted(letters))
        return self.page("All pages", f'<h1>{KINDS.get(kind, "All pages")}</h1><nav class="links" aria-label="Kind">{nav}'
                         f'</nav><nav class="links letters" aria-label="First letter">{jump}</nav>{parts}')

    def tag(self, tag, rows):
        if not rows:
            raise Missing
        parts = [f"<h2>{KINDS[kind]}</h2>{self.rows(some)}" for kind in LISTED
                 if (some := sorted((row for row in rows if row["kind"] == kind), key=lambda row: row["title"].casefold()))]
        return self.page(f"{tag}, tag", f'<h1>Tag {e(tag)}</h1>{"".join(parts)}')

    # --- files

    def file_path(self, node):
        """Where a file record's bytes are, when they are on this host in a folder the settings name."""
        where = node["props"].get("location")
        if node["kind"] == "file" and isinstance(where, dict) and where.get("kind") == "path" \
                and where.get("host") == self.host and isinstance(where.get("path"), str):
            return where["path"]
        raise Missing

    def open_file(self, path):
        """The file at PATH, open, and its type. What counts is where the open
        file is, so a link that leads out of the folder, or is changed
        meanwhile, gets nobody further; the first look only keeps from
        opening what lies elsewhere."""
        def inside(where):
            return any(where.startswith(root + "/") for root in self.roots)
        try:
            if not inside(os.path.realpath(path)):
                raise Missing
            number = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except (OSError, ValueError):
            raise Missing from None
        if not stat.S_ISREG(os.fstat(number).st_mode) or not inside(os.readlink(f"/proc/self/fd/{number}")):
            os.close(number)
            raise Missing
        file = os.fdopen(number, "rb")
        start = file.read(1024)
        file.seek(0)
        return file, media_type(start)

    def file(self, path):
        file, kind = self.open_file(path)
        # What a browser should not try to show, it saves.
        headers = {} if kind else {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(os.path.basename(path), safe="")}
        return Answer(200, file, kind or "application/octet-stream", headers)

    def file_fields(self, node):
        props, where = node["props"], node["props"].get("location")
        rows = [("Name", e(props.get("filename"))), ("Type", e(props.get("mime")))]
        try:
            path = self.file_path(node)
            file, kind = self.open_file(path)
            with file:
                size = os.fstat(file.fileno()).st_size
        except Missing:
            if isinstance(where, dict) and where.get("kind") == "path":
                rows.append(("Kept", f'on {e(where.get("host"))}: <code>{e(where.get("path"))}</code>'))
            return rows
        address = f'/file/{node["id"]}'
        shown = {"image": f'<br><img src="{address}" alt="{e(node["title"])}">',
                 "video": f'<br><video src="{address}" controls preload="metadata"></video>',
                 "audio": f'<br><audio src="{address}" controls preload="metadata"></audio>'}.get((kind or "").split("/")[0], "")
        size = f"{size / 1e6:.1f} MB" if size >= 1e5 else f"{size / 1e3:.1f} kB"
        return [*rows, ("File", f'<a href="{address}">open</a>, {size}{shown}')]

    # --- the copy

    def policy(self, path):
        """The content policy of the answer at PATH, live or from the copy."""
        section, _, rest = path[1:].partition("/")
        if section == "raw":
            # Connection-Allowlist: Chromium's own way to refuse every connection, name lookups included.
            return {"Content-Security-Policy": RAW_POLICY, "Connection-Allowlist": "()"}
        if section == "file":
            return {"Content-Security-Policy": FILE_POLICY}
        frame = f"; frame-src WIKI/raw/{rest}" if section in ("r", "run") and UUID.fullmatch(rest) else ""
        return {"Content-Security-Policy": (PAGE_POLICY + frame).replace("WIKI", self.origin),
                "Cross-Origin-Opener-Policy": "same-origin"}

    @staticmethod
    def copied(path):
        """The file of the copy that holds the page at PATH: a name made from
        it, for a tag may be longer than a file's name can be."""
        return hashlib.sha256(unquote(path).encode()).hexdigest() + ".html"

    def copy_stands(self):
        """Whether the last copy will do: it is not old, and brain still
        shows every record a page of it names. That takes brain a few
        questions, and the copy at least one for each record."""
        try:
            index = json.loads((self.folder / "current" / "index.json").read_text())
        except (OSError, ValueError):
            return False
        shown = {row["id"] for row in self.brain.every(KINDS)}
        return 0 <= time.time() - index["at"] < self.copy_hours * 3600 \
            and shown.issuperset(index["named"])

    def write_copy(self):
        """Every page but the cards' in a new folder, which then takes the old one's place.
        Nothing is carried over, so a record that was hidden or removed is
        gone. brain failing midway leaves the old copy as it is. Returns how
        many records there are, and the ids of those whose page failed: they
        must not keep the others' old pages in place."""
        now = datetime.now(self.zone)
        self.notice = f"brain is not answering. This is the copy of {now.day} {now:%B %Y, %H:%M}."
        new = self.folder / str(time.time_ns())

        def keep(path, answer):
            (new / self.copied(path)).write_bytes(answer.body)

        try:
            new.mkdir(parents=True)
            began, self.named = time.time(), set()
            rows = self.brain.every(LISTED)
            index, files, failed = [], {}, []
            keep("/", self.start())
            keep("/all", self.all("", rows))
            for kind in LISTED:
                keep(f"/all/{kind}", self.all(kind, [row for row in rows if row["kind"] == kind]))
            for tag in {tag for row in rows for tag in row["tags"]}:
                keep(f"/tag/{quote(tag, safe='')}", self.tag(tag, [row for row in rows if tag in row["tags"]]))
            for row in rows:
                try:
                    node = self.brain.node(row["id"])
                    keep(href(node), self.record(node))
                    index.append({key: row[key] for key in ("id", "kind", "title", "number", "updated_at")})
                    if html_page(node):
                        keep(f'/raw/{node["id"]}', self.raw(node))
                        keep(f'/text/{node["id"]}', self.as_text(node))
                        if self.asks(node):
                            keep(f'/run/{node["id"]}', self.running(node))
                    if node["kind"] == "file":
                        files[node["id"]] = self.file_path(node)
                except Missing:
                    pass  # gone since it was listed, or a file that is elsewhere
                except (Down, OSError):
                    raise
                except Exception:  # noqa: BLE001 - reported by main
                    failed.append(row["id"])
            (new / "index.json").write_text(json.dumps({"at": began, "named": sorted(self.named), "notice": self.notice,
                                                        "rows": index, "files": files}))
            link_new = self.folder / "next"
            link_new.unlink(missing_ok=True)
            link_new.symlink_to(new.name)
            link_new.replace(self.folder / "current")
        except BaseException:
            shutil.rmtree(new, ignore_errors=True)
            raise
        finally:
            self.named = None
        for old in self.folder.iterdir():
            if old.is_dir() and not old.is_symlink() and old != new:
                shutil.rmtree(old, ignore_errors=True)
        return len(rows), failed

    def from_copy(self, path, query):
        """The page at PATH as the copy has it, while brain does not answer."""
        try:
            current = self.folder / "current"
            if path == "/search" or path.startswith("/file/"):
                index = json.loads((current / "index.json").read_text())
                if path != "/search":
                    return self.file(index["files"][path[6:]])
                words, kind = query.get("q", "").casefold().split(), query.get("kind")
                rows = [row for row in index["rows"] if words and all(word in row["title"].casefold() for word in words)
                        and (kind not in KINDS or kind == row["kind"])]
                notice = f'<p class="notice">{e(index["notice"])} The search finds titles only.</p>'
                return self.page("Search", notice + self.found(query.get("q", ""), rows[:50]), words=query.get("q", ""))
            return Answer(200, (current / self.copied(path)).read_bytes())
        except (OSError, KeyError, TypeError, ValueError, Missing):
            return self.page("brain is not answering", "<h1>brain is not answering</h1><p>This page is not in the copy "
                             "either. Try again in a while.</p>", status=503)


def media_type(start):
    """The type of a picture, sound or film that begins with the bytes START, by what they are; None for all else."""
    if start[4:8] == b"ftyp":
        return "image/avif" if start[8:12] in (b"avif", b"avis") else "audio/mp4" if start[8:11] == b"M4A" else "video/mp4"
    if start[:4] == b"RIFF":
        return {b"WEBP": "image/webp", b"WAVE": "audio/wav"}.get(start[8:12])
    if re.match(rb"(?:\xef\xbb\xbf)?\s*(?:<\?xml[^>]*>\s*)?(?:<!--(?:(?!-->).)*-->\s*)*(?:<!DOCTYPE svg[^>]*>\s*)?<svg[\s>]", start, re.DOTALL):
        return "image/svg+xml"
    for begins, kind in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"),
                         (b"\x1aE\xdf\xa3", "video/webm"), (b"OggS", "audio/ogg"), (b"fLaC", "audio/flac"),
                         (b"ID3", "audio/mpeg"), (b"\xff\xfb", "audio/mpeg"), (b"\xff\xf3", "audio/mpeg")):
        if start.startswith(begins):
            return kind
    return None


# --- the server


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "brain-wiki", ""
    timeout = 60
    reader = "-"

    def do_GET(self):
        self.close_connection = self.close_connection or "Content-Length" in self.headers or "Transfer-Encoding" in self.headers
        wiki, self.reader = self.server.wiki, "-"
        if self.server.secret is not None:
            given = self.headers.get("X-Wiki-Proxy-Secret", "")
            if not hmac.compare_digest(given.encode("latin-1", "replace"), self.server.secret.encode()):
                return self.plain(403, "This address is reached through the sign-in only.")
            # Only the proxy knows the secret, so the name is the one it signed in.
            self.reader = self.headers.get("X-Auth-Request-User", "-")
        if self.headers.get("Host") != urlsplit(wiki.origin).netloc:
            return self.plain(421, "Wrong host.")
        if self.command not in ("GET", "HEAD"):
            return self.plain(405, "This wiki is for reading.", {"Allow": "GET, HEAD"})
        try:
            url = urlsplit(self.path)
        except ValueError:
            return self.plain(400, "Not understood.")
        if not url.path.startswith("/"):
            return self.plain(400, "Not understood.")
        if url.path == "/wiki.css":
            return self.reply(Answer(200, self.server.style, "text/css; charset=utf-8"), wiki.policy("/"))
        if url.path.startswith("/raw/") and self.headers.get("Sec-Fetch-Dest") != "iframe":
            # By itself the page could lead its reader away, which the frame's holder forbids.
            return self.reply(Answer(303, b"", headers={"Location": "/r/" + url.path[5:]}), wiki.policy("/"))
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        try:
            try:
                answer = wiki.answer(url.path, query)
            except Down:
                answer = wiki.from_copy(url.path, query)
        except (Missing, Refused):
            answer = wiki.missing()
        except Exception as error:  # noqa: BLE001 - the reader gets an answer, the log where it failed, never the record
            where = traceback.extract_tb(error.__traceback__)[-1]
            self.log_message("%s at %s:%s", type(error).__name__, where.name, where.lineno)
            answer = wiki.page("Error", "<h1>This page could not be made</h1><p>The log says where it failed.</p>", status=500)
        # A page that is no HTML note never gets the frame's loose policy, whatever its address.
        loose = answer.status == 200 or not url.path.startswith(("/raw/", "/file/"))
        self.reply(answer, wiki.policy(url.path if loose else "/"))

    do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_GET

    def plain(self, status, words, headers=None):
        self.reply(Answer(status, words.encode(), "text/plain; charset=utf-8", headers or {}), self.server.wiki.policy("/"))

    def handle_expect_100(self):
        """No body is wanted, so nothing is said before the secret is seen."""
        self.close_connection = True
        return True

    def send_error(self, code, message=None, explain=None):
        """http.server's own refusals."""
        self.close_connection = True
        if code == 501:  # a method it does not know: the secret comes first here too
            return self.do_GET()
        self.reader = "-"
        self.plain(code, "Not understood.")

    def reply(self, answer, policy):
        body, status, headers = answer.body, answer.status, {**COMMON, **policy, **answer.headers}
        first, length = 0, len(body) if isinstance(body, bytes) else os.fstat(body.fileno()).st_size
        if not isinstance(body, bytes):
            headers["Accept-Ranges"] = "bytes"
            part = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", self.headers.get("Range", ""))
            if part and any(part.groups()):
                size = length
                first = int(part[1]) if part[1] else max(0, size - int(part[2]))
                last = min(size - 1, int(part[2])) if part[1] and part[2] else size - 1
                status, length = (206, last - first + 1) if first <= last else (416, 0)
                headers["Content-Range"] = f"bytes {first}-{last}/{size}" if length else f"bytes */{size}"
        try:
            self.send_response(status)
            self.send_header("Content-Type", answer.type)
            self.send_header("Content-Length", str(length))
            for key, value in headers.items():
                self.send_header(key, value)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD" and length:
                if isinstance(body, bytes):
                    self.wfile.write(body)
                else:
                    self.connection.settimeout(600)  # a film is read as it is watched
                    if self.connection.sendfile(body, first, length) < length:
                        self.close_connection = True  # it became shorter
                    self.connection.settimeout(self.timeout)
        except OSError:
            self.close_connection = True  # the reader went away
        finally:
            if not isinstance(body, bytes):
                body.close()

    def log_request(self, code="-", size="-"):
        # Who, what and how it went; never the words of a search.
        self.log_message("%s %s %s %s", self.reader, self.command or "-", getattr(self, "path", "-").partition("?")[0], code)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config):
        self.wiki = Wiki(config)
        # The setting must be there; null says in so many words that whoever reaches the port may read.
        secret = config["proxySecretFile"]
        self.secret = Path(secret).read_text().strip() if secret else None
        if self.secret == "":
            raise SystemExit("the proxy's secret is empty")
        self.style = Path(config.get("style") or Path(__file__).with_name("wiki.css")).read_bytes()
        super().__init__((config["listen"]["address"], config["listen"]["port"]), Handler)


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("serve", "copy"):
        raise SystemExit("usage: brain-wiki serve|copy CONFIG")
    config = json.loads(Path(sys.argv[2]).read_text())
    if sys.argv[1] == "serve":
        Server(config).serve_forever()
    os.umask(0o077)
    began = time.monotonic()
    wiki = Wiki(config)
    try:
        if wiki.copy_stands():
            return
        count, failed = wiki.write_copy()
    except Down:
        raise SystemExit("brain is not answering: the copy stays as it was") from None
    print(f"copied {count} records in {time.monotonic() - began:.0f} s at {datetime.now(timezone.utc):%H:%M} UTC")
    if failed:
        raise SystemExit(f"{len(failed)} of them have no page in the copy: {' '.join(failed)}")


if __name__ == "__main__":
    main()
