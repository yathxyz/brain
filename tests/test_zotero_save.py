"""Save synthetic Zotero exports over loopback HTTP into the suite's throwaway brain."""

from http.server import HTTPServer

import pytest

import brain_cli
import brain_zotero
from conftest import request, serving


@pytest.fixture
def save(service, cluster, monkeypatch):
    monkeypatch.setenv("BRAIN_URL", service)
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(cluster["root"] / "owner.token"))
    monkeypatch.setenv("BRAIN_AGENT", "1")
    saver = brain_zotero.Saver(brain_cli.Client(False), brain_cli.BrainError, ["own", "literature"])
    with HTTPServer(("127.0.0.1", 0), brain_zotero.handler(saver)) as server, serving(server) as url:
        yield lambda item: request(url, "POST", "/connector/saveItems", token=None, body={"items": [item]},
                                   headers={"Origin": "moz-extension://synthetic"})


def saved(save, item):
    reply = save(item)
    assert reply.status == 201, reply.body
    return reply.json()["items"][0]


def test_published_zotero_note_does_not_name_hidden_parent(save, api):
    title = "Synthetic embargoed acquisition"
    parent = saved(save, {"title": title, "notes": [{"note": "An independent observation."}]})["id"]
    [child] = api.ok("GET", f"/v1/nodes/{parent}")["links"]
    path = f"/v1/nodes/{child['id']}"
    assert api("GET", path, token="laptop").status == 404
    api.ok("PATCH", path, body={"remove_tags": ["own"], "expect_revision": api.ok("GET", path)["revision"]})
    assert api("GET", f"/v1/nodes/{parent}", token="laptop").status == 404
    public = api.ok("GET", path, token="laptop")
    assert public["body"] == "An independent observation." and public["links"] == []
    assert title not in public["title"]


def test_connector_logs_capture_route_not_item_reference(save, capfd, monkeypatch):
    marker = "synthetic-confidential-bibliography"
    saved_item = saved(save, {"title": marker, "DOI": "10.0000/logged-title"})

    def conflict(*_):
        raise brain_cli.BrainError(f"identifier already exists: {marker}", status=409)

    monkeypatch.setattr(brain_zotero.Saver, "save", conflict)
    refused = save({"title": marker})
    assert refused.status >= 400 and marker in refused.json()["error"]
    _, err = capfd.readouterr()
    assert marker not in err and saved_item["id"] not in err
    assert "/connector/saveItems" in err


def test_zotero_corrected_mime_retries_complete_item_atomically(save, api):
    doi = "10.0000/zotero-retry-atomic"
    item = {"title": "Synthetic revision of an export", "DOI": doi, "attachments": [
        {"title": "Synthetic first file", "mimeType": "text/plain"},
        {"title": "Synthetic second file", "mimeType": "unknown"}], "notes": [{"note": "Last part"}]}
    failure = save(item)
    assert failure.status >= 400 and "mime" in failure.json()["error"].lower()
    after_failure = api("GET", "/v1/resolve?scheme=doi&value=" + doi)
    first_file_after_failure = api.ok("GET", "/v1/titles?kind=file&q=Synthetic+first+file")["results"]

    item["attachments"][1]["mimeType"] = "application/pdf"
    parent = saved(save, item)["id"]
    links = api.ok("GET", f"/v1/nodes/{parent}")["links"]
    assert sorted(link["kind"] for link in links) == ["file", "file", "note"]
    files = [api.ok("GET", f"/v1/nodes/{link['id']}")["props"]["mime"] for link in links if link["kind"] == "file"]
    assert sorted(files) == ["application/pdf", "text/plain"]
    assert after_failure.status == 404 and not first_file_after_failure
    retry = saved(save, item)
    assert retry["id"] == parent and not retry["created"] and retry["parts"] == []
    assert {link["id"] for link in api.ok("GET", f"/v1/nodes/{parent}")["links"]} == {link["id"] for link in links}


def test_zotero_part_tags_are_deliberate_and_reported(save, api):
    item = {"title": "Synthetic classified bibliography", "attachments": [{"title": "Open file", "brainTags": []},
            {"title": "Inherited file", "tags": []}], "notes": [
            {"note": "Named visibility", "brainTags": ["prv"]}, {"note": "Inherited note"}]}
    result = saved(save, item)
    links = api.ok("GET", f"/v1/nodes/{result['id']}")["links"]
    reports = {part["id"]: part for part in result["parts"]}
    assert reports.keys() == {link["id"] for link in links}
    expected = {"Open file": ([], False), "Inherited file": (["literature", "own"], True),
                "Named visibility": (["prv"], False), "Inherited note": (["literature", "own"], True)}
    seen = {}
    for link in links:
        path = f"/v1/nodes/{link['id']}"
        node, report = api.ok("GET", path), reports[link["id"]]
        label = node["body"] if node["kind"] == "note" else node["title"]
        assert node["tags"] == report["tags"]
        seen[label] = (report["tags"], "inherited_tags" in report)
        if "inherited_tags" in report:
            assert report["inherited_tags"] == report["tags"]
        assert api("GET", path, token="laptop").status == (200 if label == "Open file" else 404)
    assert seen == expected


@pytest.mark.parametrize("case", ["part-count", "tag-copies"])
def test_oversized_atomic_zotero_write_leaves_no_reference(case, api):
    doi = "10.0000/zotero-size-" + case
    huge_tag_list = [f"synthetic{i:03d}" + "x" * 50 for i in range(180)]
    body = {"props": {"title": "Synthetic oversized export", "DOI": doi}, "citekey": "SyntheticOversized",
            "tags": [] if case == "part-count" else huge_tag_list,
            "parts": [{"kind": "file"}] * (501 if case == "part-count" else 200)}
    response = api("POST", "/v1/zotero/items", body=body)
    assert response.status == 413
    assert api("GET", "/v1/resolve?scheme=doi&value=" + doi).status == 404
