"""The review schedule (docs/API.md §14): FSRS-6 against the values
open-spaced-repetition publishes, and GET /v1/due, its MCP tools and
brain due, which answer from the review log."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest

import brain_schedule
from test_cli import brain  # noqa: F401  (the command-line fixture)
from test_decks import add, card, decks, note, remove, review, reviews_of
from test_notes import mcp

DAY = 86400
START = datetime(2022, 11, 29, 12, 30, tzinfo=timezone.utc)


def test_the_published_intervals():
    """py-fsrs tests/test_basic.py, test_review_card, and ts-fsrs FSRS-6.test.ts,
    ivl_history: each review made when the one before it brought the card back.
    A 0 there is a learning step, which only again has here."""
    grades = (3, 3, 3, 3, 3, 3, 1, 1, 3, 3, 3, 3, 3)
    published = (0, 2, 11, 46, 163, 498, 0, 0, 2, 4, 7, 12, 21)
    schedule, at = brain_schedule.Schedule(), START
    for grade, days in zip(grades, published):
        schedule = schedule.graded(grade, at)
        assert schedule.interval == (timedelta(days=days) if days else
                                     timedelta(minutes=10) if grade == 1 else timedelta(days=2))
        at += timedelta(days=days) if days else timedelta(minutes=10)
    assert (schedule.reps, schedule.lapses, schedule.state) == (13, 1, "review")


def test_the_published_memory_states():
    # py-fsrs test_memo_state and ts-fsrs "memory state[short-term]", from fsrs-rs.
    memory = None
    for grade, days in zip((1, 3, 3, 3, 3, 3), (0, 0, 1, 3, 8, 21)):
        memory = brain_schedule.remember(memory, grade, days)
    assert memory == pytest.approx((53.62691, 6.3574867), abs=1e-4)
    # ts-fsrs "first repeat".
    first = [brain_schedule.remember(None, grade, 0) for grade in (1, 2, 3, 4)]
    assert [s for s, _ in first] == [0.212, 1.2931, 2.3065, 8.2956]
    assert [d for _, d in first] == pytest.approx([6.4133, 5.11217071, 2.11810397, 1], abs=1e-8)


def test_hard_easy_and_lapses_as_py_fsrs_computes_them():
    """Worked out with py-fsrs (commit cb8b14e, no learning steps, no fuzz):
    the published tests grade nothing hard or easy after the first review."""
    expected = [(1.2931, 5.112171, 1), (4.546029, 5.102287, 5), (23.704744, 3.450928, 24), (2.206761, 7.832593, None),
                (2.206761, 8.546403, 2), (4.106632, 9.020263, 4), (11.545198, 8.678108, 12), (36.319462, 8.664659, 36)]
    schedule, at = brain_schedule.Schedule(), START
    for (grade, days), (stability, difficulty, interval) in zip(
            ((2, 0), (3, 1), (4, 4), (1, 30), (2, 0), (2, 3), (4, 5), (3, 60)), expected):
        at += timedelta(days=days)
        schedule = schedule.graded(grade, at)
        assert schedule.memory == pytest.approx((stability, difficulty), abs=1e-6)
        assert schedule.interval == (timedelta(days=interval) if interval else timedelta(minutes=10))


def test_an_interval_ends_somewhere():
    schedule, at = brain_schedule.Schedule(), START
    for _ in range(12):
        schedule = schedule.graded(4, at)
        at = schedule.due
    assert schedule.interval == timedelta(days=36500)
    for _ in range(200):
        schedule = schedule.graded(1, schedule.last + timedelta(days=1))
    assert schedule.memory[0] >= 0.001 and schedule.graded(3, schedule.due).interval == timedelta(days=1)


def ago(**span):
    return (datetime.now(timezone.utc) - timedelta(**span)).isoformat().replace("+00:00", "Z")


def zone_where_it_is(hour):
    """A time zone in which the clock stands in that hour now."""
    ahead = (hour - datetime.now(timezone.utc).hour + 11) % 24 - 11
    return f"Etc/GMT{-ahead:+d}"


def deck_of(api, *names):
    tag = f"t{uuid.uuid4().hex[:8]}"
    deck, cards = note(api, f"Due deck {tag}"), [card(api, f"{name} {tag}") for name in names]
    assert add(api, deck, *cards).status == 200
    return deck, cards


def send(api, one, *made, token="owner"):
    """Reviews of a card, each (grade, when), in the order brain is to receive them."""
    return api.ok("POST", "/v1/reviews", token=token, body={"reviews": [
        review(one, grade, reviewed_at=at) for grade, at in made]})["reviews"]


def due(api, *of, token="owner", **query):
    query = urlencode({"deck": [d["id"] for d in of], **query}, doseq=True)
    return api.ok("GET", f"/v1/due?{query}", token=token)


def ids(answer):
    return [c["id"] for c in answer["cards"]]


def test_a_new_card(api):
    deck, (one,) = deck_of(api, "New card")
    out = due(api, deck)
    assert out["counts"] == {"due": 0, "new": 1, "learning": 0, "reviewed_today": 0, "total": 1}
    assert out["now"].endswith("Z") and out.keys() == {"now", "counts", "cards"}
    assert out["cards"] == [{
        "id": one["id"], "front": one["title"], "back": "an answer", "extra": None,
        "decks": [{"id": deck["id"], "title": deck["title"]}], "state": "new", "due_at": None,
        "last_reviewed_at": None, "reps": 0, "lapses": 0, "next": {"1": 600, "2": DAY, "3": 2 * DAY, "4": 8 * DAY}}]


def test_the_order_and_the_counts(api):
    deck, (new, later, slightly, very, learning, waiting, second) = deck_of(
        api, "New", "Not due", "Slightly overdue", "Very overdue", "Learning", "Learning, not due", "New too")
    send(api, later, (3, ago(days=1)))  # back after 2 days
    send(api, slightly, (4, ago(days=11)))  # 8 days: 3 days over, less than half its interval
    send(api, very, (2, ago(days=3)))  # 1 day: 2 days over, twice its interval
    send(api, learning, (1, ago(minutes=11)))
    send(api, waiting, (1, ago(minutes=5)))
    zone = zone_where_it_is(12)
    out = due(api, deck, tz=zone)
    # The two cards first graded today take two of the day's ten.
    assert ids(out) == [c["id"] for c in (learning, very, slightly, new, second)]
    assert [c["state"] for c in out["cards"]] == ["learning", "review", "review", "new", "new"]
    assert out["counts"] == {"due": 2, "new": 2, "learning": 1, "reviewed_today": 2, "total": 7}
    # The counts are of all that is due, whatever the limit.
    short = due(api, deck, tz=zone, limit=2)
    assert ids(short) == [learning["id"], very["id"]] and short["counts"] == out["counts"]
    for new_a_day, left in ((0, 0), (2, 0), (3, 1), (4, 2)):
        out = due(api, deck, tz=zone, new=new_a_day)
        assert out["counts"]["new"] == left and ids(out)[3:] == [new["id"], second["id"]][:left]


def test_new_cards_started_in_another_deck_do_not_count(api):
    deck, cards = deck_of(api, "One", "Two")
    other, (started,) = deck_of(api, "Started elsewhere")
    send(api, started, (3, ago(minutes=1)))
    zone = zone_where_it_is(12)
    assert due(api, deck, tz=zone, new=1)["counts"]["new"] == 1
    both = due(api, deck, other, tz=zone, new=1)
    assert both["counts"]["new"] == 0 and both["counts"]["total"] == 3
    # A card in both decks comes once, with both.
    assert add(api, other, cards[0]).status == 200
    shared = due(api, deck, other, tz=zone, new=9)["cards"]
    assert sorted(c["id"] for c in shared) == sorted(c["id"] for c in cards)
    assert [d["id"] for d in shared[0]["decks"]] == [
        d["id"] for d in sorted((deck, other), key=lambda d: (d["title"], d["id"]))]


def test_a_day_is_the_callers(api):
    deck, (started, new) = deck_of(api, "Started", "Not started")
    send(api, started, (3, ago(hours=3)))
    today, yesterday = due(api, deck, tz=zone_where_it_is(12), new=1), due(api, deck, tz=zone_where_it_is(1), new=1)
    assert (today["counts"]["reviewed_today"], ids(today)) == (1, [])
    assert (yesterday["counts"]["reviewed_today"], ids(yesterday)) == (0, [new["id"]])


def test_undo_suspend_and_bury(api):
    deck, (one,) = deck_of(api, "Taken back")
    noon = zone_where_it_is(12)

    def after(grade, at=None):
        send(api, one, (grade, at or ago(seconds=1)))
        return due(api, deck, tz=noon)

    send(api, one, (4, ago(days=20)), (3, ago(days=10)))
    assert due(api, deck)["counts"]["due"] == 0  # good after 10 days: back in more than 10
    assert after(0)["cards"][0]["next"]["1"] == 600
    entry = due(api, deck)["cards"][0]
    assert (entry["reps"], entry["state"]) == (1, "review")
    assert after(0)["cards"][0]["state"] == "new"  # the second undo takes the first review
    assert after(0)["cards"][0]["reps"] == 0  # nothing left to take back

    send(api, one, (2, ago(days=5)))
    assert after(-1)["counts"] == {"due": 0, "new": 0, "learning": 0, "reviewed_today": 0, "total": 1}
    assert after(0)["counts"]["due"] == 1  # a suspension is taken back too
    after(-1)
    assert after(-2, ago(days=2))["cards"] == []  # still suspended: a burial grades nothing
    send(api, one, (1, ago(minutes=20)))
    out = due(api, deck, tz=noon)["cards"][0]
    assert (out["state"], out["reps"], out["lapses"]) == ("learning", 2, 1)

    assert after(-2)["cards"] == []
    assert after(0)["counts"]["learning"] == 1
    # Buried three hours ago: today where it is noon, yesterday where it is one.
    send(api, one, (-2, ago(hours=3)))
    assert due(api, deck, tz=noon)["cards"] == []
    assert ids(due(api, deck, tz=zone_where_it_is(1))) == [one["id"]]


def test_reviews_count_in_the_order_received_and_never_from_the_future(api):
    deck, (one, two) = deck_of(api, "Out of order", "From the future")
    send(api, one, (1, ago(days=3)), (3, ago(days=9)))
    entry = due(api, deck)["cards"][0]
    # Good was received last, so the card is in review, last reviewed 9 days ago.
    assert entry["state"] == "review" and entry["last_reviewed_at"][:10] == ago(days=9)[:10]
    send(api, two, (1, "9999-12-31T23:59:59Z"))
    assert due(api, deck, new=0)["counts"]["total"] == 2
    saved = json.loads(mcp(api, "brain_review", card=two["id"], grade=3)[1])["card"]
    assert saved["last_reviewed_at"] <= due(api, deck)["now"] and saved["due_at"] > saved["last_reviewed_at"]


def test_what_a_caller_sees_and_may_ask(api):
    deck, (open_card, hidden) = deck_of(api, "Open", "Hidden")
    api.ok("PATCH", f"/v1/nodes/{hidden['id']}", body={"add_tags": ["own"]})
    secret_deck = note(api, "The owner's deck of an open card", tags=["own"])
    assert add(api, secret_deck, open_card).status == 200
    seen = due(api, deck, token="reviews")
    assert ids(seen) == [open_card["id"]] and seen["counts"]["total"] == 1
    assert [d["id"] for d in seen["cards"][0]["decks"]] == [deck["id"]]
    assert due(api, deck, token="reader")["counts"]["total"] == 2
    for token in ("tasks", "notes", "projector"):
        assert api("GET", "/v1/due", token=token).status == 403
    assert api("GET", f"/v1/due?deck={secret_deck['id']}", token="reviews").status == 404
    assert api("GET", f"/v1/due?deck={open_card['id']}").status == 404  # a card, no deck
    assert ids(due(api, {"id": deck["id"][-8:]}, token="reviews")) == [open_card["id"]]
    for bad in ("limit=0", "limit=101", "limit=x", "new=-1", "new=x", "tz=Nowhere", "deck=nope"):
        assert api("GET", f"/v1/due?{bad}").status == 400, bad
    # A deleted card is not due, and a card out of the deck is not the deck's.
    api.ok("PATCH", f"/v1/nodes/{hidden['id']}", body={"deleted": True})
    assert ids(due(api, deck)) == [open_card["id"]]
    assert remove(api, deck, open_card).status == 200
    assert api("GET", f"/v1/due?deck={deck['id']}").status == 404


def test_every_card_without_a_deck(module_api):
    loose, (one,) = card(module_api, "In no deck", props={"extra": "a hint"}), deck_of(module_api, "In a deck")[1]
    out = due(module_api)
    assert ids(out) == [loose["id"], one["id"]] and out["counts"]["total"] == 2
    assert out["cards"][0]["decks"] == [] and out["cards"][0]["extra"] == "a hint"


def test_the_mcp_tools(api):
    deck, (one, two) = deck_of(api, "MCP card", "MCP card two")
    tools = {t["name"]: t for t in api.ok("POST", "/mcp", token="agents", body={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
    assert [tools[f"brain_{name}"]["annotations"]["readOnlyHint"] for name in ("decks", "due", "review")] == [
        True, True, False]
    listed = json.loads(mcp(api, "brain_decks")[1])["decks"]
    assert {d["id"]: d["cards"] for d in listed} == {k: d["cards"] for k, d in decks(api, "agents").items()}

    def asked(**args):
        failed, text = mcp(api, "brain_due", **args)
        assert not failed, text
        return json.loads(text)

    zone = zone_where_it_is(12)
    out = asked(decks=[deck["id"]], tz=zone, limit=1)
    assert {**out, "now": ""} == {**due(api, deck, tz=zone, limit=1), "now": ""} and ids(out) == [one["id"]]
    assert asked(decks=[], limit=1)["counts"]["total"] == asked(limit=1)["counts"]["total"] > 2
    for bad in ({"decks": deck["id"]}, {"decks": [7]}, {"limit": 101}, {"new": -1}, {"tz": "Nowhere"},
                {"decks": [str(uuid.uuid4())]}):
        assert mcp(api, "brain_due", **bad)[0], bad

    failed, text = mcp(api, "brain_review", card=one["id"][-8:], grade=3, duration_ms=900, mode="page")
    assert not failed, text
    out = json.loads(text)
    assert (out["review"]["card"], out["review"]["grade"], out["review"]["mode"]) == (one["id"], 3, "page")
    assert (out["card"]["id"], out["card"]["state"], out["card"]["reps"]) == (one["id"], "review", 1)
    assert out["card"]["next"].keys() == {"1", "2", "3", "4"} and out["card"]["front"] == one["title"]
    waited = datetime.fromisoformat(out["card"]["due_at"]) - datetime.fromisoformat(out["card"]["last_reviewed_at"])
    assert waited == timedelta(days=2)  # what brain_due said good would give
    assert ids(asked(decks=[deck["id"]], tz=zone)) == [two["id"]]

    # A retry with its id stores nothing twice, with or without the time.
    for extra in ({}, {"reviewed_at": "2026-12-01T10:00:00.5+01:00"}):
        sent = {"card": two["id"], "grade": 1, "id": str(uuid.uuid4()), **extra}
        first, again = (json.loads(mcp(api, "brain_review", **sent)[1]) for _ in range(2))
        assert "existing" not in first["review"] and again["review"].pop("existing") is True
        assert again["review"] == first["review"] and again["card"]["reps"] == first["card"]["reps"]
    assert len(reviews_of(api, two)) == 2
    assert mcp(api, "brain_review", **{**sent, "grade": 2})[0]

    suspended = json.loads(mcp(api, "brain_review", card=two["id"], grade=-1)[1])["card"]
    assert suspended["due_at"] is None and suspended["reps"] == 2
    buried = json.loads(mcp(api, "brain_review", card=one["id"], grade=0)[1])["card"]
    assert buried["state"] == "new" and buried["due_at"] is None
    buried = json.loads(mcp(api, "brain_review", card=one["id"], grade=-2)[1])["card"]
    assert buried["due_at"].endswith("T00:00:00Z") and buried["due_at"] > ago()
    for bad in ({"card": one["id"]}, {"grade": 3}, {"card": one["id"], "grade": 5}, {"card": deck["id"], "grade": 3},
                {"card": one["id"], "grade": 3, "id": "x"}, {"card": one["id"], "grade": 3, "reviewed_at": "now"}):
        assert mcp(api, "brain_review", **bad)[0], bad
    # Tools reach what the token sees.
    hidden = card(api, "The owner's MCP card", tags=["own"])
    assert mcp(api, "brain_review", card=hidden["id"], grade=3)[0]


def test_the_command_line(api, brain):  # noqa: F811
    deck, (one, two) = deck_of(api, "CLI due card", "CLI new card")
    send(api, one, (2, ago(days=3)))
    lines = brain("due", "--deck", deck["id"], "--tz", zone_where_it_is(12)).stdout.splitlines()
    assert lines[0] == "1 review due, 0 learning, 1 new; 0 of 2 cards reviewed today"
    assert lines[1] == f"{one['id'][-8:]}  review    {one['title']}  [{deck['title']}]"
    assert lines[2].startswith("    again 10m  hard ") and "(due 20" in lines[2]
    assert lines[3:] == [f"{two['id'][-8:]}  new       {two['title']}  [{deck['title']}]",
                         "    again 10m  hard 1d  good 2d  easy 8d"]
    other, (third,) = deck_of(api, "CLI other card")
    raw = json.loads(brain("--json", "due", "--deck", deck["id"], "--deck", other["id"], "-n", "1", "--new", "0").stdout)
    assert ids(raw) == [one["id"]] and raw["counts"]["total"] == 3
    assert brain("due", "-n", "101", check=False).returncode == 1
