"""The wiki, on a brain of its own: what it shows, what it never shows, and
how an HTML note and a file are locked in. All data is invented."""

import http.client
import json
import os
import re
import socket
import threading
import time
from types import SimpleNamespace

import pytest

import brain_wiki
from conftest import secret, serving

SECRET = "proxy secret of the test"
HOSTILE = "<!DOCTYPE html><title>Hostile</title><p>Marsh readable words<script>parent.document.title</script>"


@pytest.fixture(scope="module")
def brain(module_api):
    return module_api


@pytest.fixture(scope="module")
def add(brain):
    def add(kind, title, body="", tags=(), **props):
        return brain.ok("POST", "/v1/nodes", body={"kind": kind, "title": title, "body": body, "tags": list(tags),
                                                   "props": props})
    return add


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    return tmp_path_factory.mktemp("files")


@pytest.fixture(scope="module")
def wiki(brain, add, files, tmp_path_factory):
    root = tmp_path_factory.mktemp("wiki")
    (root / "token").write_text(secret("wiki"))
    (root / "secret").write_text(SECRET + "\n")
    start = add("note", "Start here", "Welcome to the marsh.")
    config = {"brain": brain.url, "tokenFile": str(root / "token"), "proxySecretFile": str(root / "secret"),
              "origin": "https://wiki.example", "listen": {"address": "127.0.0.1", "port": 0}, "zone": "Europe/Berlin",
              "start": start["id"], "host": "marsh", "files": [str(files)], "copy": str(root / "copy")}
    with brain_wiki.Server(config) as server, serving(server):
        def ask(path, method="GET", body=None, **headers):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
            sent = {"Host": "wiki.example", "X-Wiki-Proxy-Secret": SECRET,
                    **{key.replace("_", "-"): value for key, value in headers.items()}}
            connection.request(method, path, body, {key: value for key, value in sent.items() if value is not None})
            answer = connection.getresponse()
            data = answer.read()
            connection.close()
            return SimpleNamespace(status=answer.status, headers=answer.headers, data=data, text=data.decode("utf-8", "replace"))
        yield SimpleNamespace(ask=ask, server=server, config=config)


def raw(wiki, node):
    return wiki.ask(f"/raw/{node['id']}", Sec_Fetch_Dest="iframe")


def main(answer):
    return re.search(r"<main>(.*)</main>", answer.text, re.DOTALL)[1]


# --- pages


def test_start_page(wiki, add):
    add("task", "Mend the marsh gate", state="todo", due="2020-01-02")
    page = wiki.ask("/")
    assert page.status == 200
    assert "Welcome to the marsh." in main(page)
    assert re.search(r"Due soon.*2 Jan.*Mend the marsh gate.*overdue.*Recently changed", main(page), re.DOTALL)


def test_a_note_with_links_from_both_sides(wiki, brain, add):
    heron, reeds = add("note", "Heron"), add("task", "Cut the reeds", state="todo")
    note = add("note", "Marsh birds", f"# Marsh birds\n\nSee [the heron](brain:{heron['id']}) and "
               f"[reeds](task:{reeds['number']}).\n\n## Autumn\n\n- [x] count\n- [ ] ring\n", ["marsh", "a/b&c"])
    page = wiki.ask(f"/r/{note['id']}")
    assert page.text.count("<h1>") == 1
    assert f'<a href="/r/{heron["id"]}">the heron</a>' in page.text
    assert f'<a href="/r/task:{reeds["number"]}">reeds</a>' in page.text
    assert '<h3 id="autumn">Autumn</h3>' in page.text
    assert '<input type="checkbox" disabled checked> count' in page.text
    assert '<a href="/tag/a%2Fb%26c">a/b&amp;c</a>' in page.text
    assert "Links from here" in page.text and "What links here" not in page.text
    back = main(wiki.ask(f"/r/{heron['id']}"))
    assert re.search(r"What links here.*Notes.*Marsh birds", back, re.DOTALL)
    assert "Marsh birds" in main(wiki.ask("/tag/a%2Fb%26c"))
    # Any name of a record leads to its one address.
    for other in (note["id"][-8:], note["id"].upper()):
        assert wiki.ask(f"/r/{other}").headers["Location"] == f"/r/{note['id']}"
    assert wiki.ask(f"/r/{reeds['id']}").headers["Location"] == f"/r/task:{reeds['number']}"


def test_a_note_says_things_of_itself_and_its_neighbours_show_their_tags(wiki, brain, add):
    loop = add("note", "Marsh loop", tags=["marsh"])
    trial = add("note", "Marsh trial", tags=["marsh", "again-yes"], marsh={"expected": "<b>again", "minutes": 2.5, "feel": True,
                                                                          "numbers": {"height": 1}}, other={"secret": "unnamed"})
    brain.ok("POST", "/v1/edges", body={"src": trial["id"], "type": "trial_of", "dst": loop["id"]})
    page = wiki.ask(f"/r/{trial['id']}").text
    assert "<dt>Expected</dt><dd>&lt;b&gt;again</dd>" in page and "<dt>Minutes</dt><dd>2.5</dd>" in page
    assert "unnamed" not in page and "Numbers" not in page and "Feel" not in page
    assert "Tried in: <a href=\"/r/" + trial["id"] + "\">Marsh trial</a> <small>again-yes</small>" in wiki.ask(f"/r/{loop['id']}").text


def test_task_reference_memory_and_card(wiki, add):
    task = add("task", "Oil the hinge", state="todo", due="2027-03-04", priority="A")
    assert re.search(r"State.*todo.*Due.*4 March 2027.*Priority.*A", main(wiki.ask(f"/r/task:{task['number']}")), re.DOTALL)
    work = add("reference", "On reeds", type="article-journal", author=[{"given": "Ada", "family": "Obi"}],
               issued={"date-parts": [[2019, 3]]}, DOI="10.5555/reeds", URL="javascript:alert(1)")
    page = main(wiki.ask(f"/r/{work['id']}"))
    assert "Ada Obi" in page and "2019" in page and 'href="https://doi.org/10.5555/reeds"' in page
    assert "javascript" not in page
    odd = add("reference", "Odd", author="nobody", issued=[1], DOI=7, URL={"a": 1})
    assert wiki.ask(f"/r/{odd['id']}").status == 200
    assert wiki.ask(f"/r/{add('memory', 'Reeds rustle', 'They do.')['id']}").status == 200


def test_all_pages_are_all(wiki, brain, add):
    for n in range(brain_wiki.BRAIN_PAGE + 3):
        add("note", f"Sedge {n:03}", tags=["sedge"])
    assert main(wiki.ask("/tag/sedge")).count(">Sedge ") == brain_wiki.BRAIN_PAGE + 3
    assert main(wiki.ask("/all")).count(">Sedge ") == brain_wiki.BRAIN_PAGE + 3
    assert ">Sedge " not in main(wiki.ask("/all/task"))
    assert wiki.ask("/all/session").status == 404


def test_search(wiki, add):
    add("note", "Bittern <b>", "A bittern booms at dusk & dawn.")
    page = wiki.ask("/search?q=bittern")
    assert "<mark>bittern</mark> booms" in page.text and "Bittern &lt;b&gt;" in page.text
    assert "Nothing found" in wiki.ask("/search?q=xylophone&kind=note").text
    assert wiki.ask("/search?q=%22%3E%3Cscript%3E").text.count("<script") == 0
    assert wiki.ask("/search").status == 200


def test_an_excerpt_shows_no_addresses(wiki):
    one = "01a2a532-ea0a-74b1-a05f-a54d416d5d4a"
    assert brain_wiki.excerpt(f"begin with [the «watering»](brain:{one}). ## Areas - Drip «watering» ... {one}) - "
                                f"[How long](brain:{one[:20]}") == "begin with the «watering». Areas - Drip «watering» ... - How long"
    assert brain_wiki.excerpt("every day ([Moreau") == "every day (Moreau"
    assert brain_wiki.excerpt("step back](craft:peek). **In the marsh.** [x](y:z)") == "step back. In the marsh. x"
    assert brain_wiki.excerpt("| Height | 42 | a|b |").split() == ["Height", "42", "a|b"]
    assert brain_wiki.excerpt("- [x] shut [ ] open a[1] (b)") == "- [x] shut [ ] open a[1] (b)"


def test_hits_by_meaning_are_told_apart(wiki):
    row = {"id": "01a2a532-ea0a-74b1-a05f-a54d416d5d4a", "kind": "note", "title": "Outage", "updated_at": "2026-12-23T10:00:00Z",
           "snippet": "no light"}
    page = brain_wiki.Wiki(wiki.config).found("power cut", [{**row, "by": "words"}, {**row, "by": "meaning"}])
    assert "1 found for" in page and "1 more may be" in page and page.count("near in meaning") == 1
    assert "Nothing found for" in brain_wiki.Wiki(wiki.config).found("power cut", [{**row, "by": "meaning"}])


# --- what a record cannot do


@pytest.mark.parametrize("body", [
    "<script>alert(1)</script>", "<img src=x onerror=alert(1)>", "[x](javascript:alert(1))", "<javascript:alert(1)>",
    "[x](JaVaScRiPt:alert(1))", "[x](data:text/html,<script>1</script>)", "![x](javascript:alert(1))",
    "[x][y]\n\n[y]: javascript:alert(1)", "[x](vbscript:1)", "[x](//evil.example/)", "[x](file:///etc/passwd)",
    "[x](/oauth2/sign_out)", "[x](" + "a" * 5000 + ":b)", "[x](java&#115;cript:alert(1))", "[x](%6aavascript:alert(1))"])
def test_text_is_never_markup_or_a_way_out(wiki, add, body):
    page = main(wiki.ask(f"/r/{add('note', 'Hostile text', body)['id']}"))
    assert not re.search(r"<(?:script|img|iframe|a)\b", page), page


def test_pictures_come_from_the_wiki_only(wiki, add):
    held = add("file", "reeds.png")
    note = add("note", "Pictures", f"![far](https://evil.example/a.png) ![out](/oauth2/sign_out) ![near](brain:{held['id']})")
    page = wiki.ask(f"/r/{note['id']}")
    assert re.findall(r"<img[^>]*>", page.text) == [f'<img src="/file/{held["id"]}" alt="near" loading="lazy">']
    assert '<a href="https://evil.example/a.png">far</a>' in page.text
    policy = page.headers["Content-Security-Policy"]
    assert "img-src https://wiki.example/file/;" in policy and "media-src https://wiki.example/file/;" in policy


def test_titles_tags_and_fields_are_text(wiki, add):
    bad = '"><script>alert(1)</script>'
    task = add("task", bad, tags=["<i>"], state="todo", waiting_on=bad)
    work = add("reference", bad, abstract=bad, publisher=bad, author=[{"family": bad}], volume=bad)
    for path in (f"/r/task:{task['number']}", f"/r/{work['id']}", "/", "/all", "/tag/%3Ci%3E"):
        page = wiki.ask(path)
        assert page.status == 200 and "<script" not in page.text and "<i>" not in page.text


# --- what is hidden


def test_a_hidden_record_appears_nowhere(wiki, brain, add):
    hidden = [add("note", "Quagmire secret", "quagmire body", [tag, "quagtag"]) for tag in ("prv", "own", "roam", "log")]
    page = brain.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Quagmire page", "html": HOSTILE, "tags": ["prv"]})
    task = add("task", "Quagmire task", tags=["prv"], state="todo", due="2020-01-01")
    open_note = add("note", "Open note", " ".join(f"[words](brain:{n['id']})" for n in [*hidden, task]))
    for node in [*hidden, page, task]:
        for path in (f"/r/{node['id']}", f"/r/{node['id'][-8:]}", f"/raw/{node['id']}", f"/text/{node['id']}", f"/file/{node['id']}"):
            answer = wiki.ask(path, Sec_Fetch_Dest="iframe")
            assert answer.status == 404 and "uagmire" not in answer.text
            assert answer.text == wiki.ask("/r/00000000-0000-7000-8000-000000000000").text
    assert wiki.ask(f"/r/task:{task['number']}").status == 404
    shown = wiki.ask(f"/r/{open_note['id']}")
    assert "<a href" not in main(shown) and "uagmire" not in shown.text
    for path in ("/", "/all", "/all/note", "/all/task", "/tag/quagtag", "/tag/prv", "/search?q=secret", "/search?q=tag:prv"):
        assert "Quagmire" not in wiki.ask(path).text, path
    brain_wiki.Wiki(wiki.config).write_copy()
    for file in (wiki.server.wiki.folder / "current").iterdir():
        text = file.read_text("utf-8", "replace")
        assert "Quagmire" not in text and not any(node["id"] in text for node in [*hidden, page, task]), file


def test_a_record_that_becomes_hidden_or_deleted_goes(wiki, brain, add):
    note, gone = add("note", "Soon hidden"), add("note", "Soon deleted")
    path = f"/r/{note['id']}"
    assert wiki.ask(path).status == wiki.ask(f"/r/{gone['id']}").status == 200
    brain.ok("PATCH", f"/v1/nodes/{note['id']}", body={"tags": ["prv"]})
    brain.ok("PATCH", f"/v1/nodes/{gone['id']}", body={"deleted": True})
    assert wiki.ask(path).status == wiki.ask(f"/r/{gone['id']}").status == 404


def test_a_deleted_neighbour_is_not_named(wiki, brain, add):
    gone = add("note", "Vanished name")
    note = add("note", "Neighbour", f"see [it](brain:{gone['id']})")
    assert "Vanished name" in wiki.ask(f"/r/{note['id']}").text
    brain.ok("PATCH", f"/v1/nodes/{gone['id']}", body={"deleted": True})
    assert "Vanished name" not in wiki.ask(f"/r/{note['id']}").text


def test_kinds_without_a_page(wiki, brain):
    assert wiki.ask(f"/r/{brain.ok('GET', '/v1/whoami')['actor']}").status == 404


# --- HTML notes


def test_a_page_from_elsewhere_can_wait_for_a_click(wiki, brain, monkeypatch):
    foreign, own = (brain.ok("POST", "/v1/nodes", body={"kind": "note", "title": title, "html": HOSTILE, **more}) for title, more in
                    (("Foreign page", {"source": {"url": "https://pages.example/tide"}}), ("Own page", {})))
    assert "<iframe" in wiki.ask(f"/r/{foreign['id']}").text
    monkeypatch.setattr(wiki.server.wiki, "ask_first", True)
    asks = wiki.ask(f"/r/{foreign['id']}")
    assert "<iframe" not in asks.text and f'href="/run/{foreign["id"]}"' in asks.text
    runs = wiki.ask(f"/run/{foreign['id']}")
    assert f'src="/raw/{foreign["id"]}"' in runs.text and "Never type a password" in runs.text
    assert runs.headers["Content-Security-Policy"].endswith(f"frame-src https://wiki.example/raw/{foreign['id']}")
    # Opened by itself, the page leads to the question, not past it.
    assert wiki.ask(f"/raw/{foreign['id']}", Sec_Fetch_Dest="document").headers["Location"] == f"/r/{foreign['id']}"
    assert "<iframe" in wiki.ask(f"/r/{own['id']}").text
    # The copy asks too.
    program = brain_wiki.Wiki({**wiki.config, "askFirst": True})
    program.write_copy()
    held = {path: (program.folder / "current" / program.copied(f"/{path}/{foreign['id']}")).read_text() for path in ("r", "run")}
    assert "<iframe" not in held["r"] and "<iframe" in held["run"]


def test_an_html_note_is_shown_in_a_locked_frame(wiki, brain):
    note = brain.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Tide table", "html": HOSTILE})
    holder = wiki.ask(f"/r/{note['id']}")
    assert f'<iframe sandbox="allow-scripts allow-forms" src="/raw/{note["id"]}"' in holder.text
    assert "Never type a password" in holder.text and "<script" not in holder.text
    assert holder.headers["Content-Security-Policy"].endswith(f"frame-src https://wiki.example/raw/{note['id']}")
    page = raw(wiki, note)
    assert page.status == 200 and page.text == HOSTILE
    assert page.headers.get_all("Content-Security-Policy") == [brain_wiki.RAW_POLICY]
    assert page.headers["Connection-Allowlist"] == "()"
    words = page.headers["Content-Security-Policy"].split("; ")
    assert words[:2] == ["sandbox allow-scripts allow-forms", "default-src 'none'"]
    assert "form-action 'none'" in words and "frame-ancestors 'self'" in words
    # Opened by itself it goes to the page that holds it.
    for other in (None, "document", "embed", "object", "empty"):
        alone = wiki.ask(f"/raw/{note['id']}", Sec_Fetch_Dest=other)
        assert (alone.status, alone.headers["Location"], alone.data) == (303, f"/r/{note['id']}", b"")
    text = wiki.ask(f"/text/{note['id']}")
    assert "Marsh readable words" in text.text and "<script" not in text.text
    # The text of another record is not served as a page of its own.
    plain = brain.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Plain", "body": HOSTILE})
    assert raw(wiki, plain).status == 404 and "script-src" not in raw(wiki, plain).headers["Content-Security-Policy"]
    assert "iframe" not in wiki.ask(f"/r/{plain['id']}").text


# --- files


PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 20


@pytest.fixture(scope="module")
def held(add, files):
    def held(name, data, **where):
        if data is not None:
            (files / name).write_bytes(data)
        where = {"kind": "path", "host": "marsh", "path": str(files / name), **where}
        return add("file", name, filename=name, mime="text/html",
                   location={key: value for key, value in where.items() if value is not None})
    return held


def test_files_are_served_by_what_they_are(wiki, held):
    picture = held("reeds.png", PNG)
    answer = wiki.ask(f"/file/{picture['id']}")
    assert (answer.status, answer.headers["Content-Type"], answer.data) == (200, "image/png", PNG)
    assert answer.headers["Content-Security-Policy"].startswith("sandbox; default-src 'none'")
    assert f'<img src="/file/{picture["id"]}"' in wiki.ask(f"/r/{picture['id']}").text
    drawing = wiki.ask(f"/file/{held('reeds.svg', b'<svg xmlns=\"x\"><script>1</script></svg>')['id']}")
    assert drawing.headers["Content-Type"] == "image/svg+xml" and "script-src" not in drawing.headers["Content-Security-Policy"]
    for name, data in (("page.html", HOSTILE.encode()), ("fake.png", HOSTILE.encode()), ("paper.pdf", b"%PDF-1.7"), ("empty", b"")):
        other = wiki.ask(f"/file/{held(name, data)['id']}")
        assert other.headers["Content-Type"] == "application/octet-stream", name
        assert other.headers["Content-Disposition"].startswith("attachment"), name


@pytest.mark.parametrize("asked, status, first, last", [
    ("bytes=0-9", 206, 0, 10), ("bytes=100-", 206, 100, len(PNG)), ("bytes=-5", 206, len(PNG) - 5, len(PNG)),
    ("bytes=5-999999", 206, 5, len(PNG)), ("bytes=999999-", 416, 0, 0), ("bytes=9-3", 416, 0, 0), ("bytes=-0", 416, 0, 0),
    ("bytes=-", 200, 0, len(PNG)), ("lines=1-2", 200, 0, len(PNG)), ("bytes=0-1,4-5", 200, 0, len(PNG))])
def test_part_of_a_file(wiki, held, asked, status, first, last):
    answer = wiki.ask(f"/file/{held('part.png', PNG)['id']}", Range=asked)
    assert (answer.status, answer.data) == (status, PNG[first:last])


def test_the_file_of_a_hidden_record(wiki, brain, held):
    node = held("private.png", PNG)
    brain.ok("PATCH", f"/v1/nodes/{node['id']}", body={"tags": ["prv"]})
    assert wiki.ask(f"/file/{node['id']}").status == 404


def test_only_files_in_the_named_folder(wiki, held, files, tmp_path):
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    (files / "link.png").symlink_to(outside)
    (files / "folder").mkdir()
    os.mkfifo(files / "pipe")
    beside = files.with_name(files.name + "-beside")
    beside.mkdir()
    (beside / "a.png").write_bytes(PNG)
    refused = [held("link.png", None), held("folder", None), held("pipe", None), held("absent", None),
               held("o", None, path=str(outside)), held("b", None, path=str(beside / "a.png")),
               held("h", PNG, host="elsewhere"), held("k", None, kind="unknown", host=None, path=None)]
    for node in refused:
        assert wiki.ask(f"/file/{node['id']}").status == 404
        assert wiki.ask(f"/r/{node['id']}").status == 200


def test_a_link_swapped_while_the_file_is_opened(wiki, held, files, tmp_path, monkeypatch):
    node = held("swapped.png", PNG)
    outside = tmp_path / "secret.png"
    outside.write_bytes(PNG + b"outside")
    real_open = os.open

    def swap(path, flags, *rest, **more):
        if str(path).endswith("swapped.png"):
            (files / "swapped.png").unlink()
            (files / "swapped.png").symlink_to(outside)
        return real_open(path, flags, *rest, **more)

    monkeypatch.setattr(os, "open", swap)
    assert wiki.ask(f"/file/{node['id']}").status == 404
    assert (files / "swapped.png").is_symlink()


# --- who may ask, and how


def test_only_the_sign_in_proxy_is_answered(wiki):
    for given in (None, "", "wrong", SECRET + "x", SECRET[:-1], "\xff"):
        for path in ("/", "/wiki.css", "/all"):
            answer = wiki.ask(path, X_Wiki_Proxy_Secret=given)
            assert answer.status == 403 and "marsh" not in answer.text.lower()


def test_the_secret_comes_before_all_else(wiki):
    for method in ("TRACE", "BREW", "POST", "HEAD"):
        assert wiki.ask("/", method, X_Wiki_Proxy_Secret=None).status == 403
    with socket.create_connection(("127.0.0.1", wiki.server.server_address[1]), timeout=30) as connection:
        connection.sendall(b"POST / HTTP/1.1\r\nHost: wiki.example\r\nExpect: 100-continue\r\nContent-Length: 1\r\n\r\n")
        assert connection.recv(100).startswith(b"HTTP/1.1 403")


def test_reading_only(wiki):
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"):
        assert wiki.ask("/", method, b"x=1" if method == "POST" else None).status == 405
    assert wiki.ask("/", "HEAD").data == b""


def test_an_address_that_is_no_path(wiki, brain):
    page = brain.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Raw", "html": HOSTILE})
    for path in (f"xraw/{page['id']}", f"raw/{page['id']}", "*"):
        assert wiki.ask(path).status == 400
    for path in (f"/%72aw/{page['id']}", f"//raw/{page['id']}", f"/./raw/{page['id']}", f"http://x/raw/{page['id']}"):
        assert HOSTILE not in wiki.ask(path).text


def test_only_its_own_name(wiki):
    for host in ("evil.example", "wiki.example.evil.example", "wiki.example:81", "127.0.0.1"):
        assert wiki.ask("/", Host=host).status == 421


def test_every_answer_carries_the_common_headers(wiki, add, held):
    paths = ["/", "/all", "/search?q=marsh", "/wiki.css", "/nothing", "/%00", "/raw/x", "/file/x", "/tag/none", "/..", "/r/",
             "/r/" + "x" * 3000, f"/file/{held('c.png', PNG)['id']}", "//evil.example/"]
    answers = [wiki.ask(path) for path in paths]
    answers += [wiki.ask("/", X_Wiki_Proxy_Secret=None), wiki.ask("/", Host="x"), wiki.ask("/", "POST"), wiki.ask("/", "BREW"),
                wiki.ask("http://[/")]
    for answer in answers:
        assert answer.status < 500
        assert answer.headers["X-Content-Type-Options"] == "nosniff"
        assert answer.headers["Referrer-Policy"] == "no-referrer"
        assert answer.headers["Cache-Control"] == "no-store"
        assert answer.headers["Cross-Origin-Resource-Policy"] == "same-origin"
        policy, = answer.headers.get_all("Content-Security-Policy")
        assert "default-src 'none'" in policy and "unsafe" not in policy.partition("style-src")[0]
        assert not {"Set-Cookie", "Access-Control-Allow-Origin", "Date-Python"} & set(answer.headers)
    assert wiki.ask("//evil.example/").headers.get("Location") is None


def test_the_log_names_the_reader_and_no_words(wiki, capfd):
    wiki.ask("/search?q=whispered", X_Auth_Request_User="ada")
    wiki.ask("/all", X_Auth_Request_User="mallory", X_Wiki_Proxy_Secret="wrong")
    log = capfd.readouterr().err
    assert "ada GET /search 200" in log and "- GET /all 403" in log
    assert "whispered" not in log and "mallory" not in log and SECRET not in log


def test_an_empty_proxy_secret_is_refused(wiki, tmp_path):
    (tmp_path / "empty").write_text("\n")
    with pytest.raises(SystemExit):
        brain_wiki.Server({**wiki.config, "proxySecretFile": str(tmp_path / "empty")})
    with pytest.raises(KeyError):
        brain_wiki.Server({key: value for key, value in wiki.config.items() if key != "proxySecretFile"})


# --- the copy


def test_the_copy_stands_in_while_brain_is_down(wiki, brain, add, held, monkeypatch):
    long = "ü" * 64
    note = add("note", "Kept note", f"see [far](brain:{add('note', 'Other')['id']})", [long])
    page = brain.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Kept page", "html": HOSTILE})
    picture = held("kept.png", PNG)
    task = add("task", "Kept task", state="todo")
    # A record whose page cannot be made is told, and the rest is copied.
    broken, record = add("note", "Broken"), brain_wiki.Wiki.record

    def failing(self, node):
        return record(self, node) if node["id"] != broken["id"] else 1 / 0

    with monkeypatch.context() as patched:
        patched.setattr(brain_wiki.Wiki, "record", failing)
        count, failed = brain_wiki.Wiki(wiki.config).write_copy()
    assert count > 4 and failed == [broken["id"]]
    folder = wiki.server.wiki.folder
    assert len([entry for entry in folder.iterdir() if not entry.is_symlink()]) == 1
    late = add("note", "Too late")

    monkeypatch.setattr(wiki.server.wiki.brain, "url", "http://127.0.0.1:1")
    for path in ("/", "/all", "/all/task", f"/r/{note['id']}", f"/r/task:{task['number']}", f"/text/{page['id']}",
                 "/tag/" + brain_wiki.quote(long), "/search?q=kept"):
        answer = wiki.ask(path)
        assert answer.status == 200 and "brain is not answering. This is the copy of" in answer.text, path
    assert "Kept task" in wiki.ask("/search?q=TASK+kept").text
    kept = raw(wiki, page)
    assert kept.text == HOSTILE and kept.headers["Content-Security-Policy"] == brain_wiki.RAW_POLICY
    assert wiki.ask(f"/raw/{page['id']}").status == 303
    assert wiki.ask(f"/file/{picture['id']}").data == PNG
    for path in (f"/r/{late['id']}", f"/file/{late['id']}", "/tag/none"):
        assert wiki.ask(path).status == 503, path
    for path in ("/../next", "/%2e%2e/index.json", "/index.json", "/file/index.json", "/next"):
        assert wiki.ask(path).status == 404, path
    assert "Kept note" not in wiki.ask("/search?q=kept&kind=task").text
    # A copy that fails midway leaves the last one, and nothing else.
    before = os.readlink(folder / "current")
    with pytest.raises(brain_wiki.Down):
        brain_wiki.Wiki({**wiki.config, "brain": "http://127.0.0.1:1"}).write_copy()
    assert os.readlink(folder / "current") == before and len(list(folder.iterdir())) == 2


def copied_with(program, words):
    """The files of the copy that hold some WORDS."""
    return [path for path in (program.folder / "current").iterdir() if words.encode() in path.read_bytes()]


def test_a_record_hidden_while_the_copy_is_written(wiki, brain, add, monkeypatch):
    note, node = add("note", "Hidden meanwhile"), brain_wiki.Brain.node

    def late(self, ref):
        if ref == note["id"]:
            brain.ok("PATCH", f"/v1/nodes/{ref}", body={"tags": ["prv"]})
        return node(self, ref)

    program = brain_wiki.Wiki(wiki.config)
    with monkeypatch.context() as patched:
        patched.setattr(brain_wiki.Brain, "node", late)
        program.write_copy()
    assert "Hidden meanwhile" not in (program.folder / "current" / "index.json").read_text()
    # The lists were written before, so the next look must find it.
    assert copied_with(program, "Hidden meanwhile") and not program.copy_stands()
    program.write_copy()
    assert not copied_with(program, "Hidden meanwhile") and program.copy_stands()


@pytest.mark.parametrize("title", ["", " ", "\u200b"])
def test_a_hidden_record_with_a_blank_title_leaves_the_copy(wiki, brain, title):
    note = brain.ok("POST", "/v1/nodes", body={"kind": "note", "title": title, "body": "Words under a blank title"})
    program = brain_wiki.Wiki(wiki.config)
    program.write_copy()
    assert copied_with(program, "Words under a blank title") and program.copy_stands()
    brain.ok("PATCH", f"/v1/nodes/{note['id']}", body={"tags": ["prv"]})
    assert not program.copy_stands()
    program.write_copy()
    assert not copied_with(program, "Words under a blank title")


def test_a_record_hidden_after_its_page_failed(wiki, brain, add, monkeypatch):
    broken, record = add("note", "Broken title"), brain_wiki.Wiki.record
    program = brain_wiki.Wiki(wiki.config)
    with monkeypatch.context() as patched:
        patched.setattr(brain_wiki.Wiki, "record", lambda self, node: record(self, node) if node["id"] != broken["id"] else 1 / 0)
        assert program.write_copy()[1] == [broken["id"]]
    assert copied_with(program, "Broken title") and program.copy_stands()
    brain.ok("PATCH", f"/v1/nodes/{broken['id']}", body={"tags": ["prv"]})
    assert not program.copy_stands()


@pytest.mark.parametrize("change", [{"tags": ["prv"]}, {"deleted": True}])
def test_the_copy_names_no_card_that_was_hidden(wiki, brain, add, change):
    program, deck = brain_wiki.Wiki(wiki.config), add("note", "Deck of the marsh")
    card = brain.ok("POST", "/v1/nodes", body={"kind": "flashcard", "title": "Card of the deck", "props": {"front": "a", "back": "b"}})
    # Neither an untitled neighbour nor a finished one makes the copy look old.
    untitled = brain.ok("POST", "/v1/nodes", body={"kind": "note", "body": "Words without a title."})
    done = add("task", "Done beside the deck", state="done")
    for other in (card, untitled, done):
        brain.ok("POST", "/v1/edges", body={"src": other["id"], "type": "about", "dst": deck["id"]})
    program.write_copy()
    assert copied_with(program, "Card of the deck") and program.copy_stands()
    brain.ok("PATCH", f"/v1/nodes/{card['id']}", body=change)
    assert not program.copy_stands()
    program.write_copy()
    assert not copied_with(program, "Card of the deck") and program.copy_stands()


def test_when_the_copy_is_written_anew(wiki, brain, add, monkeypatch):
    program, note, other = brain_wiki.Wiki(wiki.config), add("note", "Copied note"), add("note", "Unrelated")
    card = brain.ok("POST", "/v1/nodes", body={"kind": "flashcard", "title": "Copied card", "props": {"front": "a", "back": "b"}})
    program.write_copy()
    folder = program.folder / "current"
    assert not (folder / program.copied(f"/r/{card['id']}")).exists()
    assert program.copy_stands()
    add("note", "One more")
    brain.ok("PATCH", f"/v1/nodes/{other['id']}", body={"body": "changed"})
    assert program.copy_stands()
    with monkeypatch.context() as patched:
        patched.setattr(program, "copy_hours", 0)
        assert not program.copy_stands()
    for node, change in ((note, {"tags": ["prv"]}), (other, {"deleted": True})):
        brain.ok("PATCH", f"/v1/nodes/{node['id']}", body=change)
        assert not program.copy_stands()
        program.write_copy()
        assert program.copy_stands()


def test_a_task_that_waits(wiki, brain, add):
    first, second = add("task", "Dig the ditch", state="todo"), add("task", "Lay the pipe", state="todo")
    brain.ok("POST", "/v1/edges", body={"src": second["id"], "type": "waits_for", "dst": first["id"]})
    page = lambda: main(wiki.ask(f"/r/task:{second['number']}"))  # noqa: E731
    assert f'not yet: waits for <a href="/r/task:{first["number"]}">Dig the ditch</a>' in page()
    brain.ok("PATCH", f"/v1/tasks/{first['id']}", body={"state": "done"})
    assert "May start" not in page()


@pytest.mark.parametrize("due", ["0001-01-01T00:00:00+00:00", "9999-12-31T23:59:00-12:00"])
def test_a_time_at_the_edge_of_the_calendar(wiki, due):
    for zone in ("America/New_York", "Asia/Tokyo"):
        program = brain_wiki.Wiki({**wiki.config, "zone": zone})
        assert program.when(due) and program.day(due)


def test_a_file_that_begins_with_comments():
    began = time.monotonic()
    assert brain_wiki.media_type((b"<!---->" * 200)[:1023] + b"x") is None
    assert brain_wiki.media_type(b"<!--" * 256) is None
    assert brain_wiki.media_type(b"<!-- a -- b --> <!---->\n<svg xmlns='x'>") == "image/svg+xml"
    assert time.monotonic() - began < 1


def test_a_brain_that_repeats_itself(wiki, monkeypatch):
    monkeypatch.setattr(wiki.server.wiki.brain, "get", lambda *path, **query: {"results": [{"id": "a"}]})
    with pytest.raises(RuntimeError):
        wiki.server.wiki.brain.every("note")


def test_many_headings_of_one_name():
    began = time.monotonic()
    text = brain_wiki.Text("## Same\n\n" * 20000 + "## Same 2\n", lambda *name: None)
    assert len({name for _, name, _ in text.headings}) == 20001 and time.monotonic() - began < 30


def test_a_reference_with_odd_authors(wiki, brain):
    node = brain.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Odd", "props": {"author": 7, "issued": [1]}})
    assert wiki.ask(f"/r/{node['id']}").status == 200


def test_a_refusal_is_not_an_outage(wiki, monkeypatch):
    """The copy never answers for a brain that is there and says no."""
    monkeypatch.setattr(wiki.server.wiki.brain, "token", "revoked")
    answer = wiki.ask("/all")
    assert answer.status == 500 and "copy of" not in answer.text and "revoked" not in answer.text
