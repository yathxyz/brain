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


def test_a_note_keeps_its_guid_hash_and_tags():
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


@pytest.fixture
def feed(tmp_path):
    """A brain that answers /v1/changes with NODES, two to a page, for one token."""
    asked = []

    class Feed(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(url.query))
            asked.append((url.path, query, self.headers["Authorization"]))
            start = int(query["after"])
            page = NODES[start : start + 2]
            body = json.dumps(
                {"changes": [{"node": n} for n in page], "cursor": str(start + len(page))}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Feed)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    token = tmp_path / "token"
    token.write_text("test-token\n")
    try:
        yield f"http://127.0.0.1:{server.server_port}", token, asked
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
    url, token, asked = feed
    cards = publisher.load_flashcards(args(url, token, tmp_path / "c.anki2"), ["active"])

    assert [(c.node_id[-4:], c.deck) for c in cards] == [("aaaa", "Reading"), ("bbbb", "Ferns")]
    assert all(auth == "Bearer test-token" for _, _, auth in asked)
    assert asked[0][:2] == ("/v1/changes", {"after": "0", "kind": "flashcard", "limit": "200"})


def test_a_dry_run_counts_what_it_would_create_and_changes_nothing(feed, tmp_path):
    url, token, _ = feed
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


def test_a_publish_that_syncs_needs_a_user_name_and_a_password_file(feed, tmp_path):
    url, token, _ = feed
    with pytest.raises(RuntimeError, match="--sync-username and --sync-password-file"):
        publisher.publish(args(url, token, tmp_path / "collection.anki2", dry_run=False))
