"""brain's search language, after notmuch's.

  words "a phrase" -word   full text, as a web search reads it
  tag:x                    records that carry the tag x
  kind:task                records of that kind
  task:20261201-151207     one task by ID (or by its old numeric alias)
  a b, a and b             both
  a or b                   either
  not a                    all but
  ( ... )                  grouping
  *                        everything

`and` binds tighter than `or`. Words next to each other are one full-text
search, so they are stemmed and ranked together. A word with a colon that is
not one of the prefixes above (e.g. 10:30) is a word like any other.

parse() turns a query into a WHERE clause over `node n`. A pure function,
shared by search, the task list and retagging, so all three match the same
records.
"""

import re
import unicodedata

PREFIXES = ("tag", "kind", "task")
OPERATORS = ("and", "or", "not")
TOKEN = re.compile(r'\s*(\(|\)|-?"[^"]*"|[^\s()]+)')
# What a full-text leaf asks: a search of only stop words ("the") matches
# everything rather than nothing.
TEXT = ("(numnode(websearch_to_tsquery('english', %s)) = 0"
        " OR n.search @@ websearch_to_tsquery('english', %s))")


def fold(tag):
    """A tag as it is stored: case does not count, and neither does how a
    letter was typed (a full-width ｐ is p; é is one letter, or e and an
    accent), so that a tag cannot look like one that hides a record and not
    be it."""
    return unicodedata.normalize("NFKC", tag).lower()


def as_tag(word):
    """A tag from a word written under other rules (an Org tag, a category of
    a task app): what a tag cannot hold becomes _, and what does not show is
    dropped. '' when nothing is left."""
    shown = "".join(c for c in fold(word) if c.isprintable() or c.isspace())
    return re.sub(r'[\s"(),:]+', "_", shown).lstrip("+-.")[:64]


class Invalid(ValueError):
    """A query that cannot be read; the message says why."""


def prefixed(token):
    prefix, colon, value = token.partition(":")
    return bool(colon and value and prefix.lower() in PREFIXES)


def operator(token):
    return token.lower() if token is not None and token.lower() in OPERATORS else None


def tokens(text):
    out = []
    for token in TOKEN.findall(text):
        # -tag:x reads as not tag:x, as -word does in the full text.
        out += ["not", token[1:]] if token.startswith("-") and prefixed(token[1:]) else [token]
    return out


class Parser:
    """Each method reads one part of the query and returns its clause and the
    words to rank and quote results by: those not under a `not`."""

    def __init__(self, text):
        self.tokens = tokens(text)
        self.at = 0
        self.params = []
        self.kinds = False

    def peek(self):
        return self.tokens[self.at] if self.at < len(self.tokens) else None

    def ends(self):
        """Whether nothing that could be searched for comes next."""
        return self.peek() in (None, ")") or operator(self.peek()) in ("and", "or")

    def text(self, words):
        self.params += [words, words]
        return TEXT

    def either(self):
        clauses, ranked = [], []
        while True:
            clause, words = self.both()
            clauses.append(clause)
            ranked.append(words)
            if operator(self.peek()) != "or":
                break
            self.at += 1
        if len(clauses) == 1:
            return clauses[0], ranked[0]
        return "(" + " OR ".join(clauses) + ")", " or ".join(w for w in ranked if w)

    def both(self):
        clauses, ranked, run = [], [], []

        def flush():
            if run:
                clauses.append(self.text(" ".join(run)))
                ranked.append(" ".join(run))
                run.clear()

        while self.peek() not in (None, ")") and operator(self.peek()) != "or":
            token = self.peek()
            if operator(token) == "and":
                self.at += 1
                if self.ends() or not clauses and not run:
                    raise Invalid("`and` needs something on both sides")
            elif token in ("(", "*") or operator(token) == "not" or prefixed(token):
                flush()
                clause, words = self.one()
                clauses.append(clause)
                ranked.append(words)
            else:
                self.at += 1
                run.append(token)
        flush()
        if not clauses:
            if not self.tokens:
                raise Invalid("the query is empty: give words, tag:x, kind:x, task:ID or * for everything")
            before = self.tokens[self.at - 1] if self.at else None
            raise Invalid("( ) holds nothing" if before == "(" else "`or` needs something on both sides")
        if len(clauses) == 1:
            return clauses[0], ranked[0]
        return "(" + " AND ".join(clauses) + ")", " ".join(w for w in ranked if w)

    def one(self):
        token = self.peek()
        self.at += 1
        if operator(token) == "not":
            if self.ends():
                raise Invalid("`not` needs something after it")
            following = self.peek()
            if following in ("(", "*") or operator(following) == "not" or prefixed(following):
                clause, _ = self.one()
            else:
                # One word or phrase: `not a b` is (not a) and b.
                self.at += 1
                clause = self.text(following)
            return f"(NOT {clause})", ""
        if token == "(":
            clause, words = self.either()
            if self.peek() != ")":
                raise Invalid("a ( is left open")
            self.at += 1
            return clause, words
        if token == "*":
            return "true", ""
        prefix, _, value = token.partition(":")
        if prefix.lower() == "tag":
            self.params.append([fold(value)])
            return "n.tags @> %s::text[]", ""
        if prefix.lower() == "task":
            self.params.append(value)
            return ("(n.kind = 'task' AND EXISTS (SELECT FROM identifier i"
                    " WHERE i.scheme = 'task' AND i.value = %s AND i.node_id = n.id))", "")
        self.kinds = True
        self.params.append(value.lower())
        return "n.kind = %s", ""


def parse(text):
    """(clause, params, words, kinds): a WHERE clause over `node n` with its
    parameters; the words to rank and quote results by, '' when the query has
    none; and whether it names a kind."""
    parser = Parser(text or "")
    clause, words = parser.either()
    if parser.peek() is not None:
        raise Invalid("a ) has no ( before it")
    return clause, parser.params, words, parser.kinds
