"""The files brain keeps: uploads and downloads, who may see one, and what a
broken, oversized or curious request leaves behind and learns."""

import errno
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import psycopg
import pytest

import brain_files
import brain_location
import brain_server
from conftest import SRC, client, secret, serving
from test_cli import CLI

LARGEST = 300_000
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
UNKNOWN = "00000000-0000-0000-0000-000000000000"


@pytest.fixture(scope="module")
def files(cluster, service_config, tmp_path_factory):
    cluster["psql"]("CREATE DATABASE brain_files OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db="brain_files")
    folder = tmp_path_factory.mktemp("files")
    config = {**service_config, "database": f"host={cluster['sockets']} dbname=brain_files user=brain",
              "files": {"directory": str(folder), "fileBytes": LARGEST, "totalBytes": 100_000_000}}
    brain_server.migrate(config)
    with brain_server.make_server(config) as server, serving(server) as url:
        yield SimpleNamespace(api=client(url, config), folder=folder, config=config, server=server, url=url)
    # Whatever a test did, no upload was left half way and nothing kept that has another name than its checksum.
    for path in folder.iterdir():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == path.name


def send(files, data, token="owner", **record):
    return files.api("POST", "/v1/files", raw=data, token=token, headers={"X-Brain-File": json.dumps(record)})


def keep(files, data, token="owner", **record):
    response = send(files, data, token, **record)
    assert response.status == 200, response.body
    return response.json()


def note(files, **fields):
    return files.api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Day", **fields})["id"]


def content(files, ref, token="owner", method="GET", **headers):
    return files.api(method, f"/v1/nodes/{ref}/content", token=token,
                     headers={name.replace("_", "-"): value for name, value in headers.items()})


def attached(ref):
    return [{"type": "attached", "to": ref}]


def state(files):
    """What an upload that failed must leave as it was."""
    with psycopg.connect(files.config["database"].replace("user=brain", "user=postgres")) as conn:
        rows = conn.execute("SELECT (SELECT count(*) FROM node), (SELECT count(*) FROM held_file),"
                            " (SELECT count(*) FROM change)").fetchone()
    return rows, sorted(path.name for path in files.folder.iterdir()), files.server.files.running


def eventually(check):
    until = time.monotonic() + 10
    while not check():
        assert time.monotonic() < until
        time.sleep(0.02)


def raw(files, head, body=b"", token="owner", finish=True):
    """Send a request as written; the status and body of the answer."""
    address = urlsplit(files.url)
    with socket.create_connection((address.hostname, address.port), timeout=20) as conn:
        conn.sendall((f"{head}\r\nHost: x\r\nAuthorization: Bearer {secret(token)}\r\n"
                      'X-Brain-File: {"tags": []}\r\n\r\n').encode() + body)
        if finish:
            conn.shutdown(socket.SHUT_WR)
        answer = b""
        while part := conn.recv(65536):
            answer += part
    return int(answer.split()[1]), answer.partition(b"\r\n\r\n")[2]


def begun_upload():
    return (f"POST /v1/files HTTP/1.1\r\nContent-Length: 100000\r\nAuthorization: Bearer {secret('owner')}\r\n"
            'X-Brain-File: {"tags": []}\r\n\r\n').encode()


# --- keeping and giving back ------------------------------------------------------

def test_a_file_comes_back_byte_for_byte_with_its_record(files):
    data = PNG * 200
    made = keep(files, data, title="Owls", body="Two of them", tags=["trip"], props={"filename": "owls.png"},
                occurred_at="2026-12-24T14:30:00Z")
    digest = hashlib.sha256(data).hexdigest()
    assert (made["kind"], made["title"], made["body"], made["tags"]) == ("file", "Owls", "Two of them", ["trip"])
    assert made["props"] == {"filename": "owls.png", "location": {"kind": "object"}, "sha256": digest,
                             "size": len(data), "mime": "image/png"}
    got = content(files, made["id"])
    assert (got.status, got.body, got.headers["Content-Type"]) == (200, data, "image/png")
    assert got.headers["ETag"] == f'"{digest}"' and got.headers["Accept-Ranges"] == "bytes"
    assert got.headers["X-Content-Type-Options"] == "nosniff" and "sandbox" in got.headers["Content-Security-Policy"]
    kept = files.folder / digest
    assert kept.read_bytes() == data and kept.stat().st_mode & 0o777 == 0o600
    assert files.api.ok("GET", "/v1/search?q=owls")["results"][0]["id"] == made["id"]


def test_an_empty_file_is_a_file(files):
    made = keep(files, b"", tags=[])
    assert content(files, made["id"]).body == b""
    assert content(files, made["id"], Range="bytes=0-").status == 416


def test_head_says_what_get_would_without_the_file(files):
    nid = keep(files, PNG, tags=[])["id"]
    head = content(files, nid, method="HEAD", Range="bytes=0-3")
    assert (head.status, head.body, head.headers["Content-Length"]) == (200, b"", str(len(PNG)))
    assert content(files, UNKNOWN, method="HEAD").status == 404
    assert files.api("HEAD", "/v1/whoami").status == 405


@pytest.mark.parametrize(("asked", "start", "end"), [
    ("bytes=0-0", 0, 1), ("bytes=10-19", 10, 20), ("bytes=1000-", 1000, None), ("bytes=-5", -5, None),
    ("bytes=0-99999999", 0, None), ("bytes=-99999999", 0, None), ("bytes=1031-1031", 1031, None)])
def test_a_range(files, asked, start, end):
    nid = keep(files, PNG, tags=[])["id"]
    got = content(files, nid, Range=asked)
    want = PNG[start:end]
    assert got.body == want and got.headers["Content-Length"] == str(len(want))
    if len(want) == len(PNG):
        assert got.status == 200
    else:
        first = start % len(PNG)
        assert got.status == 206
        assert got.headers["Content-Range"] == f"bytes {first}-{first + len(want) - 1}/{len(PNG)}"


@pytest.mark.parametrize("asked", ["bytes=1032-", "bytes=99999-100000", "bytes=-0"])
def test_a_range_outside_the_file(files, asked):
    got = content(files, keep(files, PNG, tags=[])["id"], Range=asked)
    assert (got.status, got.headers["Content-Range"]) == (416, f"bytes */{len(PNG)}")


@pytest.mark.parametrize("asked", ["bytes=0-1,5-6", "bytes=9-3", "bytes=-", "lines=0-1", "bytes=a-b",
                                   "bytes=" + "9" * 40 + "-"])
def test_what_is_no_single_range_gets_the_whole_file(files, asked):
    got = content(files, keep(files, PNG, tags=[])["id"], Range=asked)
    assert (got.status, got.body) == (200, PNG)


def test_a_range_of_another_version_gets_the_whole_file(files):
    made = keep(files, PNG, tags=[])
    assert content(files, made["id"], Range="bytes=0-1", If_Range='"other"').body == PNG
    assert content(files, made["id"], Range="bytes=0-1", If_Range=f'"{made["props"]["sha256"]}"').status == 206


@pytest.mark.parametrize(("data", "mime"), [
    (b"\xff\xd8\xff\xe0", "image/jpeg"), (b"GIF89a<script>", "image/gif"), (b"RIFF\0\0\0\0WEBPVP8 ", "image/webp"),
    (b"\0\0\0\x20ftypheic", "image/heic"), (b"RIFF\0\0\0\0WAVEfmt ", "audio/wav"), (b"ID3\x04", "audio/mpeg"),
    (b"\0\0\0\x20ftypM4A ", "audio/mp4"), (b"OggS\0", "audio/ogg"), (b"\0\0\0\x20ftypisom", "video/mp4"),
    (b"\0\0\0\x14ftypqt  ", "video/quicktime"), (b"\x1a\x45\xdf\xa3\x9f\x42\x82\x84webm", "video/webm")])
def test_pictures_sound_and_film_may_be_shown(files, data, mime):
    got = content(files, keep(files, data, tags=[])["id"])
    assert got.headers["Content-Type"] == mime and got.headers["Content-Disposition"].startswith("inline;")


@pytest.mark.parametrize("data", [
    b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>", b"<!doctype html><script>alert(1)</script>",
    b" \x89PNG\r\n\x1a\n", b"%PDF-1.7", b"MZ\x90", b"RIFF\0\0\0\0AVI ", b"\0\0\0\x20ftypevil", b"plain"])
def test_everything_else_is_only_a_download(files, data):
    got = content(files, keep(files, data, tags=[], props={"filename": "photo.jpg"})["id"])
    assert got.headers["Content-Type"] == "application/octet-stream"
    assert got.headers["Content-Disposition"].startswith("attachment;")


@pytest.mark.parametrize(("name", "bare"), [
    ("../../etc/passwd", "passwd"), ("/abs/olute.jpg", "olute.jpg"), ("C:\\temp\\x.png", "x.png"), ("..", "file"),
    (".bashrc", "bashrc"), ("-rf", "rf"), ('a"; filename="b.html', 'a"; filename="b.html'),
    ("λόφος ü.jpg", "λόφος ü.jpg"),
    ("gpj.\u202eexe", "gpj.exe"), ("\u00a0", "file"), ("a\u2028b", "ab"), ("a/", "file"), ("%0d%0aX: y", "%0d%0aX: y")])
def test_a_name_in_the_header_is_bare_and_cannot_end_it(files, name, bare):
    got = content(files, keep(files, b"x", tags=[], props={"filename": name})["id"])
    header = got.headers["Content-Disposition"]
    match = re.fullmatch(r"""attachment; filename="([A-Za-z0-9 ._()-]+)"; filename\*=UTF-8''([A-Za-z0-9._~%-]+)""",
                         header)
    assert match and unquote(match[2]) == bare and got.headers["X"] is None


def test_a_long_name_is_cut_before_its_ending():
    name = brain_location.bare_name("λ" * 3000 + ".jpeg")
    assert len(name.encode()) <= 200 and name.endswith("λ.jpeg")
    assert len(brain_location.bare_name("x" * 5000)) == 200


@pytest.mark.parametrize("name", ["a\0b", "a\nb", "a\r\nX-Evil: 1", "", 7, "\ud800"])
def test_a_name_that_is_none_is_refused(files, name):
    before = state(files)
    assert send(files, b"x", tags=[], props={"filename": name}).status == 400
    assert state(files) == before


# --- who sees it ------------------------------------------------------------------

def test_a_file_takes_the_tags_of_what_it_is_attached_to(files):
    entry = files.api.ok("POST", "/v1/journal",
                         body={"date": "2026-12-24", "body": "Owls", "tags": ["own", "walk"]})["id"]
    made = keep(files, PNG, links=attached(entry))
    assert made["tags"] == made["inherited_tags"] == ["own", "walk"]
    assert content(files, made["id"]).body == PNG
    assert content(files, made["id"], token="agents").status == 404
    parts = files.api.ok("GET", f"/v1/items/{entry}")["parts"]
    assert [(part["id"], part["relation"]) for part in parts] == [(made["id"], "attached")]
    assert keep(files, PNG, links=attached(entry), tags=[])["tags"] == []
    assert keep(files, PNG, links=attached(note(files)))["tags"] == []


@pytest.mark.parametrize("record", [{}, {"tags": None}, {"tags": ""}, {"title": "Mine"}])
def test_a_file_nobody_was_named_for_is_a_question(files, record):
    before = state(files)
    refused = send(files, PNG, **record)
    assert refused.status == 400 and "who may see this file?" in refused.json()["error"]
    other = send(files, PNG, **record, links=[{"type": "about", "to": note(files)}])
    assert other.status == 400 and "who may see this file?" in other.json()["error"]
    assert state(files)[1:] == before[1:]


def test_a_file_out_of_sight_is_not_there_whatever_the_reason(files):
    hidden = keep(files, PNG + b"hidden", tags=["own"])["id"]
    deleted = keep(files, PNG + b"deleted", tags=[])
    files.api.ok("PATCH", f"/v1/nodes/{deleted['id']}", body={"deleted": True})
    plain = note(files)
    for ref in (hidden, deleted["id"], plain, UNKNOWN, hidden[-8:], "client:none"):
        got = content(files, ref, token="agents", Range="bytes=999999-")
        assert (got.status, got.json()) == (404, {"error": f"no file {ref} kept by brain within your clearance"})
    # Nor by its checksum, for anybody.
    for ref in (deleted["props"]["sha256"], "sha256:" + deleted["props"]["sha256"]):
        assert content(files, ref).status in (400, 404)
    assert (files.folder / deleted["props"]["sha256"]).exists()
    files.api.ok("PATCH", f"/v1/nodes/{deleted['id']}", body={"deleted": False})
    assert content(files, deleted["id"], token="agents").status == 200


def test_hiding_a_record_hides_its_file(files):
    nid = keep(files, PNG, tags=[], token="agents")["id"]
    assert content(files, nid, token="agents").status == 200
    files.api.ok("PATCH", f"/v1/nodes/{nid}", body={"add_tags": ["own"]})
    assert content(files, nid, token="agents").status == 404


def test_an_upload_tells_nothing_of_a_parent_out_of_sight(files):
    parent = note(files, tags=["own"])
    before = state(files)
    answers = [send(files, PNG, token="agents", links=attached(ref)) for ref in (parent, UNKNOWN)]
    assert [answer.status for answer in answers] == [404, 404]
    assert answers[0].body == answers[1].body
    assert send(files, PNG, token="agents", tags=["own"]).status == 403
    assert state(files) == before


def test_an_upload_does_not_tell_that_the_content_was_there(files):
    data = os.urandom(5000)
    first = keep(files, data, tags=["own"], props={"filename": "mine"})
    second = keep(files, data, token="agents", tags=[], props={"filename": "theirs"})
    new = keep(files, os.urandom(5000), token="agents", tags=[], props={"filename": "theirs"})
    varies = {"id", "created_at", "updated_at"}
    assert {k: v for k, v in second.items() if k not in varies | {"props"}} == \
        {k: v for k, v in new.items() if k not in varies | {"props"}}
    assert first["id"] not in json.dumps(second)
    assert len([p for p in files.folder.iterdir() if p.name == first["props"]["sha256"]]) == 1
    # Each record counts whole, so that what room is left does not tell it either.
    with psycopg.connect(files.config["database"].replace("user=brain", "user=postgres")) as conn:
        assert conn.execute("SELECT sum(size) FROM held_file WHERE sha256 = %s",
                            (first["props"]["sha256"],)).fetchone() == (10000,)


def test_two_uploads_of_one_content_at_once(files):
    data, answers = os.urandom(200_000), []
    threads = [threading.Thread(target=lambda: answers.append(send(files, data, tags=[]))) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [answer.status for answer in answers] == [200] * 6
    ids = {answer.json()["id"] for answer in answers}
    assert len(ids) == 6 and all(content(files, nid).body == data for nid in ids)


@pytest.mark.parametrize("token", ["reader", "tasks", "notes", "reviews", "projector", "acknowledge", None])
def test_narrow_tokens_keep_no_files(files, token):
    before = state(files)
    assert send(files, PNG, token=token, tags=[]).status == (403 if token else 401)
    assert state(files) == before


def test_which_tokens_read_a_file(files):
    nid = keep(files, PNG, tags=[])["id"]
    for token in ("reader", "agents", "chatbots", "laptop"):
        assert content(files, nid, token=token).body == PNG
    for token in ("tasks", "notes", "reviews", "projector", "acknowledge"):
        assert content(files, nid, token=token).status == content(files, UNKNOWN, token=token).status == 403
    assert content(files, nid, token=None).status == 401


def test_the_table_is_seen_and_written_by_the_rules_of_the_record(files):
    hidden, open_ = (keep(files, PNG, tags=tags)["id"] for tags in (["own"], []))
    with brain_server.connect(files.config) as conn, conn.cursor() as cur:
        assert cur.execute("SELECT count(*) AS n FROM held_file").fetchone() == {"n": 0}  # nobody asks: nothing
        actor = brain_server.SYSTEM_ACTOR
        brain_server.set_context(cur, files.config, actor, [], "owner", "")
        cur.execute("SELECT node_id::text FROM held_file WHERE node_id = ANY(%s::uuid[])", ([hidden, open_],))
        assert cur.fetchall() == [{"node_id": open_}]
        for change in ("UPDATE held_file SET size = 0", "DELETE FROM held_file"):
            assert cur.execute(change).rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("INSERT INTO held_file VALUES (%s, %s, 0, 'x')", (hidden, "0" * 64))


# --- the record of a kept file ----------------------------------------------------

def test_nobody_says_that_brain_keeps_a_file_it_was_not_sent(files):
    held = keep(files, PNG, tags=["own"])["props"]
    claims = [{"location": {"kind": "object"}}, {"location": held["location"], "sha256": held["sha256"]}]
    for props in claims:
        assert files.api("POST", "/v1/nodes", body={"kind": "file", "props": props}).status == 400
        other = files.api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "n", "props": props})["id"]
        assert files.api("PATCH", f"/v1/nodes/{other}", body={"kind": "file"}).status == 400
    claim = files.api.ok("POST", "/v1/nodes", body={"kind": "file", "props": {"sha256": held["sha256"], "size": 1}},
                         token="agents")["id"]
    assert files.api("PATCH", f"/v1/nodes/{claim}", body={"set_props": claims[0]}).status == 400
    assert content(files, claim).status == 404
    for props in ({"sha256": "0" * 64}, {"mime": "text/html"}, {"size": 1}, {"location": {"kind": "unknown"}},
                  {"path_copy": {}}):
        assert send(files, PNG, tags=[], props=props).status == 400
    for field in ({"kind": "note"}, {"trust": "owner"}, {"scope": "x"}, {"props": []}):
        assert send(files, PNG, tags=[], **field).status == 400


def test_an_edit_leaves_what_brain_says_of_a_kept_file(files):
    made = keep(files, PNG, tags=[], props={"filename": "a.png"})
    url, own = f"/v1/nodes/{made['id']}", {k: v for k, v in made["props"].items() if k != "filename"}
    for change in ({"kind": "note"}, {"set_props": {"sha256": "0" * 64}},
                   {"set_props": {"location": {"kind": "unknown"}}}, {"unset_props": ["location"]},
                   {"props": {"mime": "text/html"}}, {"set_props": {"size": True}}):
        assert files.api("PATCH", url, body=change).status == 400, change
    assert files.api.ok("PATCH", url, body={"props": {"filename": "b.png"}})["props"] == {**own, "filename": "b.png"}
    assert files.api.ok("PATCH", url, body={"props": made["props"], "title": "New"})["props"] == made["props"]
    assert files.api.ok("PATCH", url, body={"set_props": {"duration": 3}, "body": "Said"})["props"]["duration"] == 3
    assert content(files, made["id"]).body == PNG


# --- uploads that fail ------------------------------------------------------------

@pytest.mark.parametrize("length", [None, "-1", "ten", "1e3", "5, 5", "+5", ""])
def test_an_upload_needs_its_length(files, length):
    before = state(files)
    head = "POST /v1/files HTTP/1.1" + ("" if length is None else f"\r\nContent-Length: {length}")
    assert raw(files, head, b"hello")[0] == 411
    assert raw(files, "POST /v1/files HTTP/1.1\r\nTransfer-Encoding: chunked", b"5\r\nhello\r\n0\r\n\r\n")[0] == 411
    assert raw(files, "POST /v1/files HTTP/1.1\r\nContent-Length: 5\r\nContent-Length: 6", b"hello")[0] == 411
    assert state(files) == before


def test_a_client_that_leaves_half_way_leaves_nothing(files):
    before = state(files)
    status, body = raw(files, "POST /v1/files HTTP/1.1\r\nContent-Length: 100000", PNG)
    assert status == 400 and b"did not arrive whole" in body
    # Gone without a word, and before the answer.
    address = urlsplit(files.url)
    with socket.create_connection((address.hostname, address.port)) as conn:
        conn.sendall(begun_upload() + PNG)
        eventually(lambda: files.server.files.running == 1)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")
    eventually(lambda: state(files) == before)


def test_more_bytes_than_were_announced(files):
    before = state(files)
    status, body = raw(files, "POST /v1/files HTTP/1.1\r\nContent-Length: 5", b"hello, and more")
    assert status == 400 and b"more bytes" in body
    smuggled = f"GET /v1/whoami HTTP/1.1\r\nAuthorization: Bearer {secret('owner')}\r\n\r\n".encode()
    assert b"actor" not in raw(files, "POST /v1/files HTTP/1.1\r\nContent-Length: 5", b"hello" + smuggled)[1]
    assert state(files) == before


def test_a_client_that_stops_or_crawls_is_let_go(files, monkeypatch):
    before = state(files)
    monkeypatch.setattr(brain_server.Handler, "timeout", 0.3)
    assert raw(files, "POST /v1/files HTTP/1.1\r\nContent-Length: 100000", PNG, finish=False)[0] == 400
    monkeypatch.setattr(brain_server.Handler, "timeout", 60)
    monkeypatch.setattr(brain_files, "GRACE", 0.2)
    address = urlsplit(files.url)
    with socket.create_connection((address.hostname, address.port), timeout=20) as conn:
        conn.sendall(begun_upload())
        with pytest.raises(OSError):
            for _ in range(200):
                conn.sendall(b"x")
                time.sleep(0.05)
    eventually(lambda: state(files) == before)


def test_a_reader_that_stops_is_let_go_and_holds_no_connection(files, monkeypatch, cluster):
    data = os.urandom(LARGEST)
    nid = keep(files, data, tags=[])["id"]
    monkeypatch.setattr(brain_server.Handler, "timeout", 1)
    begun, ended = threading.Event(), threading.Event()
    send_part = brain_server.Handler.send_part

    def watched(self, *args):
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        begun.set()
        try:
            send_part(self, *args)
        finally:
            ended.set()
    monkeypatch.setattr(brain_server.Handler, "send_part", watched)
    address = urlsplit(files.url)
    with socket.socket() as conn:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        conn.connect((address.hostname, address.port))
        conn.sendall((f"GET /v1/nodes/{nid}/content HTTP/1.1\r\n"
                      f"Authorization: Bearer {secret('owner')}\r\n\r\n").encode())
        assert begun.wait(10) and not ended.is_set()
        with psycopg.connect(files.config["database"].replace("user=brain", "user=postgres")) as db:
            assert db.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = 'brain_files'"
                              " AND usename = 'brain'").fetchone() == (0,)
        assert ended.wait(10)


def test_a_file_too_large_is_refused_and_the_client_told(files):
    before = state(files)
    refused = send(files, bytes(LARGEST + 1), tags=[])
    assert refused.status == 413 and str(LARGEST) in refused.json()["error"]
    assert send(files, bytes(6_000_000), tags=[]).status == 413
    assert state(files) == before
    keep(files, bytes(LARGEST), tags=[])


def test_no_room_is_told_the_same_whatever_the_size(files):
    keep(files, PNG, tags=["own"])  # one there is at least
    before = state(files)
    with psycopg.connect(files.config["database"].replace("user=brain", "user=postgres")) as conn:
        held = int(conn.execute("SELECT sum(size) FROM held_file").fetchone()[0])

    def limited(total):
        return {**files.config, "files": {**files.config["files"], "fileBytes": 1000, "totalBytes": total}}
    with brain_server.make_server(limited(held + 999)) as server, serving(server) as url:
        small = SimpleNamespace(api=client(url))
        answers = [send(small, data, tags=[]) for data in (b"", b"x", bytes(1000))]
        assert {(a.status, a.body) for a in answers} == {(507, answers[0].body)}
        assert "no room" in answers[0].json()["error"] and state(files) == before
    with brain_server.make_server(limited(held + 1001)) as server, serving(server) as url:
        small = SimpleNamespace(api=client(url))
        # One under way takes the room of a whole file.
        server.files.running = 1
        assert send(small, b"x", tags=[]).status == 507
        server.files.running = 0
        assert [send(small, b"ab", tags=[]).status for _ in range(2)] == [200, 507]


def test_a_full_disk(files, monkeypatch):
    before = state(files)

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(brain_server.os, "fsync", full)
    refused = send(files, PNG + b"full", tags=[])
    assert refused.status == 507 and "disk" in refused.json()["error"]
    assert state(files) == before


def test_a_record_that_fails_at_the_end_puts_no_file_in_place(files, monkeypatch):
    parent, data = note(files), os.urandom(3000)
    receive = brain_server.Handler.receive

    def deleted_meanwhile(self, *args):
        files.api.ok("PATCH", f"/v1/nodes/{parent}", body={"deleted": True})
        return receive(self, *args)
    monkeypatch.setattr(brain_server.Handler, "receive", deleted_meanwhile)
    assert send(files, data, links=attached(parent)).status == 404
    assert not (files.folder / hashlib.sha256(data).hexdigest()).exists()
    assert not list(files.folder.glob(brain_files.HALF + "*"))


def test_a_refused_record_is_told_before_the_file_is_read(files, monkeypatch):
    monkeypatch.setattr(brain_server.Handler, "receive", lambda *args: pytest.fail("the file was read"))
    for record in ({}, {"links": attached(UNKNOWN), "tags": []}, {"tags": ["a b"]}):
        assert send(files, PNG, **record).status in (400, 404)
    for header in ("[]", "{", "[" * 50000, "nothing"):
        assert files.api("POST", "/v1/files", raw=PNG, headers={"X-Brain-File": header}).status == 400


def test_the_header_may_be_written_as_utf_8(files):
    got = raw(files, 'POST /v1/files HTTP/1.1\r\nX-Brain-File: {"title": "λόφος", "tags": []}\r\n'
                     'Content-Length: 1', b"x")
    assert got[0] == 200 and json.loads(got[1])["title"] == "λόφος"


# --- without a folder, and with a damaged one -------------------------------------

def test_a_brain_without_the_setting_says_so_and_is_as_it_was(api):
    refused = api("POST", "/v1/files", raw=PNG, headers={"X-Brain-File": '{"tags": []}'})
    assert (refused.status, refused.json()["error"]) == (501, brain_server.NO_FILES)
    made = api.ok("POST", "/v1/nodes", body={"kind": "file", "title": "Elsewhere"})
    assert made["props"] == {"location": {"kind": "unknown"}}
    assert api("GET", f"/v1/nodes/{made['id']}/content").json()["error"] == brain_server.NO_FILES


def test_check_files_names_what_is_wrong_and_changes_nothing(files, tmp_path, capsys):
    folder = tmp_path / "checked"
    folder.mkdir()
    config = {**files.config, "files": {**files.config["files"], "directory": str(folder)}}
    for path in files.folder.iterdir():
        (folder / path.name).write_bytes(path.read_bytes())
    with brain_server.make_server(config) as server, serving(server) as url:
        some = SimpleNamespace(api=client(url))
        gone, bad, short = (keep(some, os.urandom(1000), tags=["own"]) for _ in range(3))
        assert brain_server.check_files(config) == 0
        sound = capsys.readouterr().out.strip().splitlines()[-1]
        assert re.fullmatch(r"\d+ records, \d+ files, \d+ of them named by no record", sound)
        (folder / gone["props"]["sha256"]).unlink()
        (folder / bad["props"]["sha256"]).write_bytes(bytes(1000))
        (folder / short["props"]["sha256"]).write_bytes(b"")
        stray = hashlib.sha256(b"stray").hexdigest()
        (folder / stray).write_bytes(b"stray")
        before = sorted((path.name, path.read_bytes()) for path in folder.iterdir())
        for made in (gone, short):
            got = content(some, made["id"])
            assert got.status == 500 and "missing or damaged" in got.json()["error"]
        capsys.readouterr()
        assert brain_server.check_files(config) == 1
    said = capsys.readouterr().out
    assert f"record {gone['id']}: its file {gone['props']['sha256']} is missing" in said
    for made in (bad, short):
        assert f"file {made['props']['sha256']}: its checksum is " in said and made["id"] in said
    assert stray not in said and "record " + bad["id"] not in said
    assert sorted((path.name, path.read_bytes()) for path in folder.iterdir()) == before


def test_what_a_crash_left_half_way_goes_at_the_next_start(tmp_path):
    settings = {"directory": str(tmp_path), "fileBytes": 1, "totalBytes": 1}
    (tmp_path / (brain_files.HALF + "x")).write_bytes(b"x")
    (tmp_path / ("0" * 64)).write_bytes(b"")
    brain_files.Store(settings)
    assert [path.name for path in tmp_path.iterdir()] == ["0" * 64]
    with pytest.raises(SystemExit):
        brain_files.Store({**settings, "directory": str(tmp_path / "none")})


# --- the command line -------------------------------------------------------------

@pytest.fixture
def brain(files, cluster, tmp_path):
    def run(*args, ok=True, token="owner"):
        env = {**os.environ, "BRAIN_URL": files.url, "BRAIN_TOKEN_FILE": str(cluster["root"] / f"{token}.token"),
               "BRAIN_AGENT": "1", "PYTHONPATH": str(SRC), "BRAIN_NOTE_TAGS": ""}
        done = subprocess.run([sys.executable, "-I", "-c", CLI, *args], capture_output=True,
                              text=True, env=env, cwd=tmp_path)
        assert (done.returncode == 0) == ok, done.stderr
        return done.stdout if ok else done.stderr
    return run


def test_the_command_line_adds_a_file_and_gets_it(files, brain, tmp_path):
    (tmp_path / "photo ü.png").write_bytes(PNG)
    parent = note(files, tags=["prv"])
    assert "prv" in brain("add", "file", "photo ü.png", "--link", "attached:" + parent)
    made = json.loads(brain("--json", "add", "file", str(tmp_path / "photo ü.png"), "--title", "Owls", "--public",
                            "--body", "Two", "--id", "client:owls"))
    assert (made["title"], made["props"]["filename"], made["tags"], made["body"]) == ("Owls", "photo ü.png", [], "Two")
    assert "kept by brain: 1032 bytes, image/png" in brain("show", made["id"])
    (tmp_path / "photo ü.png").unlink()
    assert brain("get", "client:owls") == "photo ü.png\n" and (tmp_path / "photo ü.png").read_bytes() == PNG
    (tmp_path / "photo ü.png").write_bytes(b"mine")
    assert "exists" in brain("get", made["id"], ok=False) and (tmp_path / "photo ü.png").read_bytes() == b"mine"
    brain("get", made["id"], "--force")
    assert (tmp_path / "photo ü.png").read_bytes() == PNG
    brain("get", made["id"], "-o", "other")
    (tmp_path / "dangling").symlink_to("nowhere")
    assert "exists" in brain("get", made["id"], "-o", "dangling", ok=False)
    assert "HTTP 404" in brain("get", parent, ok=False)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["dangling", "other", "photo ü.png"]


@pytest.mark.parametrize("name", ["../../out", "/tmp/brain-files-test-out", ".out"])
def test_get_writes_only_here(files, brain, tmp_path, name):
    nid = keep(files, b"x", tags=[], props={"filename": name})["id"]
    written = brain("get", nid).strip()
    assert written in ("out", "brain-files-test-out") and (tmp_path / written).read_bytes() == b"x"


def test_get_puts_nothing_there_that_did_not_arrive_whole(files, brain, tmp_path):
    made = keep(files, os.urandom(1000), tags=[], props={"filename": "a"})
    (files.folder / made["props"]["sha256"]).rename(tmp_path / "aside")
    damaged = files.folder / made["props"]["sha256"]
    damaged.write_bytes(bytes(1000))
    try:
        assert "did not arrive whole" in brain("get", made["id"], ok=False)
    finally:
        (tmp_path / "aside").replace(damaged)
    assert not list(tmp_path.iterdir())


def test_add_file_asks_and_refuses_before_it_sends(files, brain, tmp_path):
    (tmp_path / "a.png").write_bytes(PNG)
    before = state(files)
    assert "who may see this file?" in brain("add", "file", "a.png", ok=False)
    assert "no file b.png here" in brain("add", "file", "b.png", "--public", ok=False)
    assert "no file ." in brain("add", "file", ".", "--public", ok=False)
    assert "--title" in brain("add", "note", "a", "--title", "b", ok=False)
    assert "no file" in brain("journal", "add", "2026-12-24", "--body", "x", "--public", "--file", "b.png", ok=False)
    assert state(files) == before


def test_a_record_that_only_tells_of_a_file_is_made_as_before(files, brain, tmp_path):
    (tmp_path / "clip.mp4").write_bytes(PNG)
    location = {"kind": "path", "host": "studio", "path": "/clip.mp4"}
    for title in ("Clip", "clip.mp4"):
        made = json.loads(brain("--json", "add", "file", title, "--prop", "location=" + json.dumps(location)))
        assert made["title"] == title and made["props"] == {"location": location}
    assert "a record only" in brain("add", "file", "clip.mp4", "--prop", "duration=3")


def test_a_journal_entry_with_files(files, brain, tmp_path):
    (tmp_path / "a.png").write_bytes(PNG)
    (tmp_path / "memo").write_bytes(b"OggS")
    made = json.loads(brain("--json", "journal", "add", "2026-12-24", "--body", "Owls", "-t", "own",
                            "--file", "a.png", "--file", "memo"))
    assert [(f["title"], f["tags"], f["props"]["mime"]) for f in made["files"]] == \
        [("a.png", ["own"], "image/png"), ("memo", ["own"], "audio/ogg")]
    assert len(files.api.ok("GET", f"/v1/items/{made['id']}")["parts"]) == 2
    (tmp_path / "big").write_bytes(bytes(LARGEST + 1))
    said = brain("journal", "add", "2026-12-24", "--body", "Again", "--public", "--file", "a.png", "--file", "big",
                 ok=False)
    assert "larger than brain takes" in said and "1 of its 2 files" in said and "--link attached:" in said
