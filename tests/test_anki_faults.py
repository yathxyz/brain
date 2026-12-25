"""Faults that a hunt found in the way from brain to Anki (0.25.0): the publisher
of clients/anki reads a real service. Needs Anki's Python library on PYTHONPATH
(nix/tests.nix gives it) and is skipped without it."""

import argparse
import html
import re

import pytest

from conftest import SRC


@pytest.fixture
def anki(service, cluster, api, tmp_path, monkeypatch):
    """Publishes brain's flashcards into a throwaway collection, without a sync server."""
    collection = pytest.importorskip("anki.collection")
    monkeypatch.syspath_prepend(str(SRC.parent / "clients" / "anki"))
    import brain_anki_publish as publisher

    monkeypatch.setattr(publisher, "sync_login", lambda col, args: None)
    monkeypatch.setattr(publisher, "pull_from_server", lambda col, auth: (auth, "normal"))
    monkeypatch.setattr(publisher, "push_to_server", lambda col, auth: None)
    path = tmp_path / "collection.anki2"
    made = []

    class Anki:
        def card(self, front, back="Shade.", **props):
            made.append(api.ok("POST", "/v1/nodes", token="agents", body={
                "kind": "flashcard", "title": "Invented card", "props": {"front": front, "back": back, **props}})["id"])
            return made[-1]

        def publish(self):
            return publisher.publish(argparse.Namespace(
                collection=str(path), sync_endpoint="", sync_username="x", sync_password_file="x", dry_run=False,
                notetype=publisher.DEFAULT_NOTETYPE, default_deck="Invented", status=[], brain_url=service,
                brain_token_file=str(cluster["root"] / "agents.token"), quiet=True))

        def shown(self, nid):
            """What the card's two sides say on the screen."""
            col = collection.Collection(str(path))
            try:
                [cid] = col.find_cards(f"SourceNodeId:{nid}")
                side = re.sub(r"<style>.*?</style>", "", col.get_card(cid).answer(), flags=re.DOTALL)
                return html.unescape(re.sub(r"<[^>]*>", "", re.sub(r"<(?:br|hr)[^>]*>", "\n", side)))
            finally:
                col.close()

    yield Anki()
    for nid in made:
        # The odd props go too: a deleted card with odd tags stops the publisher as a live one does.
        api.ok("PATCH", f"/v1/nodes/{nid}", body={"deleted": True, "unset_props": ["extra", "deck", "tags"]})


def test_a_deleted_odd_card_does_not_stop_the_others(anki, api):
    """Deleting the odd card does not help: Anki gets no new cards until its tags are repaired too."""
    api.ok("PATCH", f"/v1/nodes/{anki.card('A deleted odd card', tags=7)}", body={"deleted": True})
    good = anki.card("Where does moss grow?")
    anki.publish()
    assert "Where does moss grow?" in anki.shown(good)


@pytest.mark.parametrize("props", [{"extra": ["see", "ferns"]}, {"deck": 7}, {"tags": 7}])
def test_one_odd_card_does_not_stop_the_others(anki, props):
    """One card whose extra text, deck or tags an agent wrote in another form, and no card reaches Anki any more."""
    anki.card("An odd invented card", **props)
    good = anki.card("Where do ferns grow?")
    anki.publish()
    assert "Where do ferns grow?" in anki.shown(good)


def test_a_card_says_in_anki_what_it_says_in_brain(anki):
    """`<int>` in a card's text is taken for an HTML tag, so the word is missing on the card in Anki."""
    nid = anki.card("What does vector<int> hold?", back="Whole numbers")
    anki.publish()
    assert "What does vector<int> hold?" in anki.shown(nid)


@pytest.mark.parametrize("cards", [[{"front": "Wo wächst Farn?"}],
                                   [{"front": "First?", "deck": "Ferns"}, {"front": "Second?", "deck": "ferns"}]])
def test_a_second_publish_changes_nothing(anki, cards):
    """A card with an accent typed as two characters, or in a deck written once with a capital and once without, is
    written anew at every publish."""
    for card in cards:
        anki.card(**card)
    anki.publish()
    assert anki.publish()["updated"] == 0


def test_an_odd_note_id_does_not_stop_the_others(anki):
    odd = anki.card("Which card has an odd id?", anki_note_id={"odd": 1})
    anki.publish()
    assert "odd id" in anki.shown(odd)


@pytest.mark.parametrize("props", [{"anki_guid": 7}, {"front": 7}], ids=["guid", "front"])
def test_a_card_changed_into_an_odd_one_does_not_stop_the_others(anki, api, props):
    """`front` is checked when a card is made, not when it is changed; a number there stops every card."""
    nid = anki.card("Changed later")
    api.ok("PATCH", f"/v1/nodes/{nid}", body={"set_props": props})
    good = anki.card("Where does the fern sleep?")
    try:
        anki.publish()
        assert "Where does the fern sleep?" in anki.shown(good)
    finally:
        api.ok("PATCH", f"/v1/nodes/{nid}", body={"set_props": {"front": "Changed back"}, "unset_props": ["anki_guid"]})


def test_tags_given_as_one_text_are_not_one_tag_a_letter(anki):
    """`tags: "fern"` on a card becomes the four tags f, e, r and n in Anki, without an error."""
    import brain_anki_publish as publisher

    seen = []
    keep = publisher.owned_tags
    anki.card("Tagged with a text", tags="fern")
    publisher.owned_tags = lambda card: seen.extend(keep(card)) or keep(card)
    try:
        anki.publish()
    finally:
        publisher.owned_tags = keep
    assert "nodes::tag::f" not in seen


@pytest.mark.parametrize("front", ["<b>Fern</b> or moss?", "First line<br>second line", '<img src="fern.png"> What?'])
def test_formatting_in_a_card_stays_formatting(anki, front):
    """A card written with Anki's HTML shows bold letters and pictures, not the tags."""
    nid = anki.card(front)
    anki.publish()
    assert "<" not in anki.shown(nid)
