"""brain's search language, after notmuch's.

  words "a phrase" -word   full text, as a web search reads it
  tag:x                    records that carry the tag x
  kind:task                records of that kind
  task:20261201-151207      one task by ID (or by its old numeric alias)
  link:cited_by            records with a link that reads so from their side (brain kinds lists them)
  date:YYYY-MM-DD          UTC occurrence day (or YYYY-MM-DD..YYYY-MM-DD, inclusive)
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
records. parse_meaning() reads the same query for a search by meaning, which
has the loose words rank and keeps all else exact. For search alone, prose()
reads plain words that are no query.
"""

import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone

PREFIXES = ("tag", "kind", "task", "date", "link")
OPERATORS = ("and", "or", "not")
HELPING = set("am is are was were be been do does did has have had can could may might must shall should will would".split())
TOKEN = re.compile(r'\(|\)|-(?=\()|-?"[^"]*"'
                   r'|(?!-?(?i:' + "|".join(sorted(PREFIXES)) + r'):)-?[^\s()"-][^\s()"]*:(?="[^"]+")|[^\s()]+')
PHRASE = re.compile(r'-?"[^"]*"')
# The quotation marks a phone or a word processor puts for ".
QUOTES = str.maketrans("“”„‟", '""""')
QUERY_CHARS = 4000
NESTED = 50  # brackets and `not`s inside one another
# What a full-text leaf asks: a search of only stop words ("the") matches
# everything rather than nothing.
TEXT = ("(numnode(websearch_to_tsquery('english', %s)) = 0"
        " OR n.search @@ websearch_to_tsquery('english', %s))")
# What excludes it: a word that full text passes over excludes nothing.
NOT_TEXT = ("(numnode(websearch_to_tsquery('english', %s)) = 0"
            " OR NOT n.search @@ websearch_to_tsquery('english', %s))")
NEGATED = {TEXT: NOT_TEXT, NOT_TEXT: TEXT}
# As one side of an `or`, words that say nothing add nothing.
IN_EITHER = {TEXT: ("(numnode(websearch_to_tsquery('english', %s)) > 0"
                    " AND n.search @@ websearch_to_tsquery('english', %s))"),
             NOT_TEXT: ("(numnode(websearch_to_tsquery('english', %s)) > 0"
                        " AND NOT n.search @@ websearch_to_tsquery('english', %s))")}


def fold(tag):
    """A tag as it is stored: case does not count, and neither does how a
    letter was typed (a full-width ｐ is p; é is one letter, or e and an
    accent), so that a tag cannot look like one that hides a record and not
    be it. Lower case can take a letter apart again, hence twice."""
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", tag).lower())


def as_tag(word):
    """A tag from a word written under other rules (an Org tag, a category of
    a task app): what a tag cannot hold becomes _, and what does not show is
    dropped. '' when nothing is left."""
    shown = "".join(c for c in fold(word) if c.isprintable() or c.isspace())
    return re.sub(r'[\s"(),:]+', "_", shown).lstrip("+-.")[:64]


class Invalid(ValueError):
    """A query that cannot be read; the message says why."""


_CLOCK = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
_INSTANT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T" + _CLOCK + r":[0-5][0-9](?:\.[0-9]{1,6})?(?:Z|[+-]" + _CLOCK + ")")


def instant(value) -> datetime:
    """A representable instant, never a wall time interpreted in the server's zone."""
    if isinstance(value, str) and _INSTANT.fullmatch(value):
        try:
            return datetime.fromisoformat(value).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    raise Invalid("expected YYYY-MM-DDTHH:MM:SS[.fraction] with Z or ±HH:MM, representable in UTC")


def calendar_day(value) -> date:
    """Read an ASCII YYYY-MM-DD Gregorian date, without accepting ISO week dates or compact dates."""
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise Invalid("expected a real calendar date in YYYY-MM-DD form")


def occurrence_bounds(value):
    first, dots, last = value.partition("..")
    start = calendar_day(first)
    end = calendar_day(last) if dots else start
    if end < start:
        raise Invalid("date range ends before it starts")
    if end == date.max:
        raise Invalid("date range extends past the last calendar date")
    return (datetime.combine(start, time.min, timezone.utc),
            datetime.combine(end + timedelta(days=1), time.min, timezone.utc))


def prefixed(token):
    prefix, colon, _ = token.partition(":")
    return bool(colon and prefix.lower() in PREFIXES)


def operator(token):
    return token.lower() if token is not None and token.lower() in OPERATORS else None


def plain_words(token):
    """The words of a TOKEN that is neither a phrase nor of this language, so
    that websearch_to_tsquery, which has a grammar of its own, reads them as
    words: it takes a lone `-` for an exclusion of what follows, the inch mark
    in 27" for the start of a phrase, and the start of `or,` for an operator."""
    excluded = token.startswith("-") and not token.startswith("--")
    words = [re.sub(r"(?i)^or(?![\w-])", "", piece.lstrip("-")) for piece in re.split(r'["!&|]+', token)]
    words = [word for word in words if word]
    if excluded and words:
        return ["-" + (words[0] if len(words) == 1 and ":" not in words[0] else f'"{" ".join(words)}"')]
    return [f'"{word}"' if prefixed(word) else word for word in words]  # a piece of a word is no filter


def tokens(text):
    out, closing = [], False
    text = unicodedata.normalize("NFC", text).translate(QUOTES)
    for found in TOKEN.finditer(text):
        token = found[0]
        if token == "-" and text.startswith("(", found.end()):
            out.append("not")
        elif token.startswith("-") and prefixed(token[1:]):
            # -tag:x reads as not tag:x, as -word does in the full text.
            out += ["not", token[1:]]
        elif token.startswith("-") and token.endswith(":") and text.startswith('"', found.end()):
            # -title:"growth cone" excludes what title:"growth cone" finds: the phrase comes next.
            out += ["not", "(", *plain_words(token[1:])]
            closing = True
            continue
        elif token in ("(", ")") or PHRASE.fullmatch(token) or prefixed(token):
            out.append(token)
        else:
            out += [token] if operator(token) else plain_words(token)
        if closing:
            out.append(")")
            closing = False
    return out


def quoted(word):
    return f'"{word}"' if ":" in word and word[0] not in '"-' else word


SAYS = "numnode(websearch_to_tsquery('english', %s))"


class Parser:
    """Each method reads one part of the query and returns its clause and the
    words to rank and quote results by: those not under a `not`."""

    def __init__(self, text, by_meaning=False):
        self.tokens = tokens(text)
        self.at = 0
        self.params = []
        self.kinds = False
        self.by_meaning = by_meaning
        self.negated = self.depth = 0
        self.asked = []
        self.said, self.others = [], 0  # words handed to full text; leaves of any other sort
        self.loose = []
        self.links = set()

    def peek(self):
        return self.tokens[self.at] if self.at < len(self.tokens) else None

    def ends(self):
        """Whether nothing that could be searched for comes next."""
        return self.peek() in (None, ")") or operator(self.peek()) in ("and", "or")

    def text(self, run):
        """The clause for words next to each other. By meaning, a record need
        not hold the loose words: only a phrase, and what is excluded, stays
        exact."""
        if self.by_meaning and not self.negated:
            self.asked += [token.strip('"') for token in run if not token.startswith("-")]
            exact = [token for token in run if token[0] in '"-']
            self.loose += [token for token in run if token[0] not in '"-']
            self.others += len(exact) < len(run)
            if not exact:
                return "true"
            run = exact
        words = " ".join(map(quoted, run))
        self.said += run
        self.params += [words, words]
        return TEXT

    def unless_silent(self, start, clause, form):
        """CLAUSE, whose parts were read since START, as FORM has it when it is words alone and full text may pass over them all."""
        said, others, params = start
        if self.others != others or len(self.said) == said or clause in (TEXT, NOT_TEXT):
            return clause
        self.params.insert(params, " ".join(quoted(word.lstrip("-")) for word in self.said[said:]))
        return form.format(SAYS, clause)

    def start(self):
        return len(self.said), self.others, len(self.params)

    def either(self):
        clauses, ranked = [], []
        while True:
            start = self.start()
            clause, words = self.both()
            if clauses or operator(self.peek()) == "or":
                clause = self.unless_silent(start, clause, "({} > 0 AND {})")
            clauses.append(clause)
            ranked.append(words)
            if operator(self.peek()) != "or":
                break
            self.at += 1
        if len(clauses) == 1:
            return clauses[0], ranked[0]
        clauses = [IN_EITHER.get(clause, clause) for clause in clauses]
        return "(" + " OR ".join(clauses) + ")", " or ".join(w for w in ranked if w)

    def both(self):
        clauses, ranked, run = [], [], []

        def flush():
            if run:
                clauses.append(self.text(run))
                ranked.append(" ".join(map(quoted, run)))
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
                raise Invalid("the query is empty: give words, tag:x, kind:x, link:x, task:ID, date:YYYY-MM-DD or * for everything")
            before = self.tokens[self.at - 1] if self.at else None
            raise Invalid("( ) holds nothing" if before == "(" else "`or` needs something on both sides")
        if len(clauses) == 1:
            return clauses[0], ranked[0]
        return "(" + " AND ".join(clauses) + ")", " ".join(w for w in ranked if w)

    def one(self):
        self.depth += 1
        if self.depth > NESTED:
            raise Invalid(f"the query is nested more than {NESTED} deep")
        found = self.leaf()
        self.depth -= 1
        return found

    def leaf(self):
        token = self.peek()
        self.at += 1
        if operator(token) == "not":
            if self.ends():
                raise Invalid("`not` needs something after it")
            self.negated += 1
            following, start = self.peek(), self.start()
            if following in ("(", "*") or operator(following) == "not" or prefixed(following):
                clause, _ = self.one()
            else:
                # One word or phrase: `not a b` is (not a) and b.
                self.at += 1
                clause = self.text([following])
            self.negated -= 1
            return NEGATED.get(clause) or self.unless_silent(start, f"(NOT {clause})", "({} = 0 OR {})"), ""
        if token == "(":
            start = self.start()
            clause, words = self.either()
            clause = self.unless_silent(start, clause, "({} = 0 OR {})")
            if self.peek() != ")":
                raise Invalid("a ( is left open")
            self.at += 1
            return clause, words
        self.others += 1
        if token == "*":
            return "true", ""
        prefix, _, value = token.partition(":")
        prefix = prefix.lower()
        if '"' in value:
            value = value[1:-1] if re.fullmatch(r'"[^"]+"', value) else ""
        if not value:
            raise Invalid(f'{prefix}: takes one word, without quotes; "{prefix}:" in quotes finds the text itself')
        if prefix == "tag":
            self.params.append([fold(value)])
            return "n.tags @> %s::text[]", ""
        if prefix == "link":
            self.links.add(relation(value))
            self.params.append(relation(value))
            return "EXISTS (SELECT FROM neighbor nb WHERE nb.from_id = n.id AND replace(nb.rel, ' ', '_') = %s)", ""
        if prefix == "task":
            self.params.append(value)
            return ("(n.kind = 'task' AND EXISTS (SELECT FROM identifier i"
                    " WHERE i.scheme = 'task' AND i.value = %s AND i.node_id = n.id))", "")
        if prefix == "date":
            self.params.extend(occurrence_bounds(value))
            # A two-valued leaf keeps undated nodes in `not date:…`.
            return "(n.occurred_at IS NOT NULL AND n.occurred_at >= %s AND n.occurred_at < %s)", ""
        # `not kind:task` asks for no kind.
        self.kinds = self.kinds or self.negated % 2 == 0
        self.params.append(value.lower())
        return "n.kind = %s", ""


def _parsed(text, by_meaning):
    if not isinstance(text, str):
        raise Invalid("the query must be text")
    if len(text) > QUERY_CHARS:
        raise Invalid(f"the query is longer than {QUERY_CHARS} characters")
    parser = Parser(text, by_meaning)
    clause, words = parser.either()
    if parser.peek() is not None:
        raise Invalid("a ) has no ( before it")
    return parser, clause, words


def parse(text):
    """(clause, params, words, kinds): a WHERE clause over `node n` with its
    parameters; the words to rank and quote results by, '' when the query has
    none; and whether it asks for a kind."""
    parser, clause, words = _parsed(text, False)
    return clause, parser.params, words, parser.kinds


def parse_meaning(text):
    """As parse, for a search by meaning: the clause leaves the loose words
    out and keeps tags, kinds, dates, IDs, phrases and exclusions, and the
    words are what to look for the meaning of, '' when no word is loose."""
    parser, clause, _ = _parsed(text, True)
    return clause, parser.params, " ".join(parser.asked) if parser.loose else "", parser.kinds


def relation(name):
    """How a link reads from one side, as it is written in a query: cited_by for "cited by"."""
    return name.strip().lower().replace(" ", "_").replace("-", "_")


def links(text):
    """The kinds of link a query that can be read asks for."""
    return _parsed(text, False)[0].links


def loose(text):
    """The loose words of a query that can be read: those parse_meaning leaves out of its clause."""
    return _parsed(text, True)[0].loose


def prose(text):
    """TEXT as a search reads it. Three or more plain words that are no query,
    because an `or` or a `not` among them joins nothing ("is it worth it or
    not"), are a sentence: they are read without those. So is a `not` after a
    helping verb ("does not boot"): it excludes nothing. A query that says more
    than words is never bent, so that what it keeps exact stays so."""
    words = tokens(text) if isinstance(text, str) and len(text) <= QUERY_CHARS else []
    if any(word[0] in '()"-*' or prefixed(word) for word in words):
        return text
    kept = [word for before, word in zip(["", *words], words)
            if operator(word) != "not" or before.lower() not in HELPING]
    if len(kept) < len(words):
        text = " ".join(kept)
    try:
        _parsed(text, False)
    except Invalid:
        plain = [word for word in words if not operator(word)]
        if len(plain) > 2:
            return " ".join(plain)
    return text
