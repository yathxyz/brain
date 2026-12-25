#!/usr/bin/env python3
"""Publish brain's flashcards into Anki via the sync protocol.

The publisher maintains its own replica collection and syncs it against the
anki-sync-server like any other client. It never mutates the server's live
collection file and never performs a full upload, so other clients (phone)
keep normal-syncing and their review history is never at risk.

It only reads brain (the change feed, with an agent token): whether a note is
up to date is known from the content hash the note itself carries, so nothing
is written back. A card imported from nodes keeps its Anki guid in props, so
its note is updated, never made again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from anki import sync_pb2
from anki.collection import Collection
from anki.notes import NoteId
from anki.utils import base91


DEFAULT_COLLECTION = "/var/lib/brain-anki-publish/collection.anki2"
DEFAULT_NOTETYPE = "brain Basic"
DEFAULT_DECK = "brain"
DEFAULT_SYNC_ENDPOINT = "http://127.0.0.1:27701/"
FIELDS = ["Front", "Back", "Extra", "SourceNodeId", "ContentHash"]
SYNC_RESPONSE = sync_pb2.SyncCollectionResponse


@dataclass
class Flashcard:
    node_id: str
    title: str | None
    deck: str
    card_kind: str
    front: str
    back: str
    extra: str | None
    status: str
    anki_guid: str | None
    anki_note_id: str | None
    tags: list[str]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publish brain's flashcards into an Anki collection.")
    parser.add_argument(
        "--collection",
        default=os.environ.get("ANKI_COLLECTION", DEFAULT_COLLECTION),
        help="Path to the publisher's replica collection.anki2 (created on demand).",
    )
    parser.add_argument(
        "--sync-endpoint",
        default=os.environ.get("ANKI_SYNC_ENDPOINT", DEFAULT_SYNC_ENDPOINT),
        help="Anki sync server endpoint to sync the replica against.",
    )
    parser.add_argument(
        "--sync-username",
        default=os.environ.get("ANKI_SYNC_USERNAME", ""),
        help="Sync server username.",
    )
    parser.add_argument(
        "--sync-password-file",
        default=os.environ.get("ANKI_SYNC_PASSWORD_FILE", ""),
        help="File containing the sync server password.",
    )
    parser.add_argument(
        "--notetype",
        default=os.environ.get("ANKI_NOTETYPE", DEFAULT_NOTETYPE),
        help="Anki notetype to own/create for basic cards.",
    )
    parser.add_argument(
        "--default-deck",
        default=os.environ.get("ANKI_DEFAULT_DECK", DEFAULT_DECK),
        help="Deck used when a flashcard has no deck.",
    )
    parser.add_argument(
        "--status",
        action="append",
        default=[],
        help="Status to publish. May be repeated. Defaults to active.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be created or updated in an existing collection, changing and syncing nothing.",
    )
    parser.add_argument("--brain-url", default=os.environ.get("BRAIN_URL", "http://127.0.0.1:7676"))
    parser.add_argument(
        "--brain-token-file",
        default=os.environ.get("BRAIN_TOKEN_FILE", ""),
        help="File holding a brain token that sees the flashcards to publish.",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress JSON summary output.")
    return parser.parse_args()


def brain_get(args: argparse.Namespace, path: str, query: dict[str, Any]) -> dict[str, Any]:
    token = Path(args.brain_token_file).read_text(encoding="utf-8").strip()
    # An error naming the header would print the token: say only what is wrong.
    if not token or "\n" in token or "\r" in token:
        raise RuntimeError("the brain token file must hold one non-empty line")
    url = args.brain_url.rstrip("/") + path + "?" + urllib.parse.urlencode(query)
    request = urllib.request.Request(url)
    # Unredirected: a redirect, to another host or from https to http, does not carry it.
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=60) as answer:
        return json.loads(answer.read())


def odd_prop(props: dict[str, Any]) -> str | None:
    """What of a card's props is not as Anki needs it."""
    for name in ("deck", "card_kind", "front", "back", "extra", "status", "anki_guid"):
        if not isinstance(props.get(name) or "", str):
            return f"{name} must be text"
    tags = props.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return "tags must be a list of texts"
    return None


def load_flashcards(args: argparse.Namespace, statuses: list[str], errors: list | None = None) -> list[Flashcard]:
    """Every live flashcard in brain, as it is now: the change feed from its start (it is never pruned).
    A card that cannot be published goes to ERRORS."""
    nodes: dict[str, dict[str, Any]] = {}
    cursor = "0"
    while True:
        page = brain_get(args, "/v1/changes", {"after": cursor, "kind": "flashcard", "limit": 200})
        for change in page["changes"]:
            nodes[change["node"]["id"]] = change["node"]
        if not page["changes"]:
            break
        cursor = page["cursor"]
    cards = []
    for node in nodes.values():
        props = node["props"] or {}
        if node["deleted_at"]:
            continue
        if odd := odd_prop(props):
            if errors is not None:
                errors.append({"node_id": node["id"], "error": odd})
            continue
        card = Flashcard(
            node_id=node["id"],
            title=node["title"],
            deck=props.get("deck") or args.default_deck,
            card_kind=props.get("card_kind") or "basic",
            front=props.get("front") or "",
            back=props.get("back") or "",
            extra=props.get("extra"),
            status=props.get("status") or "active",
            anki_guid=props.get("anki_guid"),
            anki_note_id=props.get("anki_note_id"),
            tags=list(props.get("tags") or []),
        )
        if card.status in statuses and card.front and card.back:
            cards.append(card)
    return sorted(cards, key=lambda c: c.node_id)


def canonical_payload(card: Flashcard) -> dict[str, str]:
    return {
        "deck": card.deck,
        "card_kind": card.card_kind,
        "front": card.front,
        "back": card.back,
        "extra": card.extra or "",
        "status": card.status,
    }


def content_hash(card: Flashcard) -> str:
    payload = json.dumps(canonical_payload(card), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def deterministic_guid(node_id: str) -> str:
    digest = hashlib.sha256(f"brain:{node_id}".encode("utf-8")).digest()
    return base91(int.from_bytes(digest[:8], "big"))


def clean_tag(value: str) -> str:
    tag = re.sub(r"[^A-Za-z0-9_:-]+", "_", value.strip())
    tag = re.sub(r"_+", "_", tag).strip("_:")
    return tag[:120]


def owned_tags(card: Flashcard) -> list[str]:
    raw = [
        "nodes",
        "nodes::flashcard",
        f"nodes::deck::{card.deck}",
        f"nodes::status::{card.status}",
    ]
    raw.extend(f"nodes::tag::{tag}" for tag in card.tags)
    return sorted({tag for item in raw if (tag := clean_tag(item))})


def merge_tags(existing: list[str], desired_owned: list[str]) -> list[str]:
    kept = [tag for tag in existing if tag != "nodes" and not tag.startswith("nodes::")]
    return sorted(set(kept) | set(desired_owned))


def same_tags(note, card: Flashcard) -> bool:
    """Anki spells a tag as it first saw it, so capitals make no difference."""
    return sorted(map(str.lower, note.tags)) == sorted({t.lower() for t in merge_tags(note.tags, owned_tags(card))})


def ensure_notetype(col: Collection, name: str):
    notetype = col.models.by_name(name)
    changed = False

    if notetype is None:
        notetype = col.models.new(name)
        for field_name in FIELDS:
            col.models.add_field(notetype, col.models.new_field(field_name))
        template = col.models.new_template("Card 1")
        template["qfmt"] = "{{Front}}"
        template["afmt"] = "{{FrontSide}}<hr id=answer>{{Back}}{{#Extra}}<hr>{{Extra}}{{/Extra}}"
        col.models.add_template(notetype, template)
        notetype["css"] = """
.card {
  font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 20px;
  line-height: 1.45;
  text-align: left;
  color: #111;
  background: #fff;
}
""".strip()
        col.models.add_dict(notetype)
        return col.models.by_name(name)

    existing_fields = set(col.models.field_names(notetype))
    for field_name in FIELDS:
        if field_name not in existing_fields:
            col.models.add_field(notetype, col.models.new_field(field_name))
            changed = True

    template = None
    for candidate in notetype["tmpls"]:
        if candidate["name"] == "Card 1":
            template = candidate
            break
    if template is None:
        template = col.models.new_template("Card 1")
        col.models.add_template(notetype, template)
        changed = True

    qfmt = "{{Front}}"
    afmt = "{{FrontSide}}<hr id=answer>{{Back}}{{#Extra}}<hr>{{Extra}}{{/Extra}}"
    if template.get("qfmt") != qfmt:
        template["qfmt"] = qfmt
        changed = True
    if template.get("afmt") != afmt:
        template["afmt"] = afmt
        changed = True

    if changed:
        col.models.update_dict(notetype, skip_checks=True)
        notetype = col.models.by_name(name)

    return notetype


def ensure_deck(col: Collection, name: str) -> int:
    deck_id = col.decks.id_for_name(name)
    if deck_id:
        return int(deck_id)
    created = col.decks.add_normal_deck_with_name(name)
    return int(created.id)


def note_id_by_guid(col: Collection, guid: str) -> int | None:
    note_id = col.db.scalar("SELECT id FROM notes WHERE guid = ?", guid)
    return int(note_id) if note_id else None


def note_exists(col: Collection, note_id: str | None) -> bool:
    if not note_id:
        return False
    try:
        return bool(col.db.scalar("SELECT 1 FROM notes WHERE id = ?", int(note_id)))
    except (TypeError, ValueError):
        return False


# Anki's fields are HTML. A whole tag of formatting in a card is one; any other `<` is text.
MARKUP = re.compile(
    r"</?(?:a|anki-mathjax|b|br|code|div|em|h[1-6]|hr|i|img|li|ol|p|pre|s|span|strong|sub|sup|table|tbody|td|th|thead|tr"
    r"|u|ul)(?:\s[^<>]*)?/?>", re.IGNORECASE)


def field_text(text: str | None) -> str:
    """A card's text as Anki stores it: its lines and its `<` as they are, in the one Unicode form Anki keeps."""
    text = unicodedata.normalize("NFC", text or "")
    if not MARKUP.search(text):
        return text.replace("<", "&lt;").replace("\n", "<br>")
    out, end = [], 0
    for tag in MARKUP.finditer(text):
        out += [text[end:tag.start()].replace("<", "&lt;"), tag[0]]
        end = tag.end()
    return "".join([*out, text[end:].replace("<", "&lt;")])


def set_note_fields(note, card: Flashcard, digest: str) -> None:
    note["Front"] = field_text(card.front)
    note["Back"] = field_text(card.back)
    note["Extra"] = field_text(card.extra)
    note["SourceNodeId"] = card.node_id
    note["ContentHash"] = digest


def note_matches(note, card: Flashcard, digest: str) -> bool:
    try:
        return (
            note["Front"] == field_text(card.front)
            and note["Back"] == field_text(card.back)
            and note["Extra"] == field_text(card.extra)
            and note["SourceNodeId"] == card.node_id
            and note["ContentHash"] == digest
        )
    except KeyError:
        return False


def sync_login(col: Collection, args: argparse.Namespace):
    password = Path(args.sync_password_file).expanduser().read_text(encoding="utf-8").strip()
    endpoint = args.sync_endpoint.rstrip("/") + "/"
    return col.sync_login(args.sync_username, password, endpoint)


def full_download(col: Collection, auth, server_usn: int) -> None:
    col.close_for_full_sync()
    col.full_upload_or_download(auth=auth, server_usn=server_usn, upload=False)
    col.reopen(after_full_sync=True)


def pull_from_server(col: Collection, auth) -> tuple[Any, str]:
    """Bring the replica in step with the server before publishing.

    Never uploads the whole collection: a stale replica must not be able to
    clobber review history that only exists server-side.
    """
    out = col.sync_collection(auth, sync_media=False)
    if out.new_endpoint:
        auth = sync_pb2.SyncAuth(hkey=auth.hkey, endpoint=out.new_endpoint)
    if out.required in (SYNC_RESPONSE.FULL_SYNC, SYNC_RESPONSE.FULL_DOWNLOAD):
        full_download(col, auth, out.server_media_usn)
        return auth, "full_download"
    if out.required == SYNC_RESPONSE.FULL_UPLOAD:
        raise RuntimeError(
            "server requires a full upload; refusing to overwrite the server collection"
        )
    return auth, "normal"


def push_to_server(col: Collection, auth) -> None:
    out = col.sync_collection(auth, sync_media=False)
    if out.required != SYNC_RESPONSE.NO_CHANGES:
        required = SYNC_RESPONSE.ChangesRequired.Name(out.required)
        raise RuntimeError(
            f"post-publish sync did not complete normally (required={required}); "
            "changes remain in the replica and will be retried next run"
        )


def publish(args: argparse.Namespace) -> dict[str, Any]:
    if not args.dry_run and (not args.sync_username or not args.sync_password_file):
        raise RuntimeError("--sync-username and --sync-password-file are required unless --dry-run is used")
    statuses = args.status or ["active"]
    collection_path = Path(args.collection)
    errors: list[dict[str, Any]] = []
    cards = load_flashcards(args, statuses, errors)

    summary: dict[str, Any] = {
        "dry_run": args.dry_run,
        "cards_seen": len(cards),
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "unsupported": 0,
        "errors": errors,
        "pre_sync": None,
        "post_sync": None,
    }
    if not cards:
        return summary
    if args.dry_run and not collection_path.exists():
        raise RuntimeError(f"--dry-run needs an existing collection; {collection_path} is missing")

    collection_path.parent.mkdir(parents=True, exist_ok=True)
    col = Collection(str(collection_path))
    try:
        auth = None
        if not args.dry_run:
            auth = sync_login(col, args)
            auth, summary["pre_sync"] = pull_from_server(col, auth)

        notetype = col.models.by_name(args.notetype) if args.dry_run else ensure_notetype(col, args.notetype)
        if notetype is None:
            raise RuntimeError(f"unable to create or load notetype {args.notetype!r}")

        for card in cards:
            digest = content_hash(card)
            guid = card.anki_guid or deterministic_guid(card.node_id)

            if card.card_kind != "basic":
                summary["unsupported"] += 1
                summary["errors"].append(
                    {
                        "node_id": card.node_id,
                        "error": f"unsupported card_kind {card.card_kind!r}",
                    }
                )
                continue

            note_id = note_id_by_guid(col, guid)
            if note_id is None and note_exists(col, card.anki_note_id):
                note_id = int(card.anki_note_id)

            if note_id is None:
                summary["created"] += 1
                if args.dry_run:
                    continue
                note = col.new_note(notetype)
                note.guid = guid
                set_note_fields(note, card, digest)
                note.tags = merge_tags(note.tags, owned_tags(card))
                col.add_note(note, ensure_deck(col, card.deck or args.default_deck))
                continue

            note = col.get_note(NoteId(note_id))
            if int(note.mid) != int(notetype["id"]):
                summary["errors"].append(
                    {
                        "node_id": card.node_id,
                        "note_id": note_id,
                        "error": "matching Anki note uses a different notetype",
                    }
                )
                continue

            if note_matches(note, card, digest) and same_tags(note, card):
                summary["skipped"] += 1
                continue

            summary["updated"] += 1
            if args.dry_run:
                continue
            set_note_fields(note, card, digest)
            note.tags = merge_tags(note.tags, owned_tags(card))
            col.update_note(note, skip_undo_entry=True)
            card_ids = list(col.card_ids_of_note(NoteId(note_id)))
            if card_ids:
                col.set_deck(card_ids, ensure_deck(col, card.deck or args.default_deck))

        if not args.dry_run:
            push_to_server(col, auth)
            summary["post_sync"] = "ok"

        return summary
    finally:
        col.close()


def main() -> int:
    args = parse_args()
    try:
        summary = publish(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1

    for error in summary["errors"]:
        print(json.dumps(error), file=sys.stderr)
    if not args.quiet:
        print(json.dumps({"ok": True, **summary}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
