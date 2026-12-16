"""Decks and card reviews (docs/API.md §14): a deck is any record with a
live contains edge to a flashcard; reviews are an append-only log, seen by
whoever sees the card."""

import json
import shutil
import uuid

import psycopg
import pytest

import brain_server
from conftest import HIDING, SRC
from test_cli import brain  # noqa: F401  (the command-line fixture)


def card(api, title, token="owner", **fields):
    return api.ok("POST", "/v1/nodes", token=token, body={
        "kind": "flashcard", "title": title, "props": {"front": title, "back": "an answer", **fields.pop("props", {})},
        **fields})


def note(api, title, token="owner", **fields):
    return api.ok("POST", "/v1/nodes", token=token, body={"kind": "note", "title": title, **fields})


def add(api, deck, *cards, token="owner"):
    return api("POST", f"/v1/decks/{deck['id']}/cards", token=token, body={"cards": [c["id"] for c in cards]})


def remove(api, deck, *cards, token="owner"):
    return api("POST", f"/v1/decks/{deck['id']}/cards/remove", token=token, body={"cards": [c["id"] for c in cards]})


def decks(api, token):
    return {d["id"]: d for d in api.ok("GET", "/v1/decks", token=token)["decks"]}


def all_cards(api, path, token="owner", limit=None):
    cards, after = [], None
    while True:
        query = "&".join(f"{k}={v}" for k, v in (("after", after), ("limit", limit)) if v is not None)
        page = api.ok("GET", f"{path}?{query}", token=token)
        cards += page["cards"]
        after = page["next_cursor"]
        if after is None:
            return {c["id"]: c for c in cards}


def test_decks_and_their_counts_follow_what_the_caller_sees(api):
    tag = f"t{uuid.uuid4().hex[:8]}"
    deck = note(api, f"Open deck {tag}")
    hidden_deck = note(api, f"Owner's deck {tag}", tags=["own"])
    only_hidden = note(api, f"Deck of hidden cards {tag}")
    open_card = card(api, f"Open card {tag}")
    owners_card = card(api, f"Owner's card {tag}", tags=["own"])
    private_card = card(api, f"Private card {tag}", tags=["prv"])
    deleted_card = card(api, f"Deleted card {tag}")
    assert add(api, deck, open_card, owners_card, private_card, deleted_card).status == 200
    assert add(api, hidden_deck, open_card).status == 200
    assert add(api, only_hidden, owners_card).status == 200
    api.ok("PATCH", f"/v1/nodes/{deleted_card['id']}", body={"deleted": True})

    owner, agents, chatbots = decks(api, "owner"), decks(api, "agents"), decks(api, "chatbots")
    assert {k: owner[deck["id"]][k] for k in ("kind", "title", "tags", "cards")} == {
        "kind": "note", "title": f"Open deck {tag}", "tags": [], "cards": 3}
    assert owner[hidden_deck["id"]]["cards"] == 1 and owner[only_hidden["id"]]["cards"] == 1
    assert agents[deck["id"]]["cards"] == 2 and chatbots[deck["id"]]["cards"] == 1
    for seen in (agents, chatbots):
        assert hidden_deck["id"] not in seen and only_hidden["id"] not in seen

    # A deck's cards, and the decks of each card, as the caller sees them.
    assert set(all_cards(api, f"/v1/decks/{deck['id']}")) == {open_card["id"], owners_card["id"], private_card["id"]}
    seen = all_cards(api, f"/v1/decks/{deck['id']}", token="agents")
    assert set(seen) == {open_card["id"], private_card["id"]}
    assert seen[open_card["id"]]["decks"] == [deck["id"]]
    assert sorted(all_cards(api, "/v1/cards")[open_card["id"]]["decks"]) == sorted([deck["id"], hidden_deck["id"]])
    assert set(all_cards(api, f"/v1/decks/{deck['id']}", token="chatbots")) == {open_card["id"]}
    for token in ("agents", "chatbots"):
        assert api("GET", f"/v1/decks/{hidden_deck['id']}", token=token).status == 404
        assert owners_card["id"] not in all_cards(api, "/v1/cards", token=token)
    assert deleted_card["id"] not in all_cards(api, "/v1/cards")
    # The read-only token reads decks; a task or note token does not.
    assert deck["id"] in decks(api, "reader")
    for token in ("tasks", "notes"):
        assert api("GET", "/v1/decks", token=token).status == 403


def test_a_card_in_several_decks_or_in_none(api):
    tag = f"t{uuid.uuid4().hex[:8]}"
    first, second = note(api, f"First deck {tag}"), card(api, f"A card that is a deck {tag}")
    shared, alone = card(api, f"Shared card {tag}"), card(api, f"Card in no deck {tag}")
    assert add(api, first, shared).status == 200
    assert add(api, second, shared).status == 200  # any record is a deck, a flashcard too
    cards = all_cards(api, "/v1/cards", limit=1)  # page by page
    assert sorted(cards[shared["id"]]["decks"]) == sorted([first["id"], second["id"]])
    assert cards[alone["id"]]["decks"] == [] and cards[alone["id"]]["props"]["back"] == "an answer"
    assert {"id", "title", "props", "tags", "decks"} <= cards[alone["id"]].keys()
    assert decks(api, "owner")[second["id"]]["kind"] == "flashcard"
    page = api.ok("GET", "/v1/cards?limit=1")
    assert len(page["cards"]) == 1 and page["next_cursor"] == page["cards"][0]["id"]
    for bad in ("limit=0", "limit=201", "after=nope"):
        assert api("GET", f"/v1/cards?{bad}").status == 400, bad


def test_membership_takes_flashcards_once(api):
    tag = f"t{uuid.uuid4().hex[:8]}"
    deck, other = note(api, f"Strict deck {tag}"), note(api, f"Not a card {tag}")
    first, second = card(api, f"Strict card one {tag}"), card(api, f"Strict card two {tag}")
    refused = add(api, deck, first, other)
    assert refused.status == 400 and "not a flashcard" in refused.json()["error"]
    # All or none: the card before the refusal was not added either, so the note is no deck yet.
    assert api("GET", f"/v1/decks/{deck['id']}").status == 404
    out = api.ok("POST", f"/v1/decks/{deck['id']}/cards", body={"cards": [first["id"], first["id"][-8:]]})
    assert [a["card"] for a in out["added"]] == [first["id"]] and out["deck"] == deck["id"]
    edge = api.ok("GET", f"/v1/nodes/{deck['id']}")["links"]
    assert [(link["rel"], link["id"], link["edge_id"]) for link in edge] == [("contains", first["id"], out["added"][0]["edge"])]
    refused = add(api, deck, second, first)
    assert refused.status == 409 and "in this deck already" in refused.json()["error"]
    assert second["id"] not in all_cards(api, f"/v1/decks/{deck['id']}")
    # A contains edge under some key is a membership too.
    api.ok("POST", "/v1/edges", body={"src": deck["id"], "type": "contains", "dst": second["id"], "key": "k"})
    assert add(api, deck, second).status == 409
    assert add(api, first, first).status == 400
    for cards in ([], "x", [str(uuid.uuid4())]):
        response = api("POST", f"/v1/decks/{deck['id']}/cards", body={"cards": cards})
        assert response.status == (404 if isinstance(cards, list) and cards else 400), (cards, response.body)
    assert api("POST", f"/v1/decks/{deck['id']}/cards", body={"cards": [first["id"]], "key": "x"}).status == 400
    hidden = card(api, f"Hidden strict card {tag}", tags=["own"])
    assert add(api, deck, hidden, token="agents").status == 404
    assert add(api, note(api, f"Owner's strict deck {tag}", tags=["own"]), first, token="agents").status == 404
    for token in ("reader", "tasks", "notes", "projector"):
        assert add(api, deck, second, token=token).status == 403, token


def test_removing_a_card_retracts_its_membership(api):
    tag = f"t{uuid.uuid4().hex[:8]}"
    deck = note(api, f"Removal deck {tag}")
    owners, agents = card(api, f"Owner-added card {tag}"), card(api, f"Agent-added card {tag}")
    assert add(api, deck, owners).status == 200
    assert add(api, deck, agents, token="agents").status == 200
    # An agent does not retract the owner's edge, as for any edge.
    assert remove(api, deck, owners, token="agents").status == 403
    out = api.ok("POST", f"/v1/decks/{deck['id']}/cards/remove", token="agents", body={"cards": [agents["id"]]})
    assert [r["card"] for r in out["removed"]] == [agents["id"]]
    assert set(all_cards(api, f"/v1/decks/{deck['id']}")) == {owners["id"]}
    assert remove(api, deck, agents).status == 404
    assert remove(api, deck, note(api, f"A note {tag}")).status == 400
    assert remove(api, deck, owners).status == 200
    assert all_cards(api, "/v1/cards")[owners["id"]]["decks"] == []
    assert deck["id"] not in decks(api, "owner")
    # With no card left it is no deck: a record that is not one answers 404.
    assert api("GET", f"/v1/decks/{deck['id']}").status == 404
    # And the card can come back.
    assert add(api, deck, owners).status == 200


def review(card, grade=3, **fields):
    return {"id": str(uuid.uuid4()), "card": card["id"], "grade": grade, "reviewed_at": "2026-12-16T09:00:00Z",
            **fields}


def reviews_of(api, card, token="owner"):
    return api.ok("GET", f"/v1/reviews?card={card['id']}&limit=200", token=token)["reviews"]


def all_reviews(api, token):
    reviews, cursor = [], "0"
    while True:
        page = api.ok("GET", f"/v1/reviews?after={cursor}&limit=200", token=token)
        if not page["reviews"]:
            return reviews
        reviews += page["reviews"]
        cursor = page["cursor"]


def test_reviews_are_appended_and_a_resend_stores_nothing(api):
    tag = f"t{uuid.uuid4().hex[:8]}"
    one = card(api, f"Reviewed card {tag}")
    first = review(one, 3, duration_ms=4200, mode="due")
    out = api.ok("POST", "/v1/reviews", token="agents", body={"reviews": [first, review(one, 1)]})["reviews"]
    assert [r["grade"] for r in out] == [3, 1] and "existing" not in out[0]
    assert (out[0]["id"], out[0]["card"], out[0]["duration_ms"], out[0]["mode"]) == (first["id"], one["id"], 4200, "due")
    assert out[0]["created_by_title"] == "agents@test" and out[0]["received_at"]
    assert int(out[1]["cursor"]) > int(out[0]["cursor"])
    # The answer was lost: the client sends it again, and gets the same review.
    again = api.ok("POST", "/v1/reviews", token="agents", body={"reviews": [first]})["reviews"]
    assert again[0]["existing"] is True and again[0]["cursor"] == out[0]["cursor"]
    assert len(reviews_of(api, one)) == 2
    # The same id for another review, or from another writer, is refused.
    # The same id for another review is refused.
    for sent in ({**first, "grade": 4}, {**first, "mode": None}):
        refused = api("POST", "/v1/reviews", token="agents", body={"reviews": [sent]})
        assert refused.status == 409 and "another of your reviews" in refused.json()["error"], sent
    # All or none: a refused review keeps the others out.
    refused = api("POST", "/v1/reviews", body={"reviews": [review(one), review(one, 9)]})
    assert (refused.status, refused.json()["error"]) == (400, "review 2: grade is an integer from -2 to 4")
    assert [r["grade"] for r in reviews_of(api, one)] == [3, 1]


def test_grades_and_fields(api):
    one = card(api, f"Graded card {uuid.uuid4().hex[:8]}")
    for grade in (-2, -1, 0, 1, 2, 3, 4):
        api.ok("POST", "/v1/reviews", body={"reviews": [review(one, grade)]})
    assert [r["grade"] for r in reviews_of(api, one)] == [-2, -1, 0, 1, 2, 3, 4]
    bad = [review(one, -3), review(one, 5), review(one, True), review(one, 2.0), review(one, "3"),
           review(one, reviewed_at="2026-12-16 09:00"), review(one, reviewed_at=None),
           review(one, duration_ms=-1), review(one, duration_ms=1.5), review(one, mode=""), review(one, mode="a\nb"),
           review(one, mode="x" * 65), review(one, id="not-a-uuid"), review(one, id=7), review(one, tags=["x"]),
           {k: v for k, v in review(one).items() if k != "id"}, {**review(one), "card": "not-a-ref"}, "a review"]
    for sent in bad:
        response = api("POST", "/v1/reviews", body={"reviews": [sent]})
        assert response.status == 400, (sent, response.body)
    for body in ({}, {"reviews": []}, {"reviews": review(one)}, {"reviews": [review(one)], "dry_run": True}):
        assert api("POST", "/v1/reviews", body=body).status == 400, body
    assert api("POST", "/v1/reviews", body={"reviews": [review(one) for _ in range(501)]}).status == 413
    assert len(reviews_of(api, one)) == 7
    # A review is of a live flashcard.
    other = note(api, "Not a card to review")
    # A record that is no card is refused as one that does not exist.
    assert api("POST", "/v1/reviews", body={"reviews": [review(other)]}).status == 404
    gone = card(api, "A card deleted before its review")
    api.ok("PATCH", f"/v1/nodes/{gone['id']}", body={"deleted": True})
    assert api("POST", "/v1/reviews", body={"reviews": [review(gone)]}).status == 404


def test_a_caller_neither_reviews_nor_sees_a_card_it_cannot_see(api):
    tag = f"t{uuid.uuid4().hex[:8]}"
    hidden, open_card = card(api, f"Owner's reviewed card {tag}", tags=["own"]), card(api, f"Open reviewed card {tag}")
    unknown = {"id": str(uuid.uuid4())}
    hidden_refusal = api("POST", "/v1/reviews", token="agents", body={"reviews": [review(hidden)]})
    unknown_refusal = api("POST", "/v1/reviews", token="agents", body={"reviews": [review(unknown)]})
    assert hidden_refusal.status == unknown_refusal.status == 404
    assert hidden_refusal.json()["error"].replace(hidden["id"], "REF") == \
        unknown_refusal.json()["error"].replace(unknown["id"], "REF")
    api.ok("POST", "/v1/reviews", body={"reviews": [review(hidden), review(open_card)]})
    assert len(reviews_of(api, hidden)) == len(reviews_of(api, open_card, token="agents")) == 1
    seen = {r["card"] for r in all_reviews(api, "agents")}
    assert open_card["id"] in seen and hidden["id"] not in seen
    assert api("GET", f"/v1/reviews?card={hidden['id']}", token="agents").status == 404
    # A card hidden later takes its reviews with it.
    api.ok("PATCH", f"/v1/nodes/{open_card['id']}", body={"add_tags": ["own"]})
    assert open_card["id"] not in {r["card"] for r in all_reviews(api, "agents")}
    # Narrow tokens write none; the read-only token reads them.
    for token in ("reader", "tasks", "notes", "projector"):
        assert api("POST", "/v1/reviews", token=token, body={"reviews": [review(open_card)]}).status == 403, token
    assert len(reviews_of(api, open_card, token="reader")) == 1


def test_the_review_cursor_pages_oldest_first(api):
    one = card(api, f"Paged card {uuid.uuid4().hex[:8]}")
    sent = [review(one, grade) for grade in (1, 2, 3, 4, 3)]
    for r in sent:
        api.ok("POST", "/v1/reviews", body={"reviews": [r]})
    got, cursor = [], "0"
    while True:
        page = api.ok("GET", f"/v1/reviews?card={one['id']}&after={cursor}&limit=2")
        if not page["reviews"]:
            assert page["cursor"] == cursor
            break
        assert len(page["reviews"]) <= 2
        got += page["reviews"]
        cursor = page["cursor"]
    assert [r["id"] for r in got] == [r["id"] for r in sent]
    assert api("GET", "/v1/reviews?after=x").status == 400
    assert api.ok("GET", f"/v1/reviews?after={cursor}&card={one['id']}")["reviews"] == []


def test_a_client_id_is_the_writers_own(api):
    """Each writer has its own ids: another writer's use of one, even on a card
    the caller does not see, neither refuses nor answers its review."""
    tag = f"t{uuid.uuid4().hex[:8]}"
    hidden, open_card = card(api, f"Owner's id card {tag}", tags=["own"]), card(api, f"Open id card {tag}")
    owners = review(hidden, 2)
    api.ok("POST", "/v1/reviews", body={"reviews": [owners]})
    agents = {**review(open_card, 4), "id": owners["id"]}
    saved, = api.ok("POST", "/v1/reviews", token="agents", body={"reviews": [agents]})["reviews"]
    assert "existing" not in saved and (saved["card"], saved["grade"]) == (open_card["id"], 4)
    again, = api.ok("POST", "/v1/reviews", token="agents", body={"reviews": [agents]})["reviews"]
    assert again["existing"] is True and again["cursor"] == saved["cursor"]
    # The owner's resend is still the owner's review.
    mine, = api.ok("POST", "/v1/reviews", body={"reviews": [owners]})["reviews"]
    assert mine["existing"] is True and mine["card"] == hidden["id"]
    assert api("POST", "/v1/reviews", body={"reviews": [{**owners, "grade": 1}]}).status == 409


def test_a_review_never_changes_in_the_database(api, service_config, cluster):
    one = card(api, f"Immutable review card {uuid.uuid4().hex[:8]}")
    saved, = api.ok("POST", "/v1/reviews", body={"reviews": [review(one)]})["reviews"]
    # The service's role, as the owner: no policy lets it change or delete one.
    with brain_server.connect(service_config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR, list(HIDING), "owner", "test")
        for statement in ("UPDATE review SET grade = 1 WHERE seq = %s", "DELETE FROM review WHERE seq = %s"):
            cur.execute(statement, (saved["cursor"],))
            assert cur.rowcount == 0, statement
    # Nor does the database's superuser, but with its card.
    with psycopg.connect(host=str(cluster["sockets"]), dbname="brain", user="postgres") as conn:
        for statement, refusal in (("UPDATE review SET grade = 1 WHERE seq = %s", "never changes"),
                                   ("DELETE FROM review WHERE seq = %s", "goes only with its card")):
            with pytest.raises(psycopg.errors.RaiseException, match=refusal), conn.transaction():
                conn.execute(statement, (saved["cursor"],))
    assert len(reviews_of(api, one)) == 1


def test_a_purged_card_takes_its_reviews(api, cluster):
    one, kept = (card(api, f"{what} card {uuid.uuid4().hex[:8]}") for what in ("Purged", "Kept"))
    sent = [review(one), review(one, 1), review(kept)]
    api.ok("POST", "/v1/reviews", body={"reviews": sent})
    with psycopg.connect(host=str(cluster["sockets"]), dbname="brain", user="postgres") as conn:
        # As schema.md's purge does it, for a card with no edges.
        for table in ("change", "revision", "identifier", "embedding"):
            conn.execute(f"DELETE FROM {table} WHERE node_id = %s", (one["id"],))
        conn.execute("DELETE FROM node WHERE id = %s", (one["id"],))
        left = conn.execute("SELECT id::text FROM review WHERE id = ANY(%s::uuid[])",
                            ([r["id"] for r in sent],)).fetchall()
    assert left == [(sent[2]["id"],)]


def test_the_command_line(api, brain):  # noqa: F811
    tag = f"t{uuid.uuid4().hex[:8]}"
    deck = note(api, f"CLI deck {tag}")
    one, two = card(api, f"CLI card one {tag}"), card(api, f"CLI card two {tag}")
    out = brain("deck", "add", deck["id"], one["id"], two["id"][-8:]).stdout
    assert out == f"added 2 cards to deck {deck['id'][-8:]}\n"
    assert f"{deck['id'][-8:]}  note      CLI deck {tag}  2 cards\n" in brain("decks").stdout
    listed = brain("deck", deck["id"]).stdout
    assert listed.splitlines()[0] == f"{deck['id'][-8:]}  CLI deck {tag}  2 cards"
    assert f"  {one['id'][-8:]}  CLI card one {tag}" in listed.splitlines()
    shown = json.loads(brain("--json", "deck", deck["id"]).stdout)
    assert shown["deck"]["id"] == deck["id"] and {c["id"] for c in shown["cards"]} == {one["id"], two["id"]}
    assert brain("deck", "remove", deck["id"], two["id"]).stdout == f"removed 1 card from deck {deck['id'][-8:]}\n"
    failed = brain("deck", "add", deck["id"], one["id"], check=False)
    assert failed.returncode == 1 and "in this deck already (HTTP 409)" in failed.stderr
    for words in (("add", deck["id"]), ("remove",), (deck["id"], one["id"])):
        assert brain("deck", *words, check=False).returncode == 2, words

    sent = review(one, 4, mode="cram", duration_ms=900)
    api.ok("POST", "/v1/reviews", token="agents", body={"reviews": [sent]})
    done = brain("reviews", "--card", one["id"])
    cursor = api.ok("GET", f"/v1/reviews?card={one['id']}")["cursor"]
    assert done.stdout.endswith(f" {one['id'][-8:]}  4 easy    cram 900ms  by agents@test\n"), done.stdout
    assert done.stdout.startswith(f"{cursor} ") and done.stderr == f"cursor {cursor}\n"
    assert json.loads(brain("--json", "reviews", "--card", one["id"]).stdout)["reviews"][0]["id"] == sent["id"]
    assert brain("reviews", "--card", one["id"], "--after", cursor).stdout == "no reviews\n"


def test_decks_from_props(api, brain):  # noqa: F811
    tag = f"t{uuid.uuid4().hex[:8]}"
    name, shared = f"Props deck {tag}", f"Shared props deck {tag}"
    cards = [card(api, f"Props card {n} {tag}", tags=tags, props={"deck": name})
             for n, tags in enumerate((["prv", "bio", "x"], ["prv", "bio"]))]
    placed = card(api, f"Props card in a deck {tag}", props={"deck": name})
    blank = card(api, f"Props card with a blank deck {tag}", props={"deck": "  "})
    existing = note(api, shared, tags=["deck"])
    other = card(api, f"Props card for an existing deck {tag}", props={"deck": shared})
    unrelated = note(api, f"Unrelated {tag}")
    assert add(api, unrelated, placed).status == 200

    dry = brain("decks-from-props", "--dry-run").stdout.splitlines()
    assert f'would create deck "{name}" (tags bio deck prv) and add 2 cards' in dry
    assert f'would add 1 card to deck {existing["id"][-8:]} "{shared}" (tags deck)' in dry
    assert not any(tag in line for line in dry if name not in line and shared not in line)
    assert all_cards(api, "/v1/cards")[cards[0]["id"]]["decks"] == []

    run = brain("decks-from-props").stdout.splitlines()
    made = [line for line in run if name in line and shared not in line]
    assert len(made) == 1 and made[0].startswith("created deck ") and made[0].endswith(
        f'"{name}" (tags bio deck prv) and added 2 cards'), run
    assert f'added 1 card to deck {existing["id"][-8:]} "{shared}" (tags deck)' in run
    now = all_cards(api, "/v1/cards")
    deck_id, = now[cards[0]["id"]]["decks"]
    assert now[cards[1]["id"]]["decks"] == [deck_id] and now[other["id"]]["decks"] == [existing["id"]]
    assert now[placed["id"]]["decks"] == [unrelated["id"]] and now[blank["id"]]["decks"] == []
    made = api.ok("GET", f"/v1/nodes/{deck_id}")
    assert (made["kind"], made["title"], made["tags"]) == ("note", name, ["bio", "deck", "prv"])
    assert now[cards[0]["id"]]["props"]["deck"] == name  # left in place
    # The deck hides what all its cards hide: the agents, cleared for prv, see it; the chatbots do not.
    assert deck_id in decks(api, "agents") and deck_id not in decks(api, "chatbots")

    again = brain("decks-from-props").stdout
    assert tag not in again, again
    assert brain("decks-from-props").stdout == again


def test_a_deck_made_from_props_hides_what_any_of_its_cards_hides(api, brain):  # noqa: F811
    tag = f"t{uuid.uuid4().hex[:8]}"
    name = f"Hidden props deck {tag}"
    for n, tags in enumerate((["prv", "bio", "x"], ["own", "bio"], ["bio", "roam"])):
        card(api, f"Hidden props card {n} {tag}", tags=tags, props={"deck": name})
    assert f'would create deck "{name}" (tags bio deck own prv roam) and add 3 cards' in \
        brain("decks-from-props", "--dry-run").stdout.splitlines()
    brain("decks-from-props")
    made, = api.ok("GET", f"/v1/titles?q={tag}&kind=note&tag=deck")["results"]
    assert (made["title"], made["tags"]) == (name, ["bio", "deck", "own", "prv", "roam"])
    for token in ("agents", "chatbots", "notes-reader"):
        assert made["id"] not in decks(api, token), token


def test_decks_from_props_finds_its_deck_by_the_exact_title(api, brain):  # noqa: F811
    tag = f"t{uuid.uuid4().hex[:8]}"
    words = f"one two three four five six seven {tag}"
    name = words + " nine"
    deck = note(api, name, tags=["deck"])
    # Notes whose titles start alike come first in a search for the name: more than a search answers.
    for n in range(201):
        note(api, words, tags=["deck"])
    one = card(api, f"Exact title card {tag}", props={"deck": name})
    assert f'added 1 card to deck {deck["id"][-8:]} "{name}" (tags deck)' in \
        brain("decks-from-props").stdout.splitlines()
    assert all_cards(api, "/v1/cards")[one["id"]]["decks"] == [deck["id"]]
    # Another note tagged deck of the same title is ambiguous: nothing is written for it.
    twin, other = f"Twin deck {tag}", f"Single deck {tag}"
    for _ in range(2):
        note(api, twin, tags=["deck"])
    stuck, fine = card(api, f"Twin card {tag}", props={"deck": twin}), card(api, f"Single card {tag}", props={"deck": other})
    failed = brain("decks-from-props", check=False)
    assert failed.returncode == 1 and "several notes tagged deck are titled" in failed.stderr
    cards = all_cards(api, "/v1/cards")
    assert cards[stuck["id"]]["decks"] == [] and cards[fine["id"]]["decks"] == []
    # Filed by hand, the card no longer waits, and the rest go on.
    brain("deck", "add", failed.stderr.split("(")[1].split(",")[0], stuck["id"])
    assert f'"{other}"' in brain("decks-from-props").stdout


def test_decks_from_props_leaves_out_names_no_note_can_have(api, brain):  # noqa: F811
    tag = f"t{uuid.uuid4().hex[:8]}"
    long, broken, good = f"Long {tag} " + "x" * 1000, f"Broken {tag}\nname", f"Good props deck {tag}"
    cards = {name: card(api, f"Card for {name[:4]} {tag}", props={"deck": name}) for name in (long, broken, good)}
    dry = [line for line in brain("decks-from-props", "--dry-run").stdout.splitlines() if tag in line]
    lines = [line for line in brain("decks-from-props").stdout.splitlines() if tag in line]
    assert dry[0] == f'would create deck "{good}" (tags deck) and add 1 card' and dry[1:] == lines[1:]
    assert lines[0].startswith("created deck ") and lines[0].endswith(f'"{good}" (tags deck) and added 1 card')
    assert f"cannot make a deck titled {json.dumps(long[:40])}...: a title is at most 1000 characters (1 card)" in lines
    assert f"cannot make a deck titled {json.dumps(broken)}: a title is one line (1 card)" in lines
    now = all_cards(api, "/v1/cards")
    assert now[cards[long]["id"]]["decks"] == now[cards[broken]["id"]]["decks"] == []
    assert len(now[cards[good]["id"]]["decks"]) == 1
    skipped = json.loads(brain("--json", "decks-from-props", "--dry-run").stdout)["skipped"]
    assert {(s["title"], tuple(s["cards"])) for s in skipped} >= {(long, (cards[long]["id"],)),
                                                                   (broken, (cards[broken]["id"],))}


def test_migration_014_applies_on_a_database_at_013(cluster, service_config, tmp_path):
    db = "brain_before_reviews"
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    migrations = SRC / "migrations"
    for path in migrations.glob("*.sql"):
        if path.name < "014-":
            shutil.copy(path, tmp_path)
    config = {**service_config, "database": f"host={cluster['sockets']} dbname={db} user=brain",
              "migrations": str(tmp_path)}
    brain_server.migrate(config)
    owner = brain_server.Caller("owner", brain_server.SYSTEM_ACTOR, list(HIDING), "owner")
    agent = brain_server.Caller("agent", brain_server.SYSTEM_ACTOR, ["prv"], "agent")
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, config, owner.actor, owner.clearance, owner.trust, "test")
        cur.execute("SELECT to_regclass('review') AS review")
        assert cur.fetchone()["review"] is None
        cur.execute("INSERT INTO node (kind, title, props, tags, trust) VALUES"
                    " ('flashcard', 'old card', '{\"front\": \"f\", \"back\": \"b\", \"deck\": \"Old\"}', '{}', 'owner'),"
                    " ('flashcard', 'old hidden card', '{\"front\": \"f\", \"back\": \"b\"}', '{own}', 'owner'),"
                    " ('note', 'old deck', '{}', '{}', 'owner') RETURNING id")
        open_card, hidden_card, old_deck = (str(r["id"]) for r in cur.fetchall())
        cur.execute("INSERT INTO edge (src, dst, type, method) VALUES (%s, %s, 'contains', 'manual'),"
                    " (%s, %s, 'contains', 'manual')", (old_deck, open_card, old_deck, hidden_card))

    shutil.copy(migrations / "014-card-reviews.sql", tmp_path)
    brain_server.migrate(config)
    with brain_server.connect(config) as conn, conn.cursor() as cur:
        cur.execute("SELECT name FROM schema_migrations ORDER BY name DESC LIMIT 2")
        assert [r["name"] for r in cur.fetchall()] == ["014-card-reviews.sql", "013-memory-log.sql"]
        brain_server.set_context(cur, config, owner.actor, owner.clearance, owner.trust, "test")
        cur.execute("SELECT description FROM edge_type WHERE name = 'contains'")
        assert cur.fetchone()["description"].endswith(", a deck its cards")
        # Edges written before the migration are memberships.
        assert brain_server.list_decks(cur, owner, {}, {})["decks"][0]["cards"] == 2
        saved = brain_server.add_reviews(cur, owner, {}, {"reviews": [
            {"id": str(uuid.uuid4()), "card": c, "grade": 3, "reviewed_at": "2026-12-16T09:00:00Z"}
            for c in (open_card, hidden_card)]})["reviews"]
        assert [r["cursor"] for r in saved] == ["1", "2"]
        conn.commit()
        brain_server.set_context(cur, config, agent.actor, agent.clearance, agent.trust, "test")
        assert [r["card"] for r in brain_server.list_reviews(cur, agent, {}, {})["reviews"]] == [uuid.UUID(open_card)]
        assert brain_server.list_decks(cur, agent, {}, {})["decks"][0]["cards"] == 1


def test_a_review_token_reads_decks_cards_and_reviews_and_writes_reviews(api):
    tag = f"t{uuid.uuid4().hex[:8]}"
    deck = note(api, f"Review deck {tag}")
    cleared, hidden = card(api, f"Cleared card {tag}", tags=["prv"]), card(api, f"Hidden card {tag}", tags=["own"])
    assert add(api, deck, cleared, hidden).status == 200

    assert decks(api, "reviews")[deck["id"]]["cards"] == 1
    assert set(all_cards(api, f"/v1/decks/{deck['id']}", token="reviews")) == {cleared["id"]}
    assert cleared["id"] in all_cards(api, "/v1/cards", token="reviews")
    sent = review(cleared, 4, duration_ms=1200, mode="flip")
    stored = api.ok("POST", "/v1/reviews", token="reviews", body={"reviews": [sent]})["reviews"]
    assert [(r["id"], r["card"], r["grade"]) for r in stored] == [(sent["id"], cleared["id"], 4)]
    assert [r["id"] for r in reviews_of(api, cleared, token="reviews")] == [sent["id"]]
    assert sent["id"] in {r["id"] for r in all_reviews(api, "reviews")}
    # Clearance holds: a card it does not see is refused as one that does not exist.
    assert api("POST", "/v1/reviews", token="reviews", body={"reviews": [review(hidden)]}).status == 404


def test_a_review_token_is_refused_on_every_other_route(api):
    """Walk the route table, so a route added later is refused by default."""
    assert set(brain_server.REVIEW_ROUTES) <= {handler for _, _, _, handler in brain_server.ROUTES}
    some = card(api, f"Walked card {uuid.uuid4().hex[:8]}")
    for method, template, _, handler in brain_server.ROUTES:
        if handler in brain_server.REVIEW_ROUTES:
            continue
        path = template.replace("{ref}", some["id"])
        reply = api(method, path, token="reviews", body={} if method in ("POST", "PATCH") else None)
        assert reply.status == 403, (method, template, reply.status)
    # Named for the reader: what a review client must never reach.
    for method, path in (("POST", "/v1/nodes"), ("PATCH", f"/v1/nodes/{some['id']}"), ("POST", "/v1/edges"),
                         ("POST", f"/v1/decks/{some['id']}/cards"), ("POST", f"/v1/decks/{some['id']}/cards/remove"),
                         ("GET", "/v1/tasks"), ("POST", "/v1/tasks"), ("GET", "/v1/titles"),
                         ("POST", "/v1/log/lines"), ("GET", "/v1/search?q=x"), ("GET", "/v1/whoami"),
                         ("POST", "/mcp")):
        assert api(method, path, token="reviews", body={} if method != "GET" else None).status == 403, path
    # CalDAV too, which answers outside the route table.
    assert api("PROPFIND", "/dav/tasks/", token="reviews", basic=True, headers={"Depth": "1"}).status == 403


def test_a_deck_reference_names_only_a_deck_the_caller_sees(api):
    """GET /v1/decks/{ref} tells a record that is no deck from no record at
    all as little as it tells a hidden one: 404 alike."""
    tag = f"t{uuid.uuid4().hex[:8]}"
    plain, emptied = note(api, f"Not a deck {tag}"), note(api, f"Emptied deck {tag}")
    hidden_only = note(api, f"Deck of an owner's card {tag}")
    one = card(api, f"Card of a deck {tag}")
    assert add(api, emptied, one).status == 200 and remove(api, emptied, one).status == 200
    assert add(api, hidden_only, card(api, f"Owner's card of a deck {tag}", tags=["own"])).status == 200
    unknown = str(uuid.uuid4())

    def refusal(ref, token):
        reply = api("GET", f"/v1/decks/{ref}", token=token)
        return reply.status, reply.json()["error"].replace(ref, "REF")

    for token in ("owner", "reviews"):
        expected = refusal(unknown, token)
        assert expected[0] == 404
        for record in (plain, emptied, one):
            assert refusal(record["id"], token) == expected, (token, record["title"])
            assert refusal(record["id"][-8:], token) == refusal(unknown[-8:], token), (token, record["title"])
    # A deck whose only card the caller cannot see is no deck to it.
    assert api.ok("GET", f"/v1/decks/{hidden_only['id']}")["deck"]["id"] == hidden_only["id"]
    assert refusal(hidden_only["id"], "reviews") == refusal(unknown, "reviews")
    # Adding a card still makes a deck of any record.
    assert add(api, plain, one).status == 200
    assert set(all_cards(api, f"/v1/decks/{plain['id']}", token="reviews")) == {one["id"]}


def test_a_card_reference_names_only_a_card_the_caller_sees(api):
    """A review, or a card's reviews, of a record that is no flashcard
    answers as one of no record: 404 alike."""
    tag = f"t{uuid.uuid4().hex[:8]}"
    plain = note(api, f"Not a card {tag}")
    unknown = {"id": str(uuid.uuid4())}

    def posted(record):
        reply = api("POST", "/v1/reviews", token="reviews", body={"reviews": [review(record)]})
        return reply.status, reply.json()["error"].replace(record["id"], "REF")

    def listed(ref):
        reply = api("GET", f"/v1/reviews?card={ref}", token="reviews")
        return reply.status, reply.json()["error"].replace(ref, "REF")

    assert posted(unknown)[0] == 404 and posted(plain) == posted(unknown)
    assert listed(unknown["id"])[0] == 404 and listed(plain["id"]) == listed(unknown["id"])
    assert listed(plain["id"][-8:]) == listed(unknown["id"][-8:])
