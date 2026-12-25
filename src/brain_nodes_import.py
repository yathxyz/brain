"""brain import-nodes: the old knowledge base's references and flashcards, once.

Reads the JSON export of `nodes` and writes each reference as a `reference`
node whose props are its CSL-JSON item, each attachment as a `file` node
attached to it (metadata only), each child note as a note it contains, and each
org-roam note that cited it as a `cites` edge from that note. With
--flashcards, each flashcard becomes a `flashcard` node, contained in the note
it was written in, keeping its Anki identity so its notes are not made again. Every
node carries a `nodes-id` identifier, so a second run changes only what
differs. Without --apply nothing is written."""

import ntpath
import re
import sys
import time

from brain_location import one_spelling, valid_host, valid_path

CSL_TYPES = {
    "article": "article-journal", "video": "motion_picture", "book": "book", "webpage": "webpage",
    "document": "document", "forum_post": "post", "conference_paper": "paper-conference",
    "preprint": "article", "newspaper_article": "article-newspaper", "blog_post": "post-weblog",
    "report": "report", "book_section": "chapter",
}
CSL_ROLES = {"author": "author", "director": "director", "editor": "editor", "contributor": "contributor",
             "scriptwriter": "script-writer"}
DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def date_parts(text):
    """CSL date-parts from Zotero's 'YYYY-MM-DD original' form, where 00 is unknown."""
    match = DATE.match(text or "")
    if not match or match.group(1) == "0000":
        return None
    parts = [int(match.group(1))]
    for piece in match.group(2, 3):
        if piece == "00":
            break
        parts.append(int(piece))
    return {"date-parts": [parts]}


def csl(ref):
    item = {"type": CSL_TYPES.get(ref["type"], "document"), "title": ref["title"]}
    if ref["type"] == "article" and not (ref.get("serial") or {}).get("journal"):
        item["type"] = "article"
    for field, value in (("URL", ref.get("url")), ("abstract", ref.get("abstract")),
                         ("language", ref.get("language")), ("issued", date_parts(ref.get("published_date"))),
                         ("accessed", date_parts((ref.get("accessed_at") or "")[:10]))):
        if value:
            item[field] = value
    for creator in ref["creators"]:
        name = ({"family": creator["family"], **({"given": creator["given"]} if creator["given"] else {})}
                if creator["family"] else {"literal": creator["display"]})
        item.setdefault(CSL_ROLES.get(creator["role"], "contributor"), []).append(name)
    serial, monograph, media = ref.get("serial") or {}, ref.get("monograph") or {}, ref.get("media") or {}
    for field, value in (("container-title", serial.get("journal")),
                         ("container-title-short", serial.get("journal_abbrev")),
                         ("volume", serial.get("volume")), ("issue", serial.get("issue")),
                         ("page", serial.get("pages")), ("publisher", monograph.get("publisher") or media.get("channel")),
                         ("edition", monograph.get("edition")), ("number-of-pages", monograph.get("num_pages")),
                         ("collection-title", monograph.get("series")), ("dimensions", media.get("duration")),
                         ("medium", media.get("format"))):
        if value not in (None, ""):
            item[field] = str(value) if field == "number-of-pages" else value
    refs = {}
    for r in ref["refs"]:
        refs.setdefault(r["type"], []).append(r["ref"])
    for field, kind in (("citation-key", "cite"), ("DOI", "doi"), ("ISBN", "isbn"), ("ISSN", "issn")):
        if kind in refs:
            item[field] = refs[kind][0]
    # The key nodes-bib-export gave a work without one, which notes may already cite.
    item.setdefault("citation-key", "node" + re.sub(r"[^0-9a-fA-F]", "", ref["id"])[:12])
    if ref["tags"]:
        item["keyword"] = ", ".join(ref["tags"])
    if ref.get("body"):
        item["note"] = ref["body"]
    return item, refs


def identifiers(nodes_id, refs, url):
    """Keys unique to one work. ISSNs and ISBNs are shared (a journal, a book's chapters): props only."""
    out = [{"scheme": "nodes-id", "value": nodes_id}] + ([{"scheme": "url", "value": one_spelling(url)}] if url else [])
    for scheme, kind in (("citekey", "cite"), ("zotero-key", "zotero")):
        out += [{"scheme": scheme, "value": v} for v in refs.get(kind, [])]
    out += [{"scheme": "doi", "value": v.lower()} for v in refs.get("doi", [])]
    return out


def display_basename(reference):
    """Keep directories out of labels, including old Zotero and Windows references."""
    name = ntpath.basename(reference.removeprefix("storage:"))
    if name and len(name) <= 4096 and name not in (".", "..") and name.isprintable() and not name.isspace():
        return name
    return None


def plan(ref, tags, source_host):
    """The nodes and edges one reference becomes, each node keyed by its nodes id."""
    item, refs = csl(ref)
    nodes = [{"key": ref["id"], "kind": "reference", "title": ref["title"], "body": ref.get("abstract"),
              "tags": tags, "props": item, "identifiers": identifiers(ref["id"], refs, ref.get("url"))}]
    edges = []
    for a in ref["attachments"]:
        path = a.get("file_path") or ""
        filename = display_basename(path)
        props = {k: v for k, v in (("mime", a.get("mime_type")), ("filename", filename), ("url", a.get("url"))) if v}
        if source_host and valid_path(path):
            props["location"] = {"kind": "path", "host": source_host, "path": path}
        else:
            props["location"] = {"kind": "unknown"}
            if path:
                props["source_path_hint"] = path
        title = a.get("title")
        if not title or title == path:
            title = filename
        elif title.startswith(("/", "\\", "storage:")) or ntpath.isabs(title):
            title = display_basename(title)
        nodes.append({"key": a["id"], "kind": "file", "title": title and title[:1000], "body": None,
                      "tags": tags, "props": props,
                      "identifiers": [{"scheme": "nodes-id", "value": a["id"]}]})
        edges.append((a["id"], "attached", ref["id"]))
    for n in ref["notes"]:
        nodes.append({"key": n["id"], "kind": "note", "title": n.get("title"), "body": n.get("body"),
                      "tags": tags, "props": {}, "identifiers": [{"scheme": "nodes-id", "value": n["id"]}]})
        edges.append((ref["id"], "contains", n["id"]))
    edges += [(f"org-id:{roam_id}", "cites", ref["id"]) for roam_id in ref["cited_by"]]
    return nodes, edges


def plan_flashcard(card, tags):
    """The node a flashcard becomes, and the edge from the org note it was written in. Its Anki identity
    (guid, note id) stays in props, where the Anki publisher reads it, so its notes are not made again."""
    props = {k: card[k] for k in ("front", "back", "extra", "deck", "card_kind", "status", "anki_guid",
                                  "anki_note_id", "org_id") if card.get(k)}
    props["tags"] = card.get("tags") or []
    body = "\n\n".join(card[k] for k in ("front", "back", "extra") if card.get(k))
    node = {"key": card["id"], "kind": "flashcard", "title": (card.get("title") or card["front"]).splitlines()[0][:1000],
            "body": body, "tags": tags, "props": props,
            "identifiers": [{"scheme": "nodes-id", "value": card["id"]}]
            + ([{"scheme": "anki-guid", "value": card["anki_guid"]}] if card.get("anki_guid") else [])}
    return [node], [(f"org-id:{card['org_id']}", "contains", card["id"])] if card.get("org_id") else []


def replay_patch(node, held):
    """Only import fields supplied by the export, not an entire snapshot of the file."""
    props, current = node["props"], held["props"]
    changes = {k: v for k, v in props.items() if current.get(k) != v}
    # Attachment exports describe a file but supply no body, original or otherwise.
    fields = ("title",) if node["kind"] == "file" else ("title", "body")
    patch = {k: node[k] for k in fields if node[k] != held[k]}
    if node["kind"] == "file":
        old = current.get("location")
        # All legacy string labels mean unknown. Other primaries, including an
        # observation or an old object, are not the importer's to replace.
        if old is not None and not isinstance(old, str) and old != {"kind": "unknown"}:
            changes.pop("location", None)
            changes.pop("source_path_hint", None)
        location = changes.get("location", old)
        if isinstance(location, dict) and location.get("kind") in ("path", "body"):
            if "source_path_hint" in current:
                patch["unset_props"] = ["source_path_hint"]
        elif "location" in changes and "source_path_hint" in props:
            # The replacement is still unresolved; explicitly keep its hint.
            changes["source_path_hint"] = props["source_path_hint"]
    if changes:
        patch["set_props"] = changes
    have = {(i["scheme"], i["value"]) for i in held["identifiers"]}
    missing = [i for i in node["identifiers"] if (i["scheme"], i["value"]) not in have]
    if missing:
        patch["identifiers"] = missing
    if not set(node["tags"]) <= set(held["tags"]):
        patch["add_tags"] = node["tags"]
    # PATCH needs a node assignment even if the only addition is an identifier.
    if patch or held["deleted_at"]:
        patch["deleted"] = False
    return patch


def run(client, error_type, export, tags, apply, rate, flashcards=False, source_host=None):
    """Import the references of EXPORT, and its flashcards when FLASHCARDS, each node under TAGS; returns how
    many writes failed."""
    if source_host is not None and not valid_host(source_host):
        raise error_type("--source-host must be a lowercase DNS-style machine name")
    tags = sorted({tag.lower() for tag in tags})
    counts = {"add": 0, "update": 0, "same": 0, "edges": 0, "edges held": 0, "citers missing": 0}
    failed = 0
    ids = {}  # nodes id -> brain id

    def find(scheme, value):
        try:
            return client.call("GET", "/v1/resolve", {"scheme": scheme, "value": value})["id"]
        except error_type as error:
            if "HTTP 404" in str(error):
                return None
            raise

    plans, claimed = [], {}
    items = [(ref, plan(ref, tags, source_host)) for ref in export["references"]]
    if flashcards:
        items += [({**card, "title": card.get("title") or card["front"]}, plan_flashcard(card, tags))
                  for card in export.get("flashcards", [])]
    for ref, (nodes, edges) in items:
        # Zotero holds some works twice. The first keeps a shared key; the rest keep it in props only.
        for ident in nodes[0]["identifiers"][1:]:
            first = claimed.setdefault((ident["scheme"], ident["value"]), ref)
            if first is not ref:
                print(f"brain import-nodes: {ref['title'][:60]!r} shares {ident['scheme']}:{ident['value']}"
                      f" with {first['title'][:60]!r}; only the first is found by it", file=sys.stderr)
        nodes[0]["identifiers"] = [i for i in nodes[0]["identifiers"]
                                   if i["scheme"] == "nodes-id" or claimed[(i["scheme"], i["value"])] is ref]
        plans.append((ref, nodes, edges))

    for ref, nodes, edges in plans:
        try:
            for node in nodes:
                nid = find("nodes-id", node["key"])
                if nid is not None:
                    held = client.call("GET", f"/v1/nodes/{nid}")
                    if held["kind"] != node["kind"]:
                        raise error_type(f"nodes-id {node['key']} already identifies a different kind of node")
                    patch = replay_patch(node, held)
                    if not patch:
                        counts["same"] += 1
                    else:
                        counts["update"] += 1
                        if apply:
                            patch["expect_revision"] = held["revision"]
                            client.call("PATCH", f"/v1/nodes/{nid}", body=patch)
                else:
                    counts["add"] += 1
                    if apply:
                        nid = client.call("POST", "/v1/nodes", body={
                            k: node[k] for k in ("kind", "title", "body", "tags", "props", "identifiers")})["id"]
                        time.sleep(len(str(node)) / rate)
                ids[node["key"]] = nid
            for src, rel, dst in edges:
                if src.startswith("org-id:"):
                    src_id = find("org-id", src.removeprefix("org-id:"))
                    if src_id is None:
                        counts["citers missing"] += 1
                        continue
                else:
                    src_id = ids[src]
                dst_id = ids[dst]
                if not apply:
                    counts["edges"] += 1
                    continue
                try:
                    client.call("POST", "/v1/edges", body={"src": src_id, "type": rel, "dst": dst_id})
                    counts["edges"] += 1
                except error_type as error:
                    if "HTTP 409" not in str(error):
                        raise
                    counts["edges held"] += 1
        except error_type as error:
            failed += 1
            print(f"brain import-nodes: {ref['title'][:60]!r} ({ref['id']}): {error}", file=sys.stderr)
    verb = "" if apply else "would be "
    print(f"nodes: {counts['add']} {verb}added, {counts['update']} {verb}updated, {counts['same']} unchanged; "
          f"edges: {counts['edges']} {verb}written, {counts['edges held']} held; "
          f"{counts['citers missing']} linked notes not in brain" + (f"; {failed} failed" if failed else "")
          + ("" if apply else "\nNothing was written; run again with --apply to import."))
    return failed
