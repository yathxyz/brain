"""Faults that a hunt over the search found (0.26.0 before its release)."""

import threading
import time
import uuid
from urllib.parse import urlencode

import pytest

import brain_meaning
import brain_server
from test_meaning import add, fake_vector, ids, search
from test_notes import mcp


def word():
    return f"w{uuid.uuid4().hex[:10]}"


class StandIn:
    """The model, without its socket: it knows the words test_meaning's does."""

    def embed(self, texts, seconds=None):
        return [brain_meaning.literal(fake_vector(text)) for text in texts]

    def query(self, words):
        return self.embed([words])[0]


@pytest.fixture
def meaning(module_api, monkeypatch):
    """Search by meaning is there; a call reads every record that waits."""
    monkeypatch.setitem(brain_server.MEANING, "model", StandIn())
    monkeypatch.setattr(brain_meaning, "FLOOR", 0.3)

    def catch_up():
        worker = brain_server.meaning_worker(module_api.config)
        while worker.step():
            pass
    return catch_up


def dry(api, query):
    return api.ok("POST", "/v1/tag", body={"query": query, "add": ["x"], "dry_run": True})["matched"]


# --- a run of words is read a second time, by PostgreSQL's own rules --------

def test_a_title_with_a_dash_is_found_by_its_own_words(module_api):
    """A user pastes the title "Hetzner - outage" into a search, and the record of that title is what is left out."""
    api, w = module_api, word()
    named = add(api, f"{w} - outage")
    other = add(api, f"{w} invoices")
    found = ids(search(api, f"{w} - outage", by="words"))
    assert (named in found, other in found) == (True, False)


def test_a_dash_between_words_does_not_tag_the_other_records(module_api):
    """`brain tag +x -- server - outage` tags the records on the server that say nothing of an outage."""
    api, w = module_api, word()
    add(api, f"{w} - outage")
    add(api, f"{w} invoices")
    add(api, f"{w} invoices again")
    assert dry(api, f"{w} - outage") == 1


def test_an_inch_mark_does_not_turn_an_exclusion_round(module_api):
    """A user looks for a 27" monitor that is not from Samsung, and gets those from Samsung only."""
    api, w = module_api, word()
    wanted = add(api, f'{w} 27" Dell')
    add(api, f'{w} 27" Samsung')
    assert ids(search(api, f'{w} 27" -samsung', by="words")) == [wanted]


def test_a_word_that_starts_with_or_joins_nothing(module_api):
    """A comma after "or" makes the search return a record that holds what the user excluded."""
    api, w, v = module_api, word(), word()
    add(api, f"{w} docker")
    wanted = add(api, f"{w} {v}")
    # "or," is a word, as docs/API.md has it; full text passes over it, so both words are asked for.
    assert ids(search(api, f"{w} or, {v} -docker", by="words")) == [wanted]


# --- exclusions -------------------------------------------------------------

def test_a_minus_before_a_bracket_excludes(module_api):
    """A user excludes two words at once with -(draft or old), and gets only drafts and old ones."""
    api, w = module_api, word()
    wanted = add(api, f"{w} final")
    add(api, f"{w} draft")
    answer = api("GET", "/v1/search?" + urlencode({"q": f"{w} -(draft or old)", "by": "words"}))
    assert answer.status == 400 or ids(answer.json()) == [wanted]


def test_not_before_a_word_that_does_not_count_excludes_nothing(module_api, meaning):
    """A search for "reasons not to upgrade" finds nothing, by words or by meaning, not even the record of that title."""
    api, w = module_api, word()
    nid = add(api, f"{w} reasons not to upgrade")
    meaning()
    assert nid in ids(search(api, f"{w} reasons -to upgrade"))
    assert nid in ids(search(api, f"{w} reasons not to upgrade"))


def test_excluding_a_kind_does_not_bring_in_the_log(module_api):
    """A user who takes the tasks out of a result with -kind:task gets the raw log on top of what was there."""
    api, w = module_api, word()
    note = add(api, f"{w} note")
    add(api, f"{w} task", kind="task")
    api.ok("POST", "/v1/log/lines", body={"text": f"{w} said in passing"})
    assert note in ids(search(api, w, by="words"))
    assert ids(search(api, f"{w} -kind:task", by="words")) == [note]


def test_a_quoted_tag_is_excluded_or_refused(module_api):
    """-tag:"done" excludes nothing and does not say so: a tag never holds a quote."""
    api, w = module_api, word()
    wanted = add(api, f"{w} open")
    add(api, f"{w} finished", tags=["done"])
    answer = api("GET", "/v1/search?" + urlencode({"q": f'{w} -tag:"done"', "by": "words"}))
    assert answer.status == 400 or ids(answer.json()) == [wanted]


# --- what a search returns --------------------------------------------------

def test_or_both_does_not_find_everything(module_api, meaning):
    """A question that ends in "or both" is answered with the newest records of the store, marked as holding the
    words, and the record that answers it in other words has no room left."""
    api, w, v = module_api, word(), word()
    near = add(api, "Blackout", "diesel")
    unrelated = {add(api, f"Unrelated {i}", "flour") for i in range(12)}
    meaning()
    assert near in ids(search(api, "outage generator", limit=10))
    found = search(api, "outage or generator or both", limit=10)
    assert near in ids(found)
    assert not unrelated & set(ids(found, "words"))


def test_an_accent_typed_apart_is_the_same_letter(module_api):
    """A note whose text came from a Mac file name or a PDF, where é is e and an accent, is not found by "café"."""
    api, w = module_api, word()
    nid = add(api, f"{w} café", "Ελληνικά")
    assert ids(search(api, f"{w} café", by="words")) == [nid]


def test_the_title_finder_reads_all_the_words(module_api):
    """The finder is given a whole title of nine words, and puts another record first."""
    api, w = module_api, word()
    eight = f"{w} how to move the mail server to"
    other, wanted = add(api, f"{eight} Oslo"), add(api, f"{eight} Helsinki")
    found = api.ok("GET", "/v1/titles?" + urlencode({"q": f"{eight} Helsinki"}))["results"]
    assert [row["id"] for row in found] == [wanted], f"{other} does not hold the last word"


# --- time, and errors -------------------------------------------------------

def test_blanks_after_a_query_do_not_stop_the_server(module_api):
    """A search whose text ends in many blanks keeps every other client waiting."""
    query = urlencode({"q": word() + " " * 10_000, "by": "words"})
    asking = threading.Thread(target=module_api, args=("GET", f"/v1/search?{query}"))
    asking.start()
    time.sleep(0.2)
    began = time.monotonic()
    module_api.ok("GET", "/v1/health", token=None)
    waited = time.monotonic() - began
    asking.join()
    assert waited < 2


@pytest.mark.parametrize("query", ["(" * 500 + "a" + ")" * 500, "not " * 1500 + "a"], ids=["brackets", "not"])
def test_a_query_nested_too_deep_is_the_callers_mistake(module_api, query):
    """The caller is told that brain broke, where the query is what cannot be read."""
    for path in ("/v1/search", "/v1/tasks"):
        assert module_api("GET", f"{path}?" + urlencode({"q": query})).status in (200, 400), path


def test_like_promises_no_reading_that_never_comes(module_api, monkeypatch):
    """On a service without a model, `brain like` says of every record that it is read within about a minute."""
    monkeypatch.setattr(brain_server, "MEANING", {})
    nid = add(module_api, "Alone")
    assert "within about a minute" not in mcp(module_api, "brain_like", id=nid)[1]


def test_a_reference_is_found_by_its_authors(module_api):
    """A user looks for a paper by who wrote it. Odd authors break neither the save nor the search."""
    api, w = module_api, word()
    def paper(author, **more):
        return api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": f"On {w}", "props": {
            "type": "article-journal", "author": author, **more}})["id"]
    named = paper([{"family": f"Zo\u0308{w}", "given": "Ana"}])
    edited = paper([{"literal": "The Fern Society"}], editor=[{"family": f"Zö{w}"}])
    for odd in ("one text", 7, None, {"family": "Alone"}, [["nested"]], ["text", None]):
        paper(odd)
    assert set(ids(search(api, f"zö{w}", by="words"))) == {named, edited}
    assert ids(search(api, f"zö{w} -ana", by="words")) == [edited]
    # The names of the fields are not words of the record.
    assert not ids(search(api, f"{w} family", by="words"))
