"""brain zotero-connector: the Zotero Connector's local protocol, saving into brain.

The browser extension talks to the Zotero desktop client on localhost:23119;
this answers in its place (the desktop client must not run). Each saved item
becomes a `reference` node whose props are its CSL-JSON item, keyed by a Better
BibTeX style citekey (auth + three title words + year), its DOI and its URL; an
item already held by its DOI or URL is not saved twice. Attachments are `file`
nodes attached to it (metadata only) and notes are notes it contains.

Only the extension may write: a request from a web page (an Origin that is not
a browser extension's) is refused, so a site cannot plant references."""

import html
import json
import re
import sys
import unicodedata
from http.server import BaseHTTPRequestHandler, HTTPServer

CSL_TYPES = {
    "journalArticle": "article-journal", "magazineArticle": "article-magazine",
    "newspaperArticle": "article-newspaper", "book": "book", "bookSection": "chapter",
    "conferencePaper": "paper-conference", "report": "report", "thesis": "thesis", "webpage": "webpage",
    "blogPost": "post-weblog", "forumPost": "post", "videoRecording": "motion_picture", "film": "motion_picture",
    "audioRecording": "song", "podcast": "song", "preprint": "article", "encyclopediaArticle": "entry-encyclopedia",
    "dictionaryEntry": "entry-dictionary", "document": "document", "presentation": "speech", "patent": "patent",
    "statute": "legislation", "case": "legal_case", "dataset": "dataset", "map": "map", "artwork": "graphic",
    "manuscript": "manuscript", "interview": "interview", "letter": "personal_communication",
    "computerProgram": "software", "tvBroadcast": "broadcast", "radioBroadcast": "broadcast",
}
ROLES = {"author": "author", "editor": "editor", "translator": "translator", "director": "director",
         "contributor": "contributor", "seriesEditor": "collection-editor", "bookAuthor": "container-author",
         "scriptwriter": "script-writer", "producer": "producer", "castMember": "performer",
         "performer": "performer", "composer": "composer", "interviewer": "interviewer",
         "recipient": "recipient", "reviewedAuthor": "reviewed-author", "guest": "guest",
         "podcaster": "author", "presenter": "author", "programmer": "author", "inventor": "author",
         "artist": "author", "cartographer": "author", "interviewee": "author", "wordsBy": "author"}
CONTAINERS = ("publicationTitle", "websiteTitle", "blogTitle", "forumTitle", "bookTitle", "proceedingsTitle",
              "encyclopediaTitle", "dictionaryTitle", "programTitle")
FIELDS = {"abstractNote": "abstract", "language": "language", "journalAbbreviation": "container-title-short",
          "volume": "volume", "issue": "issue", "pages": "page", "publisher": "publisher",
          "institution": "publisher", "university": "publisher", "studio": "publisher", "label": "publisher",
          "network": "publisher", "distributor": "publisher", "company": "publisher", "place": "publisher-place",
          "edition": "edition", "numPages": "number-of-pages", "series": "collection-title",
          "runningTime": "dimensions", "videoRecordingFormat": "medium", "audioRecordingFormat": "medium",
          "medium": "medium", "reportNumber": "number", "thesisType": "genre", "websiteType": "genre",
          "shortTitle": "title-short", "extra": "note", "DOI": "DOI", "ISBN": "ISBN", "ISSN": "ISSN", "url": "URL"}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                      "nov", "dec"], 1)}
STOPWORDS = {"a", "an", "the", "of", "on", "in", "at", "to", "for", "and", "or", "but", "by", "with", "from",
             "as", "into", "about", "is", "are", "be"}
EXTENSION_ORIGINS = ("chrome-extension://", "moz-extension://", "safari-web-extension://")


def date_parts(text):
    """CSL date-parts from what Zotero sends: ISO dates, 'March 22, 2022', '22 March 2022', or a year."""
    text = (text or "").strip()
    match = re.match(r"(\d{4})(?:[-/](\d{1,2})(?:[-/](\d{1,2}))?)?", text)
    if match:
        parts = [int(p) for p in match.groups() if p]
    else:
        named = (re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", text)
                 or re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?,?\s+(\d{4})", text))
        if named:
            groups = named.groups()
            month, day, year = (groups if groups[0].isalpha() else (groups[1], groups[0], groups[2]))
            parts = [int(year), MONTHS.get(month.lower()), int(day)]
            parts = parts if parts[1] else parts[:1]
        else:
            year = re.search(r"(?<!\d)(\d{4})(?!\d)", text)
            parts = [int(year.group(1))] if year else []
    if len(parts) > 1 and not 1 <= parts[1] <= 12:
        parts = parts[:1]
    if len(parts) > 2 and not 1 <= parts[2] <= 31:
        parts = parts[:2]
    return {"date-parts": [parts]} if parts else None


def name(creator):
    if creator.get("lastName"):
        return {"family": creator["lastName"], **({"given": creator["firstName"]} if creator.get("firstName") else {})}
    return {"literal": creator.get("name") or creator.get("firstName") or "?"}


def csl(item):
    """The CSL-JSON item for a Zotero item."""
    out = {"type": CSL_TYPES.get(item.get("itemType"), "document"), "title": item.get("title") or "Untitled"}
    for field, target in FIELDS.items():
        if item.get(field) and target not in out:
            out[target] = str(item[field])
    container = next((item[f] for f in CONTAINERS if item.get(f)), None)
    if container:
        out["container-title"] = container
    for field, target in (("date", "issued"), ("accessDate", "accessed")):
        parts = date_parts(item.get(field))
        if parts:
            out[target] = parts
    for creator in item.get("creators") or []:
        out.setdefault(ROLES.get(creator.get("creatorType"), "contributor"), []).append(name(creator))
    tags = [t.get("tag") if isinstance(t, dict) else str(t) for t in item.get("tags") or []]
    if [t for t in tags if t]:
        out["keyword"] = ", ".join(t for t in tags if t)
    return out


def fold(text):
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def citekey(item):
    """auth.lower + shorttitle(3,3) + year, as Better BibTeX makes them by default."""
    people = [p for role in ("author", "director", "editor", "contributor") for p in item.get(role, [])]
    auth = re.sub(r"[^a-z0-9]", "", fold(people[0].get("family") or people[0].get("literal", "")).lower()) \
        if people else ""
    words = [w for w in re.split(r"[^A-Za-z0-9]+", fold(item["title"])) if w and w.lower() not in STOPWORDS][:3]
    year = (item.get("issued") or {"date-parts": [[]]})["date-parts"][0][:1]
    return (auth + "".join(w[:1].upper() + w[1:] for w in words) + "".join(map(str, year))) or "untitled"


def note_text(note):
    body = note.get("note") if isinstance(note, dict) else str(note)
    return html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<(?:br|/p|/div|/li|/h\d)\s*/?>", "\n", body or ""))).strip()


class Saver:
    """Writes items into brain through CLIENT."""

    def __init__(self, client, error_type, tags):
        self.client, self.error_type, self.tags = client, error_type, list(tags)

    def find(self, scheme, value):
        try:
            return self.client.call("GET", "/v1/resolve", {"scheme": scheme, "value": value})["id"]
        except self.error_type as error:
            if "HTTP 404" in str(error):
                return None
            raise

    def held(self, item):
        """The reference already in brain for this DOI or URL, if any."""
        for scheme, value in (("doi", (item.get("DOI") or "").lower()), ("url", item.get("URL"))):
            if value:
                found = self.find(scheme, value)
                if found:
                    return found
        return None

    def save(self, item):
        """Save one Zotero item; returns (brain id, whether it was new)."""
        props = csl(item)
        found = self.held(props)
        if found:
            return found, False
        key = base = citekey(props)
        suffix = iter("abcdefghijklmnopqrstuvwxyz")
        while self.find("citekey", key):
            key = base + next(suffix)
        props["citation-key"] = key
        identifiers = [{"scheme": "citekey", "value": key}]
        if props.get("DOI"):
            identifiers.append({"scheme": "doi", "value": props["DOI"].lower()})
        if props.get("URL"):
            identifiers.append({"scheme": "url", "value": props["URL"]})
        rid = self.client.call("POST", "/v1/nodes", body={
            "kind": "reference", "title": props["title"], "body": props.get("abstract"), "tags": self.tags,
            "props": props, "identifiers": identifiers})["id"]
        for attachment in item.get("attachments") or []:
            self.client.call("POST", "/v1/nodes", body={
                "kind": "file", "title": attachment.get("title"), "tags": self.tags,
                "props": {k: v for k, v in (("mime", attachment.get("mimeType")), ("url", attachment.get("url")))
                          if v},
                "links": [{"type": "attached", "to": rid}]})
        for note in item.get("notes") or []:
            text = note_text(note)
            if text:
                self.client.call("POST", "/v1/nodes", body={
                    "kind": "note", "title": f"Note on {props['title']}"[:1000], "body": text, "tags": self.tags,
                    "links": [{"type": "contains", "from": rid}]})
        return rid, True


def handler(saver):
    class Connector(BaseHTTPRequestHandler):
        def origin_allowed(self):
            origin = self.headers.get("Origin")
            return origin is None or origin.startswith(EXTENSION_ORIGINS)

        def reply(self, code, data=None, headers=()):
            body = json.dumps(data if data is not None else {}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            for header in headers:
                self.send_header(*header)
            if self.headers.get("Origin") and self.origin_allowed():
                self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Zotero-Version, "
                                 "X-Zotero-Connector-API-Version")
            self.end_headers()
            self.wfile.write(body)

        def ping(self):
            self.reply(200, {"prefs": {"supportsAttachmentUpload": False, "automaticSnapshots": False}},
                       [("X-Zotero-Version", "7.0.0"), ("X-Zotero-Connector-API-Version", "3")])

        def do_OPTIONS(self):
            self.reply(200 if self.origin_allowed() else 403)

        def do_GET(self):
            if not self.origin_allowed():
                return self.reply(403, {"error": "only the browser extension may use this"})
            if self.path == "/connector/ping":
                return self.ping()
            self.reply(404, {"error": "not found"})

        def do_POST(self):
            if not self.origin_allowed():
                return self.reply(403, {"error": "only the browser extension may use this"})
            length = int(self.headers.get("Content-Length") or 0)
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self.reply(400, {"error": "invalid JSON"})
            try:
                if self.path == "/connector/ping":
                    return self.ping()
                if self.path == "/connector/saveItems":
                    saved = []
                    for item in data.get("items") or []:
                        rid, new = saver.save(item)
                        print(f"{'saved' if new else 'held'} {rid} {item.get('title', '?')[:80]}", file=sys.stderr)
                        saved.append({"id": rid, "title": item.get("title", "")})
                    return self.reply(201, {"items": saved})
                if self.path == "/connector/saveSnapshot":
                    uri = data.get("uri") or data.get("url")
                    if not uri:
                        return self.reply(400, {"error": "missing uri"})
                    rid, new = saver.save({"itemType": "webpage", "title": data.get("title") or uri, "url": uri})
                    print(f"{'saved' if new else 'held'} {rid} {uri[:80]}", file=sys.stderr)
                    return self.reply(201, {"items": [{"id": rid, "title": data.get("title", "")}]})
                if self.path == "/connector/getSelectedCollection":
                    return self.reply(200, {"id": "L1", "name": "brain", "libraryID": 1, "libraryEditable": True,
                                            "filesEditable": False, "tags": {},
                                            "targets": [{"id": "L1", "name": "brain", "level": 0,
                                                         "filesEditable": False}]})
                if self.path == "/connector/getTranslatorCode":
                    # Not found: the extension fetches translators from repo.zotero.org instead.
                    return self.reply(404)
                # sessionProgress, delaySync, saveSingleFile (files are not kept) and the rest.
                return self.reply(200)
            except saver.error_type as error:
                print(f"brain zotero-connector: {self.path}: {error}", file=sys.stderr)
                return self.reply(500, {"error": str(error)})

        def log_message(self, format, *args):
            pass

    return Connector


def run(client, error_type, address, port, tags):
    server = HTTPServer((address, port), handler(Saver(client, error_type, tags)))
    print(f"brain zotero-connector: listening on {address}:{port}", file=sys.stderr)
    server.serve_forever()
