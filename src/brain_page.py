"""An HTML page kept as a note: what of it is read as text, what it links to,
and what it needs that it will not find where brain's readers show it.

The service parses a page once, when it is written, and the command line
shows one in a browser. Everything here runs in linear time, since the page may be hostile and as large as LIMIT.
"""

import hashlib
import html as markup
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

# The largest page, in bytes of UTF-8.
LIMIT = 10 * 1024 * 1024
# The most readable text kept of one page. Every version of a note holds its text.
TEXT_LIMIT = 500_000
TITLE_LIMIT = 1000
# The most tags and pieces of text in one page. A real page of LIMIT bytes has
# far fewer; one made of them would keep the service busy for a minute.
PIECES_LIMIT = 1_000_000
# Less text than this in a page with scripts: the scripts write what it shows.
LITTLE_TEXT = 200

# What a page says of itself for a search: claude.ai's pages carry their own.
DESCRIPTIONS = {"description", "claude:search"}
UNREAD = {"script", "style", "template", "noscript", "iframe", "noembed", "noframes"}
PARAGRAPHS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "dl", "table", "pre", "blockquote", "section",
              "article", "header", "footer", "main", "nav", "aside", "figure", "form", "fieldset", "details", "hr", "svg"}
LINES = {"div", "li", "tr", "dt", "dd", "br", "option", "figcaption", "summary", "caption", "label", "button",
         "text", "title", "desc", "legend", "textarea"}
RESOURCES = {"script": "src", "img": "src", "iframe": "src", "video": "src", "audio": "src", "source": "src",
             "embed": "src", "track": "src", "object": "data", "image": "href"}
# A web address in a style sheet, or one a script imports.
CSS_ADDRESS = re.compile(r"(?:url\(|@import)\s*[\"']?(https?://[^\s\"')]+)", re.IGNORECASE)
JS_ADDRESS = re.compile(r"\b(?:from|import)[ \t\n]{0,20}\(?[ \t\n]{0,20}[\"'](https?://[^\s\"']+)")
MAP_ADDRESS = re.compile(r"\"(https?://[^\s\"]+)\"")
WEB = re.compile(r"(?:https?:)?//", re.IGNORECASE)
SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:", re.IGNORECASE)

# Functions only one provider's own viewer gives a page, and what a browser
# keeps from a page in an opaque origin without network access.
NEEDS = (
    (re.compile(r"\bwindow\s*(?:\?\.|\.)\s*claude\b|\bclaude\s*(?:\?\.|\.)\s*(?:use|complete|hot)\b"),
     "uses claude.ai's own functions (window.claude): that part works only on claude.ai"),
    (re.compile(r"\bwindow\s*(?:\?\.|\.)\s*storage\b"),
     "keeps data with claude.ai's window.storage: elsewhere it has none of it and saves nothing"),
    (re.compile(r"\bwindow\s*(?:\?\.|\.)\s*openai\b"),
     "uses ChatGPT's own functions (window.openai): that part works only in ChatGPT"),
    (re.compile(r"\b__(?:firebase_config|app_id|initial_auth_token)\b"),
     "uses the database Gemini gives its pages (__firebase_config): that part works only in Gemini"),
    (re.compile(r"\b(?:localStorage|sessionStorage|indexedDB)\b|\bdocument\s*\.\s*cookie\b"),
     "uses the browser's storage, which a sandboxed page does not have"),
    (re.compile(r"\bfetch\s*\(|\b(?:XMLHttpRequest|WebSocket|EventSource)\b"),
     "makes requests of its own: a sandboxed page has no network"),
)


# What a page may do where brain opens it: run its own scripts and styles and
# show pictures it carries. Its origin is opaque (no allow-same-origin), so it
# reaches no cookie, storage or file; every request is refused; it cannot leave its
# frame, open a window or move the page around it. The frame takes the policy
# of the document that holds it, before anything in the page is read.
SANDBOX = "allow-scripts allow-forms allow-modals allow-pointer-lock"
POLICY = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:;"
          " media-src data: blob:; font-src data:; connect-src 'none'; frame-src 'none'; form-action 'none';"
          " base-uri 'none'")
# A link to a place in the page itself. In a srcdoc frame the browser takes it
# for a link to another document: it does nothing, or breaks the page.
PLACES = """<script>addEventListener("click", event => {
  const link = !event.defaultPrevented && event.target.closest?.('a[href^="#"]');
  if (!link) return;
  event.preventDefault();
  const name = decodeURIComponent(link.getAttribute("href").slice(1));
  const place = document.getElementById(name) ?? document.getElementsByName(name)[0];
  if (place) place.scrollIntoView(); else if (!name || name === "top") scrollTo(0, 0);
})</script>"""


def sandboxed(html, title):
    """A document that shows the page HTML and lets it do no more than SANDBOX and POLICY say."""
    return (f'<!doctype html>\n<html><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{markup.escape(POLICY)}">'
            f'<meta name="referrer" content="no-referrer"><title>{markup.escape(title)}</title>'
            "<style>html, body, iframe { margin: 0; border: 0; width: 100%; height: 100%; display: block }</style></head>"
            f'<body><iframe sandbox="{SANDBOX}" srcdoc="{markup.escape(PLACES + html)}"></iframe></body></html>\n')


class NotAPage(ValueError):
    """The text is not an HTML page; the message says why."""


class Page(HTMLParser):
    """A page as brain reads it: `html` as it was given, its `sha256` and
    `size` in bytes, its `title`, the readable `text` (title, descriptions,
    then what the page says, headings, lists and links as Markdown writes
    them), the targets of its `links`, and `warnings` for whoever writes it."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        data = html.encode()
        if len(data) > LIMIT:
            raise NotAPage(f"a page is at most {LIMIT} bytes, and this one is {len(data)}")
        self.html, self.size, self.sha256 = html, len(data), hashlib.sha256(data).hexdigest()
        self.links, self.title, self._described = set(), "", {}
        self._out, self._end, self._anchors = [], "\n", []
        self._unread, self._pre, self._svg, self._title = [], 0, 0, None
        self._code, self._scripted, self._hosts, self._files, self._elements = [], False, set(), set(), False
        self._map = False
        self._pieces = 0
        self.feed(html)
        self.close()
        if not self._elements or not html.lstrip("﻿ \t\r\n\f").startswith("<"):
            raise NotAPage("this is not an HTML page: it does not start with a tag")
        self._finish_title()
        said = "\n".join(line.rstrip() for line in "".join(self._out).split("\n"))
        said = re.sub(r"\n{3,}", "\n\n", said).strip("\n")
        text = "\n\n".join(part for part in (self.title, *dict.fromkeys(self._described.values()), said) if part)
        self.text = text[:TEXT_LIMIT]
        self.warnings = self._warn(len(said), len(text) > TEXT_LIMIT)
        del self._out, self._code

    # --- text

    def _say(self, text):
        """Add text, with no space at the start of a line or after another."""
        if self._end in " \n" and not self._pre:
            text = text.lstrip(" ")
        if text:
            self._out.append(text)
            self._end = text[-1]

    def _break(self, tag):
        if tag in PARAGRAPHS:
            self._out.append("\n\n")
        elif tag in LINES:
            self._out.append("\n")
        else:
            return
        self._end = "\n"

    def _count(self):
        self._pieces += 1
        if self._pieces > PIECES_LIMIT:
            raise NotAPage(f"a page has at most {PIECES_LIMIT} tags and pieces of text")

    def handle_starttag(self, tag, attrs):
        self._count()
        self._elements = True
        attrs = {name: value or "" for name, value in reversed(attrs)}
        self._scripted = self._scripted or tag == "script"
        self._address(tag, attrs)
        if tag in UNREAD:
            self._unread.append(tag)
            self._map = tag == "script" and attrs.get("type", "").strip().lower() == "importmap"
        if self._unread:
            return
        if tag == "svg":
            self._svg += 1
        elif tag == "title" and not self._svg:
            self._finish_title()
            if not self.title:
                self._title = []
            return
        elif tag == "meta":
            name, said = attrs.get("name", "").lower(), " ".join(attrs.get("content", "").split())
            if name in DESCRIPTIONS and said:
                self._described.setdefault(name, said)
            return
        if tag in ("a", "area", "link"):
            self._link(tag, attrs)
        self._break(tag)
        if tag == "pre":
            self._pre += 1
        elif tag == "li":
            self._say("- ")
        elif len(tag) == 2 and tag[0] == "h" and tag[1] in "123456":
            self._say("#" * int(tag[1]) + " ")
        elif tag in ("td", "th") and self._end != "\n":
            self._say(" | ")
        elif tag == "img" and attrs.get("alt"):
            self._say(" ".join(attrs["alt"].split()))

    def handle_startendtag(self, tag, attrs):
        """`<x/>` ends itself in a drawing only: elsewhere a browser takes it
        for `<x>`, and what follows `<script/>` for the script."""
        drawn = self._svg or tag == "svg"
        self.handle_starttag(tag, attrs)
        if drawn:
            self.handle_endtag(tag)
        elif tag in self.CDATA_CONTENT_ELEMENTS or tag in self.RCDATA_CONTENT_ELEMENTS:
            self.set_cdata_mode(tag, escapable=tag in self.RCDATA_CONTENT_ELEMENTS)

    def handle_endtag(self, tag):
        if tag in UNREAD:
            # An end tag closes what was opened after its element as well.
            if tag in self._unread[-1:]:
                self._unread.pop()
            return
        if self._unread:
            return
        if tag == "svg":
            self._svg = max(0, self._svg - 1)
        elif tag == "title" and self._title is not None:
            self._finish_title()
            return
        elif tag == "a" and self._anchors:
            target = self._anchors.pop()
            if target:
                self._say(f"]({target})")
        elif tag == "pre":
            self._pre = max(0, self._pre - 1)
        if tag != "br":
            self._break(tag)

    def handle_data(self, data):
        self._count()
        if self._unread:
            if self._unread[-1] in ("script", "style"):
                self._code.append(("map" if self._map else self._unread[-1], data))
        elif self._title is not None:
            self._title.append(data)
        else:
            self._say(data if self._pre else re.sub(r"\s+", " ", data))

    def _finish_title(self):
        if self._title is not None:
            self.title = " ".join("".join(self._title).split())[:TITLE_LIMIT]
            self._title = None

    # --- links and what the page loads

    def _link(self, tag, attrs):
        target = attrs.get("href", attrs.get("xlink:href", "")).strip()
        shown = bool(SCHEME.match(target)) and len(target) <= 2048 and not re.search(r"\s", target)
        if shown and target.partition(":")[0].lower() in ("javascript", "data", "blob", "vbscript"):
            shown = False
        if shown and not target.lower().startswith(("http:", "https:", "mailto:", "ftp:")):
            target = unquote(target)
            self.links.add(target)
        if tag == "a":
            self._anchors.append(target if shown else None)
            if shown:
                self._say("[")

    def _address(self, tag, attrs):
        if tag == "link" and {*attrs.get("rel", "").lower().split()} & {"stylesheet", "icon", "modulepreload", "preload"}:
            address = attrs.get("href", "")
        elif tag in RESOURCES:
            address = attrs.get(RESOURCES[tag], "")
        else:
            return
        address = address.strip()
        if WEB.match(address):
            self._host(address)
        elif address and not SCHEME.match(address) and not address.startswith("#"):
            self._files.add(address[:80])

    def _host(self, address):
        try:
            host = urlsplit(address).hostname
        except ValueError:
            return
        if host:
            self._hosts.add(host[:80])

    def _warn(self, said, cut):
        script = "".join(text for tag, text in self._code if tag == "script")
        style = "".join(text for tag, text in self._code if tag == "style")
        named = "".join(text for tag, text in self._code if tag == "map")
        for address in [*CSS_ADDRESS.findall(style), *JS_ADDRESS.findall(script), *MAP_ADDRESS.findall(named)]:
            self._host(address)
        warnings = [message for pattern, message in NEEDS if pattern.search(script)]
        if self._hosts:
            warnings.append(f"loads files from {some(self._hosts)}: without network access they are missing")
        if self._files:
            warnings.append(f"loads files beside it ({some(self._files)}): brain keeps the page alone")
        if self._scripted and said < LITTLE_TEXT:
            warnings.append("has little text of its own, its scripts write it: search finds the page by its "
                            "title, description and that text only")
        if cut:
            warnings.append(f"has more text than the {TEXT_LIMIT} characters brain reads of a page")
        return warnings


def some(names, most=5):
    names = sorted(names)
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")
