"""A file's location describes its original, not a way for brain to access it."""

import pytest
from psycopg.types.json import Jsonb

import brain_location
import brain_server


UNKNOWN = {"kind": "unknown"}
BODY = {"kind": "body"}
PATH = {"kind": "path", "host": "studio-2.example", "path": "/synthetic/private clip λ.mp4"}
OBSERVED = {"at": "2024-02-29T23:59:59.123456-03:30", "mtime_ns": -(2**63),
            "size": 2**63 - 1, "sha256": "be" * 32}


def test_path_observation_and_claims_change_together(api):
    loc = {**PATH, "observed": OBSERVED}
    claims = {key: OBSERVED[key] for key in ("size", "sha256")}
    props = {"location": loc, **claims}
    made = api.ok("POST", "/v1/nodes", body={"kind": "file", "props": props, "body": "searchable summary"})
    url = f"/v1/nodes/{made['id']}"
    assert api.ok("GET", url)["props"] == props
    for change in ({"set_props": {"size": 0}}, {"set_props": {"sha256": "af" * 32}},
                   {"props": {"size": 1}}, {"unset_props": ["location"]},
                   {"set_props": {"path_copy": loc}}, {"set_props": {"location": {**PATH, "path_copy": loc}}}):
        refused = api("PATCH", url, body={"title": "invalid edit", **change,
                                         "identifiers": [{"scheme": "client", "value": "failed-location-edit"}]})
        assert refused.status == 400 and PATH["path"] not in refused.json()["error"]
    assert api.ok("GET", url) == made
    assert api("GET", "/v1/nodes/client:failed-location-edit").status == 404
    assert not api.ok("GET", url + "/history")["revisions"]

    updated = {**PATH, "observed": {"at": "2026-03-01T10:00:00Z", "mtime_ns": 2**63 - 1,
                                    "size": 0, "sha256": "ef" * 32}}
    saved = api.ok("PATCH", url, body={"set_props": {"location": updated, "sha256": "ef" * 32},
                                      "unset_props": ["size"], "body": None})
    assert saved["props"] == {"location": updated, "sha256": "ef" * 32} and saved["body"] is None
    # Old clients replace all the claims they know, not the only pointer to the original.
    replaced = api.ok("PATCH", url, body={"props": {"mime": "video/mp4"}})
    assert replaced["props"] == {"mime": "video/mp4", "location": updated}
    assert api.ok("PATCH", url, body={"props": {"location": UNKNOWN}})["props"] == {"location": UNKNOWN}


@pytest.mark.parametrize(("field", "replacement"), [("props", UNKNOWN), ("set_props", {**PATH, "path": "/new.mp4"})])
def test_replacing_locator_scrubs_legacy_import_hint(api, field, replacement):
    # This pair of fields is the shape the old importer saved.
    old = {"location": PATH, "source_path_hint": PATH["path"], "filename": "clip.mp4"}
    row = api.ok("POST", "/v1/nodes", body={"kind": "file", "props": old})
    patch = {**old, "location": replacement} if field == "props" else {"location": replacement}
    saved = api.ok("PATCH", "/v1/nodes/" + row["id"], body={field: patch, "expect_revision": row["revision"]})
    assert saved["props"] == {"location": replacement, "filename": "clip.mp4"}


@pytest.mark.parametrize("locator", [{**PATH, "host": "bad/host"}, {**PATH, "path": "relative"},
                                     {**PATH, "observed": "yesterday"}])
def test_format_rejects_malformed_legacy_locator(locator):
    from brain_format import node

    record = {"kind": "file", "id": "legacy", "title": "Scan", "revision": 1, "tags": [], "trust": "owner",
              "created_at": "2025-01-01", "created_by_title": "Fixture", "props": {"location": locator}}
    text = node(record)
    assert "metadata only" in text and "content   path on" not in text


def test_body_location_and_kind_changes(api):
    assert api("POST", "/v1/nodes", body={"kind": "file", "props": {"location": BODY}}).status == 400
    # A zero-length original is still held text, not a null body.
    file = api.ok("POST", "/v1/nodes", body={"kind": "file", "props": {"location": BODY}, "body": ""})
    url = f"/v1/nodes/{file['id']}"
    assert file["props"]["location"] == BODY and file["body"] == ""
    assert api("PATCH", url, body={"body": None}).status == 400
    assert api.ok("GET", url)["revision"] == file["revision"]
    saved = api.ok("PATCH", url, body={"body": None, "set_props": {"location": PATH}})
    assert saved["props"]["location"] == PATH and saved["body"] is None
    assert api("PATCH", url, body={"props": {"location": BODY}}).status == 400

    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "props": {"size": 0}})
    converted = api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"kind": "file"})
    assert converted["props"] == {"size": 0, "location": UNKNOWN}
    other = api.ok("POST", "/v1/nodes", body={"kind": "note", "props": {"location": "desk"}})
    assert api("PATCH", f"/v1/nodes/{other['id']}", body={"kind": "file"}).status == 400
    assert api.ok("GET", f"/v1/nodes/{other['id']}")["props"] == {"location": "desk"}


def test_new_location_rejects_reserved_or_ambiguous_shapes(api):
    for loc in (None, "zotero-storage", [], {}, {"kind": ["path"]}, {"kind": "directory", "path": PATH["path"]},
                {"kind": "object", "store": "synthetic", "key": OBSERVED["sha256"], "path_copy": PATH},
                {"kind": "unknown", "path": PATH["path"]}, {"kind": "body", "host": PATH["host"]},
                {"kind": "path", "host": PATH["host"]}, {"kind": "path", "path": PATH["path"]}):
        refused = api("POST", "/v1/nodes", body={"kind": "file", "body": "text", "props": {"location": loc}})
        assert refused.status == 400 and PATH["path"] not in refused.json()["error"]
    refused = api("POST", "/v1/nodes", body={"kind": "file", "props": {"path_copy": PATH}})
    assert refused.status == 400 and PATH["path"] not in refused.json()["error"]


# Per-field boundary cases need no database. Check them against the same whole-file
# contract, including the combinations where neither claim on its own is malformed.
def test_host_and_filename_limits():
    longest_host = ".".join(["a" * 63] * 3 + ["b" * 61])
    brain_location.check({"location": {"kind": "path", "host": longest_host, "path": "/" + "λ" * 4095}}, None)
    for name in (longest_host + "a", "a" * 64, "-files", "files-", "files.", ".files", "files..org", "",
                 "Files", "høst", "name_port", "u@host", "host:80", "host\n", 12):
        with pytest.raises(brain_location.Invalid):
            brain_location.check({"location": {**PATH, "host": name}}, None)
    for path in ("", "/", "relative", "//host/share", "/a//b", "/a/./b", "/a/../b", "/a/.", "/a/..", "/a/",
                 "/a\nb", "/a\t", "/a\x00b", "/a\x7fb", "/a\u0085b", "/a\u202eb", "/" + "a" * 4096, None):
        with pytest.raises(brain_location.Invalid):
            brain_location.check({"location": {**PATH, "path": path}}, None)


def test_observation_shape_types_and_real_timestamp():
    def check(observed, **claims):
        brain_location.check({"location": {**PATH, "observed": observed}, **claims}, None)

    for missing in OBSERVED:
        with pytest.raises(brain_location.Invalid):
            check({k: v for k, v in OBSERVED.items() if k != missing})
    for obs in (None, [], {**OBSERVED, "additional": True}):
        with pytest.raises(brain_location.Invalid):
            check(obs)
    for key, values in {
        "at": ["2026-02-29T10:20:30Z", "2026-01-02T24:00:00Z", "2026-01-02T12:30:60Z", "2026-01-02T10:20:30",
               "2026-01-02T10:20:30+01:60", "2026-01-02T10:20:30+24:00", "2026-01-02T10:20:30+0100",
               "2026-01-02T10:20:30.1234567Z", "2026-01-02 10:20:30Z", "2026-01-02T10:20Z", "2026-01-02T10:20:30z",
               "2026-01-02T10:20:3٠Z", None],
        "mtime_ns": [True, 1.0, -(2**63) - 1, 2**63],
        "size": [False, 1.5, -1, 2**63],
        "sha256": ["AB" * 32, "0" * 63, "0" * 65, None],
    }.items():
        for value in values:
            with pytest.raises(brain_location.Invalid):
                check({**OBSERVED, key: value})
    for value in (True, 1.0, 0, None):
        with pytest.raises(brain_location.Invalid):
            check({**OBSERVED, "size": 1}, size=value)


@pytest.mark.parametrize("props", [{}, {"location": "zotero-storage"}, {"location": {**PATH, "observed": "yesterday"}},
                                   {"location": {"kind": "object", "store": "old", "key": OBSERVED["sha256"],
                                                 "path_copy": {**PATH, "observed": OBSERVED}}}])
def test_legacy_location_is_inert_until_replaced(api, service_config, props):
    with brain_server.connect(service_config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, service_config, brain_server.SYSTEM_ACTOR,
                                 list(service_config["hiding"]), "owner", "legacy-location-test")
        cur.execute("INSERT INTO node (kind, title, props) VALUES ('file', 'Legacy location', %s) RETURNING id",
                    (Jsonb(props),))
        url = f"/v1/nodes/{cur.fetchone()['id']}"
    hidden = api.ok("PATCH", url, body={"add_tags": ["own"]})
    assert hidden["props"] == props and api("GET", url, token="laptop").status == 404
    deleted = api.ok("PATCH", url, body={"deleted": True})
    assert deleted["props"] == props and deleted["deleted_at"]
    restored = api.ok("PATCH", url, body={"deleted": False, "props": {"filename": "legacy.mp4"}})
    assert restored["props"] == {"location": props.get("location", UNKNOWN), "filename": "legacy.mp4"}
    if "location" in props:
        # Explicitly reasserting the exact old data is still not a valid new declaration.
        assert api("PATCH", url, body={"set_props": props}).status == 400
    repaired = api.ok("PATCH", url, body={"set_props": {"location": PATH}})
    assert repaired["props"]["location"] == PATH
    assert api.ok("GET", url + "/history")["revisions"][-1]["props"] == props
