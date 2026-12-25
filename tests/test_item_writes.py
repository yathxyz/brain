"""Metadata-only files and item link assertions, through the ordinary write paths."""

import json

import pytest

import brain_cli
import brain_zotero
import brain_server
from test_cli import brain  # noqa: F401 - CLI fixture against the synthetic service
from test_notes import mcp


def add(api, kind, **fields):
    return api.ok("POST", "/v1/nodes", body={"kind": kind, **fields})


def edge(src, rel, dst, **fields):
    return {"src": src, "type": rel, "dst": dst, **fields}


def test_file_claims_do_not_deduplicate_or_grant_access(api):
    digest = "ba" * 32
    props = {"sha256": digest, "size": 2**40, "duration": 2.75, "mime": "video/mp4",
             "filename": "/synthetic/library/linked clip.mp4",
             "location": {"kind": "path", "host": "files.example.org", "path": "/synthetic/library/linked clip.mp4"}}
    private = add(api, "file", props=props, tags=["own"])
    public = api.ok("POST", "/v1/nodes", token="laptop", body={"kind": "file", "props": {"sha256": digest}})
    assert private["id"] != public["id"]
    assert private["props"] == props and public["props"] == {"sha256": digest, "location": {"kind": "unknown"}}
    assert api("GET", f"/v1/nodes/{private['id']}", token="laptop").status == 404
    assert api("GET", f"/v1/resolve?scheme=sha256&value={digest}").status == 404

    changed = api.ok("PATCH", f"/v1/nodes/{public['id']}", body={"set_props": {
        "size": 0, "duration": 0, "mime": 'text/plain; charset="utf-8"'}, "unset_props": ["sha256"]})
    assert changed["props"] == {"size": 0, "duration": 0, "mime": 'text/plain; charset="utf-8"',
                                "location": {"kind": "unknown"}}


def test_file_rejects_malformed_and_oversize_claims(api):
    for key, bad in {
        "size": [True, -1, 0.5, 2**63, "12", None],
        "duration": [True, -0.5, float("nan"), float("inf"), "1.5", None],
        "sha256": ["A" * 64, "a" * 63, "a" * 65, "g" * 64, 0, None],
        "mime": ["", "video", "text/", "text/plain\nextra", "video/mp4; x=" + "a" * 256, [], None],
        "filename": ["", "a\nb", "n" * 4097, False, None],
    }.items():
        for value in bad:
            rejected = api("POST", "/v1/nodes", body={"kind": "file", "props": {key: value}})
            assert rejected.status == 400 and key in rejected.json()["error"], (key, rejected.body)


def test_file_rejects_bad_revision_without_changing_node_or_registering_identifier(api):
    node = add(api, "file", title="original claim", props={"size": 2})
    path = f"/v1/nodes/{node['id']}"
    bad = api("PATCH", path, body={"title": "invalid revision", "set_props": {"size": False},
                                  "identifiers": [{"scheme": "client", "value": "rejected-item-edit"}]})
    assert bad.status == 400
    saved = api.ok("GET", path)
    assert (saved["revision"], saved["title"], saved["props"]) == (node["revision"], "original claim", node["props"])
    assert api("GET", "/v1/nodes/client:rejected-item-edit").status == 404
    assert not api.ok("GET", path + "/history")["revisions"]
    # Standard file fields aren't globally reserved props. A kind change rechecks them.
    note = add(api, "note", props={"size": "small"})
    assert api("PATCH", f"/v1/nodes/{note['id']}", body={"kind": "file"}).status == 400
    assert api.ok("GET", f"/v1/nodes/{note['id']}")["kind"] == "note"


def test_legacy_file_claims_do_not_block_hiding_tombstoning_or_repair(api, service_config):
    # This file predates claim validation; new writes can't seed this state.
    with brain_server.connect(service_config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR,
                                 list(service_config["hiding"]), "owner", "legacy-file-test")
        cur.execute("""INSERT INTO node (kind, title, props) VALUES
                       ('file', 'Legacy claims', '{"mime":"unknown","filename":"/example/old.pdf"}') RETURNING id""")
        path = f"/v1/nodes/{cur.fetchone()['id']}"
    hidden = api.ok("PATCH", path, body={"add_tags": ["own"]})
    assert hidden["props"]["mime"] == "unknown" and api("GET", path, token="laptop").status == 404
    assert api.ok("PATCH", path, body={"deleted": True})["deleted_at"]
    # Whole-object writes can echo a legacy claim without changing it.
    restored = api.ok("PATCH", path, body={"deleted": False, "props": {**hidden["props"], "size": 0}})
    assert restored["deleted_at"] is None and restored["props"]["size"] == 0
    for bad in ({"mime": "still not a media type"}, {"size": False}):
        assert api("PATCH", path, body={"set_props": bad}).status == 400
    assert api.ok("PATCH", path, body={"set_props": {"mime": "application/pdf"}})["props"]["mime"] == "application/pdf"


def test_file_refuses_oversize_location_path_in_an_ordinary_request(api):
    location = {"kind": "path", "host": "test", "path": "/" + "p" * 4095}
    file = add(api, "file", props={"location": location})
    too_long = {**location, "path": location["path"] + "x"}
    request = {"expect_revision": file["revision"], "set_props": {"location": too_long}}
    refused = api("PATCH", f"/v1/nodes/{file['id']}", body=request)
    assert refused.status == 400 and "location.path" in refused.json()["error"]
    kept = api.ok("GET", f"/v1/nodes/{file['id']}")
    assert (kept["revision"], kept["props"]["location"]) == (file["revision"], location)


def test_item_edges_require_correct_kinds_direction_key_and_distinct_nodes(api):
    parent = add(api, "reference")["id"]
    file = add(api, "file")["id"]
    note = add(api, "note")["id"]
    other = add(api, "person")["id"]
    for bad in (edge(parent, "attached", file), edge(other, "attached", parent), edge(file, "attached", other),
                edge(file, "attached", file), edge(file, "attached", parent, key="copy"),
                edge(note, "contains", parent, key="doc:000001"), edge(parent, "contains", file, key="doc:000001"),
                edge(other, "contains", note, key="doc:000001"), edge(note, "contains", note, key="doc:000001")):
        refused = api("POST", "/v1/edges", body=bad)
        assert refused.status == 400, (bad, refused.body)
    for key in ("doc:", "doc:1", "doc:0000010", "doc:00001١", "doc:000010\n"):
        assert api("POST", "/v1/edges", body=edge(parent, "contains", note, key=key)).status == 400
    # The prefix is reserved only on contains, which otherwise remains generic.
    for ok in (edge(other, "contains", file), edge(other, "contains", file, key="section:1"),
               edge(other, "about", note, key="doc:not-a-position"), edge(file, "attached", note),
               edge(parent, "contains", note, key="doc:000000")):
        api.ok("POST", "/v1/edges", body=ok)


@pytest.mark.parametrize("relation", ["attached", "contains"])
@pytest.mark.parametrize("unavailable", ["parent", "part"])
def test_item_edges_check_both_ends_under_clearance_and_reject_tombstones(api, relation, unavailable):
    parent = add(api, "note", tags=["own"] if unavailable == "parent" else [])["id"]
    part = add(api, "file" if relation == "attached" else "note", tags=["own"] if unavailable == "part" else [])["id"]
    request = edge(part, "attached", parent) if relation == "attached" else edge(parent, "contains", part, key="doc:000001")
    hidden = api("POST", "/v1/edges", token="laptop", body=request)
    unavailable_id = parent if unavailable == "parent" else part
    side = "src" if request["src"] == unavailable_id else "dst"
    missing = {**request, side: "00000000-0000-0000-0000-000000000000"}
    absent = api("POST", "/v1/edges", token="laptop", body=missing)
    assert hidden.status == absent.status == 404 and hidden.json() == absent.json()
    api.ok("PATCH", f"/v1/nodes/{unavailable_id}", body={"deleted": True})
    assert api("POST", "/v1/edges", body=request).status == 404


@pytest.mark.parametrize("side", ["src", "dst"])
def test_generic_contains_checks_hidden_and_missing_ends_without_kind_rules(api, side):
    visible = add(api, "person")["id"]
    hidden = add(api, "file", tags=["own"])["id"]
    responses = []
    for unavailable in (hidden, "00000000-0000-0000-0000-000000000000"):
        req = {**edge(visible, "contains", visible), side: unavailable}
        responses.append(api("POST", "/v1/edges", body=req, token="laptop"))
    assert [r.status for r in responses] == [404, 404]
    assert responses[0].json() == responses[1].json()
    api.ok("POST", "/v1/edges", body=edge(visible, "contains", hidden))


@pytest.mark.parametrize("field", ["key", "props", "method", "type"])
def test_edge_refuses_secret_in_persisted_metadata(api, field):
    marker = "-----BEGIN PRIVATE KEY-----"
    parent, part = add(api, "reference")["id"], add(api, "file")["id"]
    request = edge(part, "attached", parent) if field == "props" else edge(parent, "contains", part)
    request[field] = {"notes": [marker]} if field == "props" else marker
    refused = api("POST", "/v1/edges", body=request)
    assert refused.status == 400 and "secret" in refused.json()["error"].lower()
    assert not api.ok("GET", f"/v1/nodes/{parent}")["links"]


def test_inline_secret_link_refusal_is_atomic(api):
    parent = add(api, "note")["id"]
    response = api("POST", "/v1/nodes", body={"kind": "file",
                   "identifiers": [{"scheme": "client", "value": "inline-secret-refusal"}],
                   "links": [{"type": "attached", "to": parent},
                             {"type": "about", "to": parent, "props": {"text": "-----BEGIN PRIVATE KEY-----"}}]})
    assert response.status == 400 and "secret" in response.json()["error"].lower()
    assert api("GET", "/v1/nodes/client:inline-secret-refusal").status == 404
    assert not api.ok("GET", f"/v1/nodes/{parent}")["links"]


@pytest.mark.parametrize("position", [None, "doc:000010"])
def test_new_item_note_inherits_union_of_visible_parent_tags_only_once(api, position):
    first = add(api, "reference", tags=["own", "research"])
    second = add(api, "note", tags=["prv", "research"])
    unrelated = add(api, "person", tags=["roam"])
    key = {"key": position} if position else {}
    links = [{"type": "contains", "from": p["id"], **key} for p in (first, second)]
    doc = add(api, "note", links=[*links, {"type": "about", "to": unrelated["id"]}])
    assert doc["tags"] == doc["inherited_tags"] == ["own", "prv", "research"]
    path = "/v1/nodes/" + doc["id"]
    assert api("GET", path, token="agents").status == 404
    api.ok("PATCH", "/v1/nodes/" + first["id"], body={"expect_revision": first["revision"], "remove_tags": ["own"]})
    assert api("GET", path, token="agents").status == 404
    current = api.ok("GET", path)
    assert current["tags"] == doc["tags"] and current["revision"] == doc["revision"]


def test_new_journal_attachment_distinguishes_omitted_explicit_and_null_tags(api):
    entry = api.ok("POST", "/v1/journal", body={"date": "2146-12-01", "body": "Meeting", "tags": ["prv"]})
    link = {"type": "attached", "to": entry["id"]}
    file = add(api, "file", links=[link])
    assert file["tags"] == file["inherited_tags"] == ["prv"]
    assert api("GET", "/v1/nodes/" + file["id"], token="laptop").status == 404
    for explicit in ([], ["topic"]):
        open_file = add(api, "file", links=[link], tags=explicit)
        assert open_file["tags"] == explicit and "inherited_tags" not in open_file
        assert api.ok("GET", "/v1/nodes/" + open_file["id"], token="laptop")["links"] == []
    refused = api("POST", "/v1/nodes", body={"kind": "file", "tags": None, "links": [link]})
    assert refused.status == 400 and "tags" in refused.json()["error"]


@pytest.mark.parametrize("blank", ["", " ,: "])
def test_empty_tag_shorthand_cannot_publish_new_attachment(api, blank):
    private = add(api, "reference", tags=["own"])
    refused = api("POST", "/v1/nodes", body={"kind": "file", "tags": blank,
                  "links": [{"type": "attached", "to": private["id"]}]})
    assert refused.status == 400 and "tags" in refused.json()["error"]
    assert api.ok("GET", "/v1/items/" + private["id"])["parts"] == []


def test_attachment_inherits_even_empty_parent_tags_but_standalone_link_does_not_retag(api):
    public = add(api, "note")
    file = add(api, "file", links=[{"type": "attached", "to": public["id"]}])
    assert file["inherited_tags"] == []
    private = add(api, "note", tags=["own"])
    api.ok("POST", "/v1/edges", body=edge(file["id"], "attached", private["id"]))
    assert api.ok("GET", "/v1/nodes/" + file["id"], token="agents")["tags"] == []


def test_new_item_part_cannot_inherit_from_hidden_or_missing_parent(api):
    private = add(api, "reference", tags=["own"])["id"]
    responses = [api("POST", "/v1/nodes", body={"kind": "note", "links": [{"type": "contains", "from": ref}]},
                     token="laptop") for ref in (private, "00000000-0000-0000-0000-000000000000")]
    assert [r.status for r in responses] == [404, 404]
    assert responses[0].json() == responses[1].json()


def test_cli_and_mcp_report_inheritance_and_allow_explicit_open(brain, api):
    parent = add(api, "reference", tags=["prv"])["id"]
    cli_args = ("add", "file", "Client attachment", "--prop", "filename=a.pdf", "--link", "attached:" + parent)
    shown = brain(*cli_args).stdout.lower()
    assert "inherit" in shown and "prv" in shown
    open_file = json.loads(brain("--json", *cli_args, "--public").stdout)
    assert "inherited_tags" not in open_file and open_file["tags"] == []
    args = {"kind": "file", "title": "Agent attachment", "links": [{"type": "attached", "to": parent}]}
    failed, message = mcp(api, "brain_add", **args)
    assert not failed and "inherit" in message.lower() and "prv" in message
    failed, message = mcp(api, "brain_add", tags=[], **args)
    assert not failed and "inherit" not in message.lower() and "prv" not in message
    failed, message = mcp(api, "brain_add", tags=None, **args)
    assert failed and "tags" in message


def test_inline_item_link_failure_rolls_back_first_link_child_and_identifier(api):
    parent = add(api, "note")["id"]
    rejected = api("POST", "/v1/nodes", body={"kind": "file", "links": [
        {"type": "attached", "to": parent}, {"type": "contains", "from": parent, "key": "doc:000010"}],
        "identifiers": [{"scheme": "client", "value": "rejected-inline-part"}]})
    assert rejected.status == 400
    assert api("GET", "/v1/nodes/client:rejected-inline-part").status == 404
    assert api.ok("GET", f"/v1/nodes/{parent}")["links"] == []


def test_cli_claims_and_item_links(brain, api):
    parent = add(api, "reference", tags=["prv"])["id"]
    props = {"filename": "λ.mov", "size": 28, "duration": 0.25, "mime": "video/quicktime", "sha256": "0" * 64}
    file = json.loads(brain("--json", "add", "file", "Movie", "--props-json", json.dumps(props),
                            "--link", "attached:" + parent).stdout)
    assert file["props"] == {**props, "location": {"kind": "unknown"}}
    assert file["tags"] == file["inherited_tags"] == ["prv"]
    assert [(link["rel"], link["id"]) for link in file["links"]] == [("attached", parent)]
    link = {"type": "contains", "from": parent, "key": "doc:000010"}
    doc = json.loads(brain("--json", "add", "note", "First document", "--links-json", json.dumps([link])).stdout)
    assert api("POST", "/v1/edges", body=edge(parent, "contains", doc["id"], key=link["key"])).status == 409
    brain("link", parent, "contains", doc["id"], "--key", "doc:000020")
    assert api("POST", "/v1/edges", body=edge(parent, "contains", doc["id"], key="doc:000020")).status == 409
    assert brain("link", parent, "contains", doc["id"], "--key", "doc:two", check=False).returncode != 0


def test_mcp_claims_inline_and_dedicated_links(api):
    listing = api.ok("POST", "/mcp", token="agents", body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {t["name"]: t["inputSchema"]["properties"] for t in listing["result"]["tools"]}
    assert "file" in tools["brain_add"]["kind"]["enum"]
    inline = tools["brain_add"]["links"]["items"]["properties"]
    assert {"from", "to", "key"} <= inline.keys() and "attached" in inline["type"]["enum"]
    assert "key" in tools["brain_link"] and "attached" in tools["brain_link"]["type"]["enum"]

    parent = add(api, "reference")["id"]
    assert not mcp(api, "brain_add", kind="file", title="Metadata via MCP", props={"mime": "video/webm"},
                   identifiers=["client:mcp-item-file"], links=[{"type": "attached", "to": parent}])[0]
    file = api.ok("GET", "/v1/nodes/client:mcp-item-file")
    assert file["props"] == {"mime": "video/webm", "location": {"kind": "unknown"}} and file["links"][0]["id"] == parent
    assert not mcp(api, "brain_add", kind="note", title="Document via MCP", identifiers=["client:mcp-item-doc"],
                   links=[{"type": "contains", "from": parent, "key": "doc:000010"}])[0]
    doc = api.ok("GET", "/v1/nodes/client:mcp-item-doc")["id"]
    assert api("POST", "/v1/edges", body=edge(parent, "contains", doc, key="doc:000010")).status == 409
    assert not mcp(api, "brain_link", **edge(parent, "contains", doc, key="doc:000030"))[0]
    assert api("POST", "/v1/edges", body=edge(parent, "contains", doc, key="doc:000030")).status == 409
    failed, message = mcp(api, "brain_link", **edge(file["id"], "attached", parent, key="not-empty"))
    assert failed and "key" in message
    failed, message = mcp(api, "brain_add", kind="file", title="Not a document", identifiers=["client:bad-mcp-part"],
                          links=[{"type": "contains", "from": parent, "key": "doc:000010"}])
    assert failed and "note" in message
    assert api("GET", "/v1/nodes/client:bad-mcp-part").status == 404


def test_zotero_new_notes_take_positions_from_source_order(api, service, cluster, monkeypatch):
    monkeypatch.setenv("BRAIN_URL", service)
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(cluster["root"] / "owner.token"))
    monkeypatch.setenv("BRAIN_AGENT", "1")
    saver = brain_zotero.Saver(brain_cli.Client(False), brain_cli.BrainError, ["prv"])
    item = {"title": "Synthetic item ordering", "DOI": "10.0000/item-write-test", "notes": [
        {"note": "<p>Zulu</p>"}, {"note": ""}, {"note": "<p>Alpha</p>"}]}
    result = saver.save(item)
    parent = result["id"]
    assert result["created"] and saver.save(item) == {"id": parent, "created": False, "parts": []}
    parts = api.ok("GET", f"/v1/nodes/{parent}")["links"]
    assert len(parts) == 2
    for part in parts:
        saved = api.ok("GET", f"/v1/nodes/{part['id']}")
        key = {"Zulu": "doc:000010", "Alpha": "doc:000030"}[saved["body"]]
        assert saved["tags"] == ["prv"]
        assert api("POST", "/v1/edges", body=edge(parent, "contains", part["id"], key=key)).status == 409
