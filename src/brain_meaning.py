"""Search by meaning: which text of a record is embedded and in what parts, the
local model that turns text into vectors, and the worker that keeps the table
`embedding` (migrations/017-embeddings.sql) in step with the records.

The model is llama-server on a Unix socket (nix/server.nix), so no text leaves
the host. Nothing else in brain waits for it: writes never touch it, and a
search without it goes by words alone.
"""

import http.client
import json
import math
import re
import socket
import sys
import threading
import time

import psycopg

# The model nix/server.nix runs, and the edition of the text it is given: raise
# the number when searchable_text, parts or the templates change what a record
# reads as. Vectors under another name are dropped and made again.
MODEL = "embeddinggemma-2-q8:1"
# The model puts what matters most first: its card allows cutting to 512, 256 or 128.
DIMENSIONS = 256
QUERY = "task: search result | query: {}"
DOCUMENT = "title: {} | text: {}"
# Records below this similarity to a query are taken as unrelated. It goes
# with the model: this one finds half of all records above 0.59 to any query
# (docs/schema.md has the numbers). Measure it again for another model.
FLOOR = 0.62

# Raw logs are not embedded, as search leaves them out unless asked.
NOT_EMBEDDED = ("message", "line", "block")
# How much of a record's text is embedded, as much as the word search reads
# (migrations/001-initial.sql), and how long a part of it is, in characters.
TEXT_LIMIT = 100_000
PART = 1200

QUERY_SECONDS = 5  # how long a search waits for the model
WORK_SECONDS = 60  # how long the worker does
BREAK_SECONDS = 15  # how long searches leave a model alone that did not answer
POLL_SECONDS = 15  # how often the worker looks for new and changed records
POSTPONE_SECONDS = 600  # when it tries a record again that the model broke off on


def searchable_text(node):
    """(title, text): what a record says, as plain text, for a search by
    meaning. Every kind and format that keeps text elsewhere than in the title
    and the body is read here and nowhere else."""
    text, props = node["body"] or "", node["props"]
    held = {"flashcard": ("front", "back"), "reference": ("abstract",)}.get(node["kind"], ())
    more = [props[key] for key in held if isinstance(props.get(key), str) and props[key] not in text]
    return (node["title"] or "").strip(), "\n\n".join(filter(None, [text, *more])).strip()


def pieces(text, size):
    """TEXT cut into pieces of at most SIZE characters: at blank lines, and
    inside a longer paragraph at the end of a line, sentence or word."""
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        while len(paragraph) > size:
            head = paragraph[:size]
            cut = max(head.rfind("\n"), *(head.rfind(end) + 1 for end in (". ", "? ", "! ")))
            if cut < size // 2:
                cut = head.rfind(" ")
            if cut < size // 2:
                cut = size
            yield paragraph[:cut].strip()
            paragraph = paragraph[cut:].strip()
        if paragraph:
            yield paragraph


def parts(text):
    """A record's text in parts, so that a passage deep in a long note is found:
    whole paragraphs up to PART characters. A heading starts a new part once
    the one before it is a third full, to stay with what it heads."""
    out, part = [], ""
    for piece in pieces(text[:TEXT_LIMIT], PART):
        if part and (len(part) + len(piece) + 2 > PART or piece.startswith("#") and len(part) > PART // 3):
            out.append(part)
            part = ""
        part = f"{part}\n\n{piece}" if part else piece
    return [*out, part] if part else out


def documents(node):
    """What the model is given for a record, one text for each part; a record
    that is only a title is one part, and one that says nothing has none."""
    title, text = searchable_text(node)
    if not title and not text:
        return []
    return [DOCUMENT.format(title or "none", part) for part in parts(text) or [title]]


def passage(node, part):
    """The start of the part of a record a search found it by, on one line."""
    found = parts(searchable_text(node)[1])
    if part < len(found):
        line = " ".join(found[part].split())
        return line if len(line) <= 240 else line[:240].rsplit(" ", 1)[0] + " …"


class Unavailable(Exception):
    """The model does not answer."""


class Broken(Unavailable):
    """The model was there and broke off, took too long or said nothing that can be read: perhaps over this text."""


class Refused(Exception):
    """The model answered that it does not take this text."""


class Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.host)


class Model:
    def __init__(self, path):
        self.path = path
        self.broken_until = 0

    def embed(self, texts, seconds):
        """The vector of each text, of length 1, as the database reads one."""
        connection = Connection(self.path, timeout=seconds)
        try:
            connection.connect()
        except OSError as error:
            raise Unavailable(type(error).__name__) from None
        try:
            connection.request("POST", "/v1/embeddings", json.dumps({"input": texts}).encode(),
                               {"Content-Type": "application/json", "Host": "model"})
            response = connection.getresponse()
            answer = response.read()
        except (OSError, http.client.HTTPException) as error:
            raise Broken(type(error).__name__) from None
        finally:
            connection.close()
        if response.status in (400, 413, 500):
            # llama-server says 500 to a text longer than its batch.
            raise Refused(f"status {response.status}")
        if response.status != 200:
            raise Unavailable(f"status {response.status}")  # 503 while it loads
        try:
            rows = sorted(json.loads(answer)["data"], key=lambda row: row["index"])
            vectors = [literal(row["embedding"]) for row in rows]
        except (ValueError, TypeError, KeyError, OverflowError):
            raise Broken("an answer that cannot be read") from None
        if len(vectors) != len(texts):
            raise Broken("an answer of the wrong length")
        return vectors

    def query(self, words):
        """A query's vector. A model that did not answer is left alone for a
        while, so that a hanging one does not slow down every search."""
        if time.monotonic() < self.broken_until:
            raise Unavailable("it did not answer a moment ago")
        try:
            return self.embed([QUERY.format(words[:PART])], QUERY_SECONDS)[0]
        except Refused as error:
            raise Unavailable(str(error)) from None
        except Unavailable:
            self.broken_until = time.monotonic() + BREAK_SECONDS
            raise


def literal(vector):
    vector = vector[:DIMENSIONS]
    length = math.sqrt(sum(x * x for x in vector))
    if len(vector) != DIMENSIONS or not 0 < length < math.inf:
        raise ValueError("not a vector of this model")
    return "[" + ",".join(f"{x / length:.6g}" for x in vector) + "]"


class Worker(threading.Thread):
    """Embeds the records that have no vectors: new ones, those the database
    dropped the vectors of because their text changed, and at first all. The
    last written come first, so what is new is soon found while the rest waits.
    The model takes texts in turn, and a search has to wait for those before
    it: so the worker sends one part at a time, and after each it rests as long
    as that took. All it knows is in the database, so it may stop anywhere."""

    def __init__(self, model, transaction):
        """TRANSACTION gives a cursor that sees and writes every record."""
        super().__init__(name="brain-meaning", daemon=True)
        self.model, self.transaction = model, transaction
        self.stopped = threading.Event()
        self.postponed = {}
        self.trouble = None

    def stop(self):
        self.stopped.set()
        self.join()

    def say(self, text):
        print(f"meaning: {text}", file=sys.stderr, flush=True)

    def run(self):
        done, prepared = 0, False
        while not self.stopped.is_set():
            try:
                if not prepared:
                    self.drop_others()
                    prepared = True
                dealt = self.step()
                if self.trouble:
                    self.say("the model answers again")
                    self.trouble = None
            except (Unavailable, psycopg.Error) as error:
                # Once for each kind of trouble. A database message may quote a record.
                trouble = f"model: {error}" if isinstance(error, Unavailable) else f"database: {type(error).__name__}"
                if trouble != self.trouble:
                    self.say(f"waiting, {trouble}")
                    self.trouble = trouble
                dealt = False
            done += dealt
            if not dealt:
                if done:
                    self.say(f"embedded {done} records, none waiting")
                    done = 0
                self.stopped.wait(POLL_SECONDS)

    def drop_others(self):
        with self.transaction() as cur:
            cur.execute("DELETE FROM embedding WHERE model <> %s", (MODEL,))

    def step(self):
        """Embed the record written last of those that wait; whether there was one."""
        now = time.monotonic()
        self.postponed = {nid: until for nid, until in self.postponed.items() if until > now}
        with self.transaction() as cur:
            cur.execute(
                "SELECT n.id, n.kind, n.title, n.body, n.props, n.revision FROM node n"
                " WHERE n.deleted_at IS NULL AND n.kind <> ALL (%s) AND n.id <> ALL (%s::uuid[])"
                " AND NOT EXISTS (SELECT FROM embedding e WHERE e.node_id = n.id AND e.model = %s)"
                " ORDER BY n.updated_at DESC, n.id LIMIT 1",
                (list(NOT_EMBEDDED), list(self.postponed), MODEL))
            row = cur.fetchone()
        if row is None:
            return False
        vectors = []
        try:
            for text in documents(row):
                began = time.monotonic()
                vectors.append(self.vector(text))
                self.stopped.wait(time.monotonic() - began)
                if self.stopped.is_set():
                    return False
        except Broken:
            # This record may be what broke it: the others go first next time.
            self.postponed[row["id"]] = time.monotonic() + POSTPONE_SECONDS
            raise
        if not self.store(row, vectors):
            # One that is changed again and again must not hold up the others:
            # they have as long as this took.
            ended = time.monotonic()
            self.postponed[row["id"]] = ended + (ended - now)
        return True

    def vector(self, text):
        """The vector of TEXT, or of as much of it as the model takes: a part in
        a rare script can be more tokens than fit. None when it takes nothing of it."""
        while True:
            try:
                return self.model.embed([text], WORK_SECONDS)[0]
            except Refused:
                if len(text) <= 100:
                    break
                text = text[:len(text) // 2]
        try:
            self.model.embed(["text"], WORK_SECONDS)
        except Refused as error:
            raise Unavailable(f"it refuses everything, {error}") from None
        return None

    def store(self, row, vectors):
        """Whether the record still said what the vectors were made from."""
        with self.transaction() as cur:
            # The lock keeps the text as it was read until the vectors are in;
            # a change that waits for it then drops them (migration 017).
            cur.execute("SELECT FROM node WHERE id = %s AND revision = %s AND deleted_at IS NULL FOR SHARE",
                        (row["id"], row["revision"]))
            if cur.fetchone() is None:
                return False
            # A record that says nothing gets one empty row, to be asked about no more.
            cur.executemany(
                "INSERT INTO embedding (node_id, model, part, vec) VALUES (%s, %s, %s, %s::vector)",
                [(row["id"], MODEL, part, vector) for part, vector in enumerate(vectors or [None])])
        return True
