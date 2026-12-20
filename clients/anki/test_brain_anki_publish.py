"""brain-anki-publish against a fake change feed and a throwaway collection.

Run with Anki's Python library on PYTHONPATH (nix/client-checks.nix does):
python -m pytest clients/anki. Every card here is invented.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import brain_anki_publish as publisher  # noqa: E402
from anki.collection import Collection  # noqa: E402

ID_A = "01a00000-0000-7000-8000-00000000aaaa"


def card(**changes) -> publisher.Flashcard:
    fields = dict(
        node_id=ID_A,
        title="t",
        deck="Ferns",
        card_kind="basic",
        front="Where do ferns grow?",
        back="In shade.",
        extra=None,
        status="active",
        anki_guid=None,
        anki_note_id=None,
        tags=["plants"],
    )
    return publisher.Flashcard(**{**fields, **changes})


def test_the_guid_hash_and_tags_are_computed_as_before():
    # A change to any of these makes every published note new or changed.
    assert publisher.deterministic_guid(ID_A) == "Inl>9=hH;<"
    assert publisher.content_hash(card()) == "45bee4bdd1ad3f3d8cec306dc544ed6b6f0898d28a8085d3b75fe1dfe34bc0de"
    assert publisher.owned_tags(card()) == [
        "nodes",
        "nodes::deck::Ferns",
        "nodes::flashcard",
        "nodes::status::active",
        "nodes::tag::plants",
    ]


def node(node_id, props, deleted_at=None):
    return {"id": node_id, "title": "t", "props": props, "deleted_at": deleted_at}


NODES = [
    node(ID_A, {"front": "Where do ferns grow?", "back": "In shade."}),
    node("01a00000-0000-7000-8000-00000000bbbb", {"front": "Q", "back": "A", "deck": "Ferns"}),
    node("01a00000-0000-7000-8000-00000000cccc", {"front": "Q", "back": "A"}, deleted_at="2026-01-02"),
    node("01a00000-0000-7000-8000-00000000dddd", {"front": "Q", "back": "A", "status": "suspended"}),
    node("01a00000-0000-7000-8000-00000000eeee", {"front": "Q", "back": ""}),
]


def serve(answer):
    """A local HTTP server whose GETs `answer(handler)` handles; its base URL."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            answer(self)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


@pytest.fixture
def feed(tmp_path):
    """A brain that answers /v1/changes with feed.nodes (NODES at first), two to a page."""
    asked = []
    nodes = list(NODES)

    def answer(handler):
        url = urllib.parse.urlsplit(handler.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        asked.append((url.path, query, handler.headers["Authorization"]))
        start = int(query["after"])
        page = nodes[start : start + 2]
        body = json.dumps({"changes": [{"node": n} for n in page], "cursor": str(start + len(page))}).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.end_headers()
        handler.wfile.write(body)

    server, url = serve(answer)
    token = tmp_path / "token"
    token.write_text("test-token\n")
    try:
        yield url, token, asked, nodes
    finally:
        server.shutdown()


def args(url, token, collection, **changes):
    fields = dict(
        collection=str(collection),
        sync_endpoint="http://127.0.0.1:9/",
        sync_username="",
        sync_password_file="",
        notetype=publisher.DEFAULT_NOTETYPE,
        default_deck="Reading",
        status=[],
        dry_run=True,
        brain_url=url,
        brain_token_file=str(token),
        quiet=True,
    )
    return argparse.Namespace(**{**fields, **changes})


def test_the_live_active_complete_cards_are_read_and_a_card_without_a_deck_takes_the_default(feed, tmp_path):
    url, token, asked, _ = feed
    cards = publisher.load_flashcards(args(url, token, tmp_path / "c.anki2"), ["active"])

    assert [(c.node_id[-4:], c.deck) for c in cards] == [("aaaa", "Reading"), ("bbbb", "Ferns")]
    assert all(auth == "Bearer test-token" for _, _, auth in asked)
    assert asked[0][:2] == ("/v1/changes", {"after": "0", "kind": "flashcard", "limit": "200"})


def test_a_dry_run_counts_what_it_would_create_and_changes_nothing(feed, tmp_path):
    url, token, _, _ = feed
    collection = tmp_path / "collection.anki2"
    made = Collection(str(collection))
    publisher.ensure_notetype(made, publisher.DEFAULT_NOTETYPE)
    made.close()

    summary = publisher.publish(args(url, token, collection))

    assert summary["created"] == 2
    assert summary["errors"] == []
    reopened = Collection(str(collection))
    try:
        assert reopened.note_count() == 0
    finally:
        reopened.close()


# A note as the publisher made it before it moved here, for the card ID_A in
# NODES (no deck, no tags), published with a note type and default deck passed
# as a deployment passes them. The guid, hash and tags are what that publisher
# computed for it, as literals.
OLD_NOTETYPE = "Old KB Basic"
OLD_DECK = "Old Deck"
OLD_GUID = "Inl>9=hH;<"
OLD_HASH = "58c7580a70377fc3a9c1896598399443f283978e40f3b22c1ef08f978f9d989e"
OLD_TAGS = ["nodes", "nodes::deck::Old_Deck", "nodes::flashcard", "nodes::status::active"]


def test_a_publish_keeps_a_note_made_before_and_makes_no_duplicate(feed, tmp_path, monkeypatch):
    url, token, _, nodes = feed
    nodes[:] = [NODES[0]]
    collection = tmp_path / "collection.anki2"
    col = Collection(str(collection))
    notetype = publisher.ensure_notetype(col, OLD_NOTETYPE)
    note = col.new_note(notetype)
    note.guid = OLD_GUID
    note["Front"], note["Back"], note["Extra"] = "Where do ferns grow?", "In shade.", ""
    note["SourceNodeId"], note["ContentHash"] = ID_A, OLD_HASH
    note.tags = list(OLD_TAGS)
    col.add_note(note, col.decks.add_normal_deck_with_name(OLD_DECK).id)
    note_id = note.id
    col.close()
    # The sync server is not part of this test.
    monkeypatch.setattr(publisher, "sync_login", lambda col, args: None)
    monkeypatch.setattr(publisher, "pull_from_server", lambda col, auth: (auth, "normal"))
    monkeypatch.setattr(publisher, "push_to_server", lambda col, auth: None)
    password = tmp_path / "password"
    password.write_text("x")
    run = args(
        url, token, collection, dry_run=False, notetype=OLD_NOTETYPE, default_deck=OLD_DECK,
        sync_username="someone", sync_password_file=str(password),
    )

    summary = publisher.publish(run)

    assert (summary["created"], summary["updated"], summary["skipped"]) == (0, 0, 1)
    col = Collection(str(collection))
    try:
        assert list(col.find_notes("")) == [note_id]
        kept = col.get_note(note_id)
        assert kept.guid == OLD_GUID
        assert kept["ContentHash"] == OLD_HASH
        assert sorted(kept.tags) == OLD_TAGS
        assert [col.decks.name(c.did) for c in kept.cards()] == [OLD_DECK]
    finally:
        col.close()


@pytest.mark.parametrize("missing", ["sync_username", "sync_password_file"])
def test_a_publish_that_syncs_needs_both_credentials_before_it_reads_or_opens_anything(feed, tmp_path, missing):
    url, token, asked, _ = feed
    password = tmp_path / "password"
    password.write_text("x")
    collection = tmp_path / "collection.anki2"
    given = {"sync_username": "someone", "sync_password_file": str(password), missing: ""}

    with pytest.raises(RuntimeError, match="--sync-username and --sync-password-file"):
        publisher.publish(args(url, token, collection, dry_run=False, **given))
    assert asked == []
    assert not collection.exists()


def test_the_token_is_not_sent_on_to_where_a_redirect_points(feed, tmp_path):
    url, token, _, _ = feed
    elsewhere = []

    def other(handler):
        elsewhere.append(handler.headers["Authorization"])
        body = json.dumps({"changes": [], "cursor": "0"}).encode()
        handler.send_response(200)
        handler.end_headers()
        handler.wfile.write(body)

    other_server, other_url = serve(other)

    def redirect(handler):
        handler.send_response(302)
        handler.send_header("Location", other_url + handler.path)
        handler.end_headers()

    redirecting, redirect_url = serve(redirect)
    try:
        assert publisher.load_flashcards(args(redirect_url, token, tmp_path / "c.anki2"), ["active"]) == []
    finally:
        redirecting.shutdown()
        other_server.shutdown()
    assert elsewhere == [None]


@pytest.mark.parametrize("content", ["", "\n", "test-token\nsecret-part\n", "test-token\rsecret-part"])
def test_a_token_file_that_is_not_one_line_is_refused_without_its_content(feed, tmp_path, content):
    url, token, asked, _ = feed
    token.write_text(content)

    with pytest.raises(RuntimeError) as refused:
        publisher.load_flashcards(args(url, token, tmp_path / "c.anki2"), ["active"])
    assert str(refused.value) == "the brain token file must hold one non-empty line"
    assert "secret" not in repr(refused.value.__cause__) + repr(refused.value.__context__)
    assert asked == []
