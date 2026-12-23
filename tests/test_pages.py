"""Notes that are HTML pages: what is kept, what is read of a page, who sees
it, and how the same page is imported again (docs/API.md §11)."""

import http.client
import json
import re
from urllib.parse import urlsplit

import pytest

import brain_page
from conftest import secret
from test_cli import brain, editing  # noqa: F401  (fixtures)
from test_notes import mcp
from test_projection import links

PAGE = ('<!DOCTYPE html>\r\n<html><head><title>Lantern &amp; board</title>\n'
        '<meta name="description" content="Where the quokkas went">\n'
        '<style>.marsupial { color: red }</style></head>\n'
        '<body><h1>Findings</h1><p>A <b>visible</b> wombat,   not in code.</p>\n'
        '<ul><li>one<li>two</ul>\n'
        '<script>const hidden = "numbat"; if (1 < 2) { window.claude?.use("mcp") }</script>\n'
        '<p>é ✓ [not a link](brain:00000000)</p></body></html>\n')


def add(api, html=PAGE, token="owner", **fields):
    return api.ok("POST", "/v1/nodes", token=token, body={"kind": "note", "html": html, **fields})


def page(api, node, query="", token="owner"):
    return api("GET", f"/v1/nodes/{node['id']}/html{query}", token=token)


def test_a_page_is_kept_byte_for_byte_and_read_as_text(api):
    held = add(api, tags=["prv"])
    assert held["title"] == "Lantern & board"
    assert held["props"]["page"] == {"format": "html", "sha256": brain_page.Page(PAGE).sha256, "size": len(PAGE.encode())}
    assert held["body"] == ("Lantern & board\n\nWhere the quokkas went\n\n# Findings\n\nA visible wombat, not in code.\n\n"
                            "- one\n- two\n\né ✓ [not a link](brain:00000000)")
    assert any("window.claude" in w for w in held["warnings"])
    assert page(api, held).body == PAGE.encode()

    def found(words):
        return [r["id"] for r in api.ok("GET", f"/v1/search?q={words}")["results"]]
    assert found("visible+wombat") == found("quokkas") == found("lantern") == [held["id"]]
    assert found("numbat") == found("marsupial") == []


def test_the_page_is_never_sent_as_something_to_run(api):
    answer = page(api, add(api))
    assert answer.headers["Content-Type"] == "text/plain; charset=utf-8"
    assert answer.headers["X-Content-Type-Options"] == "nosniff"
    assert answer.headers["Content-Disposition"] == "attachment"
    assert "sandbox;" in answer.headers["Content-Security-Policy"]
    assert "default-src 'none'" in answer.headers["Content-Security-Policy"]
    assert "Set-Cookie" not in answer.headers


def test_every_version_is_kept_once(api, cluster):
    held = add(api)
    ref = f"/v1/nodes/{held['id']}"
    other = PAGE.replace("wombat", "bilby")
    api.ok("PATCH", ref, body={"add_tags": ["zoo"]})
    changed = api.ok("PATCH", ref, body={"html": other, "expect_revision": 2})
    assert "bilby" in changed["body"] and changed["revision"] == 3
    back = api.ok("PATCH", ref, body={"html": PAGE})
    assert [page(api, held, f"?revision={n}").body.decode() for n in (1, 2, 3, 4)] == [PAGE, PAGE, other, PAGE]
    assert page(api, back).body == PAGE.encode() and page(api, held, "?revision=9").status == 404
    assert [("wombat" in r["body"]) for r in api.ok("GET", f"{ref}/history")["revisions"]] == [False, True, True]
    import psycopg
    with psycopg.connect(f"host={cluster['sockets']} dbname=brain user=postgres") as conn:
        assert conn.execute("SELECT count(*) FROM page WHERE node_id = %s", (held["id"],)).fetchone()[0] == 2


def test_a_hidden_page_is_not_shown(api):
    held = add(api, PAGE.replace("wombat", "secretive potoroo"), tags=["prv"])
    assert page(api, held, token="chatbots").status == 404
    # Opened with another text: its hidden version stays hidden, though its hash is no secret to a guesser.
    api.ok("PATCH", f"/v1/nodes/{held['id']}", body={"html": PAGE, "remove_tags": ["prv"]})
    assert page(api, held, token="chatbots").body == PAGE.encode()
    assert page(api, held, "?revision=1", token="chatbots").status == 404
    assert page(api, held, "?revision=1").status == 200
    for token in ("tasks", "reviews", "notes"):
        assert page(api, held, token=token).status == 403
    assert page(api, held, token=None).status == 401


def test_links_in_a_page_become_edges(api):
    task = api.ok("POST", "/v1/tasks", body={"title": "Page errand"})
    paper = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Page paper",
                                              "identifiers": [{"scheme": "doi", "value": "10.1000/a(b)c"}]})
    memory = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Page memory"})
    script = api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Page script only"})
    held = add(api, f'<title>Linking page</title><link rel="related" href="brain:{memory["id"]}">'
                    f'<a href="task:{task["number"]}">errand</a> <svg><a xlink:href="doi:10.1000/a%28b)c">x</a></svg>'
                    f'<script>"<a href=brain:{script["id"]}>"</script><!-- <a href="brain:{script["id"]}"> -->'
                    f'<template><a href="brain:{script["id"]}">t</a></template> [x](brain:{script["id"]})'
                    '<a href="https://example.org/">web</a><a href="javascript:alert(1)">js</a>')
    assert links(api, held["id"], "links_to") == ["Page errand", "Page memory", "Page paper"]
    assert "[web](https://example.org/)" in held["body"] and "javascript:" not in held["body"]
    # A change that is not of the page leaves them.
    api.ok("PATCH", f"/v1/nodes/{held['id']}", body={"title": "Renamed"})
    assert len(links(api, held["id"], "links_to")) == 3
    api.ok("PATCH", f"/v1/nodes/{held['id']}", body={"html": f'<a href="doi:10.1000/a(b)c">x</a>'})
    assert links(api, held["id"], "links_to") == ["Page paper"]
    assert paper["id"]
    # A page that its scripts draw says nothing by itself, and still what it is related to.
    drawn = add(api, f'<link rel="related" href="brain:{memory["id"]}"><script>draw()</script>', title="Drawn page")
    assert not drawn["body"] and links(api, drawn["id"], "links_to") == ["Page memory"]


def test_a_page_from_elsewhere_is_one_note(api):
    source = {"url": "https://claude.ai/code/artifact/11111111-2222", "version": "v1"}
    first = add(api, "<title>Shared board</title><p>one", source=source, tags=["boards"])
    assert first["imported"] == "new" and first["props"]["page"]["source"]["provider"] == "claude.ai"
    assert {"scheme": "url", "value": source["url"], "content_hash": None} in first["identifiers"]
    again = add(api, "<title>Shared board</title><p>one", source=source)
    assert (again["id"], again["imported"], again["revision"]) == (first["id"], "unchanged", 1)

    second = add(api, "<title>Shared board, renamed</title><p>two", source={**source, "version": "v2"}, tags=["other"])
    assert (second["id"], second["imported"], second["revision"]) == (first["id"], "updated", 2)
    assert second["title"] == "Shared board, renamed" and second["tags"] == ["boards"]
    assert second["props"]["page"]["source"]["version"] == "v2"

    # A title given here stays, and a page changed here is not written over unasked.
    ref = f"/v1/nodes/{first['id']}"
    api.ok("PATCH", ref, body={"title": "Our board"})
    third = add(api, "<title>Shared board 3</title><p>three", source=source)
    assert third["title"] == "Our board"
    edited = api.ok("PATCH", ref, body={"html": "<title>Shared board 3</title><p>three, edited here"})
    assert edited["props"]["page"]["source"]["edited"] is True
    # Telling its source anew does not make the edited page the source's.
    api.ok("PATCH", ref, body={"source": {**source, "version": "v4"}})
    # What was last imported and what is new get one answer, which says nothing of old versions.
    for html in ("<title>Shared board 3</title><p>three", "<p>four"):
        for force in ({}, {"force": False}, {"force": "false"}):
            refused = api("POST", "/v1/nodes", body={"kind": "note", "html": html, "source": source, **force})
            assert refused.status == 409 and "changed here" in refused.json()["error"]
    assert third["props"]["page"]["sha256"] not in json.dumps(api.ok("GET", ref)["props"])
    forced = add(api, "<p>four", source=source, force=True)
    assert forced["imported"] == "updated" and forced["body"] == "four"
    assert "edited" not in forced["props"]["page"]["source"]

    # Another address the note was given is not the one its page came from.
    other = {"url": "https://example.org/other-board"}
    api.ok("PATCH", ref, body={"title": "Our board", "identifiers": [{"scheme": "url", "value": other["url"]}]})
    assert api("POST", "/v1/nodes", body={"kind": "note", "html": "<p>other", "source": other}).status == 409

    # An agent does not write over the owner's note, and a deleted one is not brought back.
    assert api("POST", "/v1/nodes", token="agents", body={"kind": "note", "html": "<p>five", "source": source}).status == 403
    api.ok("PATCH", ref, body={"deleted": True})
    assert api("POST", "/v1/nodes", body={"kind": "note", "html": "<p>five", "source": source}).status == 409


def test_a_source_can_be_told_later(api):
    held = add(api, "<title>Loose page</title>x")
    source = {"url": "https://example.org/loose", "provider": "own"}
    ref = f"/v1/nodes/{held['id']}"
    told = api.ok("PATCH", ref, body={"source": source})
    assert told["props"]["page"]["source"] == source
    api.ok("PATCH", ref, body={"source": {**source, "version": "2"}})
    assert add(api, "<title>Loose page</title>y", source=source)["id"] == held["id"]
    taken = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Taken",
                                              "identifiers": [{"scheme": "url", "value": "https://example.org/taken"}]})
    refused = api("POST", "/v1/nodes", body={"kind": "note", "html": "<p>x", "title": "x",
                                             "source": {"url": "https://example.org/taken"}})
    assert refused.status == 409 and taken["id"] in refused.json()["error"]


def test_a_page_with_too_many_links_is_refused(api):
    html = "<title>Many</title>" + "".join(f'<a href="doi:10.1/{i}">x</a>' for i in range(1001))
    refused = api("POST", "/v1/nodes", body={"kind": "note", "html": html})
    assert refused.status == 400 and "at most 1000" in refused.json()["error"]


@pytest.mark.parametrize("fields, error", [
    ({"html": "plain words"}, "does not start with a tag"),
    ({"html": "<p>x", "body": "y"}, "not both"),
    ({"html": "<p>untitled"}, "give the note a title"),
    ({"html": "<title>x</title>", "kind": "memory"}, "for a note"),
    ({"html": "<title>x</title>", "source": {"url": "file:///etc/passwd"}}, "web address"),
    ({"source": {"url": "https://example.org/x"}, "title": "x"}, "send the page"),
    ({"title": "x", "body": "x", "props": {"page": {"format": "html"}}}, "brain's"),
    ({"html": "<title>x</title><script>'gh" + "p_" + "a" * 36 + "'</script>"}, "secret"),
    ({"html": "<title>x</title>", "props": {"journal": {"date": "2026-12-01", "tz": "UTC"}}}, "journal"),
    ({"html": "<title>x\0</title>"}, ""),
])
def test_what_is_not_a_page_is_refused(api, fields, error):
    answer = api("POST", "/v1/nodes", body={"kind": "note", **fields})
    assert answer.status == 400 and error in answer.json()["error"], answer.body


def test_a_page_stays_a_page(api):
    held = add(api, props={"topic": "zoo"})
    ref = f"/v1/nodes/{held['id']}"
    for change in ({"body": "text"}, {"unset_props": ["page"]}, {"set_props": {"page": None}}, {"kind": "memory"},
                   {"props": {"page": {**held["props"]["page"], "sha256": "0" * 64}}}):
        assert api("PATCH", ref, body=change).status == 400, change
    assert api("PATCH", ref, token="notes", body={"body": "x", "expect_revision": 1}).status == 400
    kept = api.ok("PATCH", ref, body={"props": {"topic": "park"}})
    assert kept["props"] == {"topic": "park", "page": held["props"]["page"]} and page(api, held).body == PAGE.encode()
    # A record that carries the prop does not become a page by becoming a note.
    forged = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Forged", "props": {"page": held["props"]["page"]}})
    assert api("PATCH", f"/v1/nodes/{forged['id']}", body={"kind": "note"}).status == 400
    # A Markdown note can become one, and keeps its title.
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Was Markdown", "body": "old"})
    now = api.ok("PATCH", f"/v1/nodes/{note['id']}", body={"html": PAGE})
    assert now["title"] == "Was Markdown" and api.ok("GET", f"/v1/nodes/{note['id']}/history")["revisions"][0]["body"] == "old"
    # A checklist is copied from Markdown.
    assert api("POST", "/v1/tasks", body={"title": "Steps", "checklist_source": held["id"]}).status == 404


def test_a_large_page_is_read_only_of_a_known_caller(api):
    picture = "A" * (brain_page.LIMIT - 100)
    large = f'<title>Large page</title><img src="data:image/png;base64,{picture}">'
    held = add(api, large)
    assert page(api, held).body == large.encode() and held["body"] == "Large page"
    over = api("POST", "/v1/nodes", body={"kind": "note", "html": large + "x" * 200})
    assert over.status == 400 and "at most" in over.json()["error"]

    def head(path, token, size, method="POST"):
        connection = http.client.HTTPConnection(urlsplit(api.url).netloc, timeout=10)
        connection.putrequest(method, path)
        connection.putheader("Content-Length", str(size))
        if token:
            connection.putheader("Authorization", f"Bearer {token}")
        connection.endheaders()
        return connection.getresponse().status  # answered though not one byte of the body was sent
    assert head("/v1/nodes", None, 3 << 20) == 401 and head("/v1/nodes", "x" * 40, 3 << 20) == 401
    assert head("/v1/nodes", secret("owner"), 30 << 20) == 413
    assert head("/v1/tasks", secret("owner"), 3 << 20) == 413 and head("/mcp", secret("owner"), 3 << 20) == 413


def test_an_assistant_reads_text_and_asks_for_the_source(api):
    failed, text = mcp(api, "brain_add", kind="note", title="Assistant page", html=PAGE,
                       source={"url": "https://claude.ai/artifact/mcp"})
    assert not failed and "warning: uses claude.ai's own functions" in text and "numbat" not in text, text
    ref = re.search(r"  id +(\S+)", text)[1]
    failed, text = mcp(api, "brain_show", id=ref)
    assert "page      HTML" in text and "visible wombat" in text and "<b>" not in text and "numbat" not in text
    chunk = json.loads(mcp(api, "brain_read_field", id=ref, field="html")[1])
    assert chunk == {"revision": 1, "text": PAGE, "next_offset": None}
    failed, text = mcp(api, "brain_edit", id=ref, expect_revision=1, html="<title>A</title>" + "<p>long</p>" * 1000)
    assert not failed, text
    chunk = json.loads(mcp(api, "brain_read_field", id=ref, field="html", revision=2, offset=4096)[1])
    assert len(chunk["text"]) == 4096 and chunk["next_offset"] == 8192
    assert json.loads(mcp(api, "brain_read_field", id=ref, field="html", revision=1)[1])["text"] == PAGE
    assert mcp(api, "brain_edit", id=ref, expect_revision=2, body="text")[0]
    assert mcp(api, "brain_read_field", id=ref, field="html", token="chatbots")[0] is False
    again = {"kind": "note", "title": "Assistant page", "html": PAGE, "source": {"url": "https://claude.ai/artifact/mcp"}}
    failed, text = mcp(api, "brain_add", **again)
    assert failed and "changed here" in text, text
    failed, text = mcp(api, "brain_add", **again, force=True)
    assert not failed and text.startswith("updated:"), text
    failed, text = mcp(api, "brain_add", **again)
    assert not failed and text.startswith("unchanged:"), text


def test_pages_on_the_command_line(brain, tmp_path):  # noqa: F811
    file = tmp_path / "in.html"
    file.write_bytes(PAGE.encode())
    out = brain("add", "note", "--html", str(file), "--source", "https://example.org/cli", "--tag", "prv").stdout
    assert "Lantern & board" in out and "new, revision 1" in out and "warning: " in out
    ref = out.split()[0]
    assert brain("cat", ref, text=False).stdout == PAGE.encode()
    assert brain("cat", "--text", ref).stdout.startswith("Lantern & board\n")
    brain("page", ref, "-o", str(tmp_path / "out.html"))
    assert (tmp_path / "out.html").read_bytes() == PAGE.encode()
    out = brain("add", "note", "--html", "-", "--source", "https://example.org/cli", input="<title>Piped</title>x").stdout
    assert out.split()[0] == ref and "updated, revision 2" in out
    brain("edit", ref, "--html", str(file))
    brain("page", ref, "--revision", "2", "-o", str(tmp_path / "old.html"))
    assert (tmp_path / "old.html").read_text() == "<title>Piped</title>x"
    file.write_bytes(b"<p>\xff")
    assert "not UTF-8" in brain("add", "note", "--html", str(file), check=False).stderr


def test_a_page_is_edited_as_its_source(editing, api):  # noqa: F811
    held = add(api, tags=["prv"])
    status, output, seen = editing("edit", held["id"], write=PAGE.replace("wombat", "bettong"))
    assert status == 0 and "revision 2" in output, output
    assert seen["text"] == PAGE and seen["path"].endswith("page.html")
    assert page(api, held).body.decode() == PAGE.replace("wombat", "bettong")


# --- what is read of a page

@pytest.mark.parametrize("html, text", [
    ("<title>T</title><svg><title>A chart</title><text>axis</text></svg>", "T\n\nA chart\n\naxis"),
    ("<table><tr><th>a<th>b<tr><td>1<td>2</table>", "a | b\n1 | 2"),
    ("<pre>  keep\n    this</pre>and   that", "  keep\n    this\n\nand that"),
    ("<p>x<noscript>no</noscript><iframe>no</iframe><style>no</style>y<img alt='a  cat' src='data:,'>", "xya cat"),
    ("<p>a<template><script>1</script><p>no</template>b", "ab"),
    ("<div>one</div></template></script></svg>two", "one\n\ntwo"),
    ("<p>a<a href='#x'>b</a><a>c</a><a href='https://e.org'>d</a>", "abc[d](https://e.org)"),
    ("<title>never closed <p>x", "never closed <p>x"),
    ("<script/>const hidden = 1;</script><p>shown", "shown"),
    ("<title>T</title><meta name='claude:search' content='A  tide table.'><meta name=description content='Tides'>"
     "<meta name=description content='second'><p>x", "T\n\nA tide table.\n\nTides\n\nx"),
    ("<title>T</title><meta name=description content='Same'><meta name='claude:search' content='Same'>", "T\n\nSame"),
    ("<title/>T</title><svg><path/><text>a</text><style/><text>b</text></svg><svg/><br/>c", "T\n\na\n\nb\n\nc"),
])
def test_the_readable_text(html, text):
    assert brain_page.Page(html).text == text


def test_what_a_page_will_miss_is_said():
    def warnings(html):
        return " / ".join(brain_page.Page(html).warnings)
    assert warnings("<p>" + "plain words " * 30) == ""
    assert "window.storage" in warnings("<script>await window.storage.get('x')</script>")
    assert "ChatGPT" in warnings("<script>window.openai.callTool()</script>")
    assert "Gemini" in warnings("<script>JSON.parse(__firebase_config)</script>")
    assert "browser's storage" in warnings("<script>localStorage.x = 1</script>")
    assert "cdn.example, fonts.example" in warnings(
        "<script src='https://cdn.example/a.js'></script><link rel=stylesheet href='//fonts.example/css'>")
    assert "esm.sh" in warnings("<script type=module>import React from 'https://esm.sh/react'</script>")
    named = """<script type="importmap">{"imports": {"three": "https://cdn.example/three.js"}}</script>"""
    assert "cdn.example" in warnings(named) and "elsewhere" not in warnings(
        named + """<script>const at = {"docs": "https://elsewhere.example/"}</script>""")
    assert "app.js" in warnings("<script src='app.js'></script>")
    assert "little text" in warnings("<script>draw()</script>")
    # Words about it are not use of it.
    assert "window.claude" not in warnings("<p>window.claude and localStorage</p>")


def test_a_page_is_opened_in_a_frame_it_cannot_leave():
    shown = brain_page.sandboxed('"></iframe><script>parent.x = 1</script>&quot;', "<b>T</b>")
    assert shown.count("<script") == shown.count("</iframe><script") == 0 and shown.count("<iframe") == 1
    assert "<title>&lt;b&gt;T&lt;/b&gt;</title>" in shown
    assert "a[href^=" in shown  # links to a place in the page (PLACES)
    assert "allow-same-origin" not in shown and "allow-top" not in shown and "allow-popups" not in shown
    assert shown.index("Content-Security-Policy") < shown.index("<iframe")
