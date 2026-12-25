"""Search by meaning (docs/API.md §4): what is embedded and when, what a
search finds by it, and that neither tells of a record hidden from the
caller. The model here is a fake one on a Unix socket, which knows a few
words that mean the same; the real one is measured by nix/meaning-check.nix."""

import json
import math
import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlencode

import pytest

import brain_format
import brain_meaning
import brain_query
import brain_server
from conftest import SRC, client, serving
from test_cli import CLI
from test_notes import mcp

# Words of one line mean the same to the fake model; every other word is its own meaning.
SAME = [line.split() for line in (
    "outage blackout stromausfall", "generator diesel", "bread loaf sourdough", "bicycle bike fahrrad",
    "doctor physician", "money cash", "ship vessel")]
MEANS = {word: line[0] for line in SAME for word in line}
FRAME = re.compile(r"title: |\| text: |task: search result \| query: ")


def fake_vector(text):
    vector = [0.0] * brain_meaning.DIMENSIONS
    for word in re.findall(r"\w+", FRAME.sub(" ", text).lower()):
        word = MEANS.get(word, word)
        vector[int(uuid.uuid5(uuid.NAMESPACE_OID, word).hex, 16) % len(vector)] += 1
    return vector if any(vector) else [1.0] * len(vector)


class FakeModel(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path):
        self.path, self.asked, self.before = path, [], lambda texts: None
        super().__init__(path, Handler)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        texts = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
        self.server.asked += texts
        status = self.server.before(texts) or 200
        said, status = (status, 200) if isinstance(status, bytes) else (None, status)
        data = [{"index": i, "embedding": fake_vector(text)} for i, text in enumerate(texts)]
        answer = json.dumps({"data": data[::-1]} if status == 200 else {"error": {}}).encode()
        answer = said or answer
        self.send_response(status)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)


@pytest.fixture(scope="module")
def home(cluster, service_config):
    """A database and a service of this module's own, with a model configured."""
    cluster["psql"]("CREATE DATABASE brain_meaning OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db="brain_meaning")
    config = {**service_config, "database": f"host={cluster['sockets']} dbname=brain_meaning user=brain",
              "meaning": {"socket": str(cluster["root"] / "model.sock")}}
    brain_server.migrate(config)
    listening = dict(brain_server.LISTEN_DATABASE)
    floor = brain_meaning.FLOOR
    brain_meaning.FLOOR = 0.3  # The fake model's: less than one word in three means the same.
    try:
        with brain_server.make_server(config) as server, serving(server) as url:
            yield client(url, config)
    finally:
        brain_meaning.FLOOR = floor
        brain_server.MEANING.clear()
        brain_server.LISTEN_DATABASE.clear()
        brain_server.LISTEN_DATABASE.update(listening)


@pytest.fixture
def model(home):
    # What earlier tests wrote is near to nothing any more.
    with brain_server.connect(home.config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, home.config, brain_server.SYSTEM_ACTOR, list(home.config["hiding"]), "owner", "t")
        cur.execute("SELECT brain_change_lock()")
        cur.execute("UPDATE node SET deleted_at = now() WHERE deleted_at IS NULL AND kind IN ('note', 'task')")
    path = home.config["meaning"]["socket"]
    if os.path.exists(path):
        os.unlink(path)
    brain_server.MEANING["model"].broken_until = 0
    with FakeModel(path) as fake, serving_socket(fake):
        yield fake
    os.unlink(path)


def serving_socket(fake):
    class Running:
        def __enter__(self):
            threading.Thread(target=fake.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

        def __exit__(self, *exc):
            fake.shutdown()
    return Running()


@pytest.fixture
def worker(home, model):
    return brain_server.meaning_worker(home.config)


def catch_up(worker):
    while worker.step():
        pass


def add(api, title, body=None, kind="note", token="owner", **fields):
    return api.ok("POST", "/v1/nodes", token=token, body={"kind": kind, "title": title, "body": body, **fields})["id"]


def search(api, q, token="owner", **params):
    return api.ok("GET", "/v1/search?" + urlencode({"q": q, **params}), token=token)


def ids(answer, by=None):
    return [row["id"] for row in answer["results"] if by in (None, row["by"])]


def rows(home, nid):
    with brain_server.connect(home.config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, home.config, brain_server.SYSTEM_ACTOR, list(home.config["hiding"]), "owner", "t")
        cur.execute("SELECT part, vec IS NULL AS empty FROM embedding WHERE node_id = %s ORDER BY part", (nid,))
        return [(row["part"], row["empty"]) for row in cur.fetchall()]


def test_a_search_finds_what_says_it_in_other_words_and_says_so(home, worker):
    near = add(home, "Blackout", "diesel", tags=["power"])
    exact = add(home, "Outage generator", "outage generator checklist and phone numbers")
    far = add(home, "Sourdough", "flour and water")
    catch_up(worker)
    found = search(home, "outage generator")
    assert found["meaning"] == "used" and set(ids(found)) == {near, exact}
    assert ids(found, "words") == [exact] and ids(found, "meaning") == [near]
    assert found["results"][0]["id"] == exact, "a record in both rankings comes first"
    hit = found["results"][1]
    assert hit["snippet"] == "diesel" and 0.9 < hit["similarity"] <= 1 and hit["rank"] is None
    assert not {"body", "props", "vec"} & set(hit)
    assert ids(search(home, "outage generator", by="words")) == [exact]
    assert set(ids(search(home, "outage generator", by="meaning"), "meaning")) == {near, exact}
    assert search(home, "outage generator", by="words")["meaning"] == "none"
    assert set(ids(search(home, "stromausfall diesel"), "meaning")) == {near, exact}
    assert far not in ids(search(home, "outage", by="meaning", limit=200))


def test_an_html_page_is_found_by_what_it_says_not_by_its_code(home, model, worker):
    held = home.ok("POST", "/v1/nodes", body={"kind": "note", "html": (
        "<!doctype html><title>Plan</title><style>.wombat { color: red }</style>"
        "<h1>Blackout</h1><p>diesel</p><script>const quokka = 1</script>")})["id"]
    catch_up(worker)
    hit, = search(home, "outage generator", by="meaning")["results"]
    assert hit["id"] == held and "diesel" in hit["snippet"] and "<" not in hit["snippet"]
    assert not any(word in text for text in model.asked for word in ("wombat", "quokka", "<p>"))
    home.ok("PATCH", f"/v1/nodes/{held}", body={"html": "<!doctype html><title>Plan</title><p>vessel</p>"})
    assert rows(home, held) == []
    catch_up(worker)
    assert ids(search(home, "outage generator", by="meaning")) == []
    assert ids(search(home, "ship plan", by="meaning")) == [held]


def test_tags_kinds_dates_ids_phrases_and_exclusions_stay_exact(home, worker):
    tag = f"t{uuid.uuid4().hex[:8]}"
    note = add(home, "Bicycle repair", "chain", tags=[tag])
    task = add(home, "Bicycle repair", "chain", kind="task", tags=[tag])
    other = add(home, "Bicycle repair", "chain")
    catch_up(worker)
    assert set(ids(search(home, f"fahrrad repair tag:{tag}"))) == {note, task}
    assert ids(search(home, f"fahrrad repair tag:{tag} kind:task")) == [task]
    assert ids(search(home, "fahrrad repair", tag=tag, kind="note")) == [note]
    assert ids(search(home, f"fahrrad repair not tag:{tag}")) == [other]
    assert ids(search(home, f"bike repair tag:{tag} -chain")) == []
    assert ids(search(home, f'bike tag:{tag} "chain repair"')) == [] == ids(search(home, "bike date:2031-01-01"))
    number = home.ok("GET", f"/v1/nodes/{task}")["number"]
    assert ids(search(home, f"bike task:{number}")) == [task]
    # A query of exact terms alone does not ask the model.
    for exact in (f"tag:{tag}", f'"bicycle repair" tag:{tag}', f"-bike tag:{tag}"):
        assert search(home, exact)["meaning"] == "none", exact
    assert home("GET", f"/v1/search?by=meaning&q=tag:{tag}").status == 400
    assert home("GET", "/v1/search?by=magic&q=a").status == 400
    # Tasks are listed, and records tagged, by exactly what is written.
    assert home.ok("GET", f"/v1/tasks?q=fahrrad+tag:{tag}")["tasks"] == []
    assert home.ok("POST", "/v1/tag", body={"query": f"fahrrad tag:{tag}", "add": ["x"], "dry_run": True})["matched"] == 0


def test_no_hit_by_words_is_lost_to_the_limit(home, worker):
    word = f"w{uuid.uuid4().hex[:10]}"
    held = {add(home, f"Entry {i}", f"{word} " + f"filler{i} " * 60) for i in range(4)}
    for i in range(6):
        add(home, "Vessel cash", "vessel cash")
    catch_up(worker)
    found = search(home, f"ship money {word}", limit=4)
    assert len(found["results"]) == 4  # no record holds all three words
    assert set(ids(search(home, f"{word}", limit=4), "words")) == held
    assert set(ids(search(home, f"{word} or (ship money)", limit=4), "words")) == held


def test_records_that_hold_half_of_the_words_stand_in_when_nothing_else_is_found(home, model, worker):
    tag = f"t{uuid.uuid4().hex[:8]}"
    three = add(home, "Quince jelly", "sugar and lemons", tags=[tag])
    two = add(home, "Quince tree", "a lemon beside it", tags=[tag])
    add(home, "Quince", "blossom", tags=[tag])
    model.before = lambda texts: 503  # by words alone: half of them
    asked = "quince jelly with lemon and pepper"
    found = search(home, asked)
    assert found["meaning"] == "unavailable" and ids(found, "some words") == [three, two] == ids(found)
    assert "«Quince»" not in found["results"][0]["snippet"] and "«lemons»" in found["results"][0]["snippet"]
    assert ids(search(home, asked, by="words"), "some words") == [three, two]
    # What is exact stays so, and a record that holds all of them leaves the others out.
    assert ids(search(home, f"{asked} -sugar", by="words")) == [two]
    assert ids(search(home, f"{asked} not tag:{tag}", by="words")) == []
    assert ids(search(home, f'{asked} "lemon beside"', by="words")) == [two]
    assert ids(search(home, f"{asked} kind:task", by="words")) == []
    assert ids(search(home, "is it quince jelly or not", by="words"), "words") == [three]
    # One word of two says too little; lists and tagging take all the words, always.
    assert ids(search(home, "quince peppers", by="words")) == []
    assert home.ok("POST", "/v1/tag", body={"query": asked, "add": ["x"], "dry_run": True})["matched"] == 0
    assert "[some of the words]" in mcp(home, "brain_search", query=asked, by="words")[1]
    # Where there are records near in meaning, none stands in.
    model.before = lambda texts: None
    brain_server.MEANING["model"].broken_until = 0
    catch_up(worker)
    found = search(home, asked)
    assert found["meaning"] == "used" and ids(found, "meaning")[0] == three and ids(found, "some words") == []


def test_nothing_tells_of_a_hidden_record(home, worker):
    seen = add(home, "Physician appointment", "Tuesday")
    catch_up(worker)
    before = search(home, "doctor appointment", token="chatbots", limit=3)
    like_before = home.ok("GET", f"/v1/nodes/{seen}/like?limit=3", token="chatbots")
    assert ids(before) == [seen]
    hidden = [add(home, "Physician appointment", "doctor appointment " * 3, tags=["prv"]) for _ in range(60)]
    waiting = add(home, "Doctor appointment", "not yet read", tags=["prv"])
    home.ok("POST", "/v1/edges", body={"src": seen, "dst": hidden[0], "type": "links_to"})
    catch_up(worker)
    # More hidden ones than are ranked, all nearer: neither hits, order, scores nor room change.
    assert search(home, "doctor appointment", token="chatbots", limit=3) == before
    assert home.ok("GET", f"/v1/nodes/{seen}/like?limit=3", token="chatbots") == like_before
    for way in ("words", "both"):
        assert ids(search(home, "physician appointment not read yet", token="chatbots", by=way)) == [seen]
        assert ids(search(home, "read yet tomorrow", token="chatbots", by=way), "some words") == []
    for token in ("agents", "owner"):
        assert set(ids(search(home, "doctor appointment", token=token, by="meaning", limit=200))) == {
            seen, waiting, *hidden}
    for path in (f"/v1/nodes/{hidden[0]}/like", f"/v1/nodes/{uuid.uuid4()}/like"):
        assert home("GET", path, token="chatbots").status == 404
    # A tag that hides takes effect at once, without the worker; so does its removal.
    home.ok("PATCH", f"/v1/nodes/{seen}", body={"add_tags": ["own"]})
    assert ids(search(home, "doctor appointment", token="chatbots")) == []
    assert seen not in ids(search(home, "doctor appointment", token="agents", by="meaning", limit=200))
    shown = home.ok("PATCH", f"/v1/nodes/{seen}", body={"remove_tags": ["own"]})
    before["results"][0]["updated_at"] = shown["updated_at"]
    assert search(home, "doctor appointment", token="chatbots", limit=3) == before
    with brain_server.connect(home.config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, home.config, brain_server.SYSTEM_ACTOR, [], "agent", "t")
        cur.execute("SELECT count(*) AS n FROM embedding WHERE node_id = ANY (%s::uuid[])", (hidden,))
        assert cur.fetchone()["n"] == 0


def test_a_change_or_deletion_drops_the_vectors_in_the_same_transaction(home, worker):
    nid = add(home, "Sourdough recipe", "loaf")
    catch_up(worker)
    assert rows(home, nid) == [(0, False)] and ids(search(home, "bread recipe")) == [nid]
    # Filing it changes nothing it says.
    home.ok("PATCH", f"/v1/nodes/{nid}", body={"add_tags": ["kitchen"]})
    assert rows(home, nid) == [(0, False)]
    home.ok("PATCH", f"/v1/nodes/{nid}", body={"title": "Vessel", "body": "harbour"})
    assert rows(home, nid) == [] and ids(search(home, "bread recipe")) == []
    catch_up(worker)
    assert ids(search(home, "ship harbour")) == [nid] and ids(search(home, "bread recipe")) == []
    home.ok("PATCH", f"/v1/nodes/{nid}", body={"deleted": True})
    assert rows(home, nid) == []
    catch_up(worker)
    assert rows(home, nid) == [] and ids(search(home, "ship harbour", deleted=1), "meaning") == []
    home.ok("PATCH", f"/v1/nodes/{nid}", body={"deleted": False})
    catch_up(worker)
    assert rows(home, nid) == [(0, False)]


def test_a_record_that_changes_while_the_model_reads_it_is_read_again(home, model, worker):
    catch_up(worker)
    other, nid = add(home, "Other"), add(home, "Bike", "old text")

    def change(texts):
        model.before = lambda texts: None
        time.sleep(0.5)
        home.ok("PATCH", f"/v1/nodes/{nid}", body={"body": "new text"})
    model.before = change
    worker.step()
    assert rows(home, nid) == [], "vectors of the old text were kept"
    worker.step()
    assert rows(home, other), "a record that keeps changing holds up the others"
    worker.postponed.clear()
    catch_up(worker)
    assert rows(home, nid) == [(0, False)] and model.asked[-1] == "title: Bike | text: new text"


def test_a_search_and_a_new_record_wait_for_one_text_or_record_only(home, model, worker):
    """The model takes texts in turn: a request of several would hold up a
    search until all are read, and a read of several records a new one."""
    catch_up(worker)
    sent = []
    model.before = lambda texts: sent.append(len(texts))
    old = [add(home, f"Old {i}", "\n\n".join(["word " * 200] * 3)) for i in range(3)]
    worker.step()
    new = add(home, "New", "bread")
    worker.step()
    assert rows(home, new) and [bool(rows(home, nid)) for nid in old] == [False, False, True]
    assert sent == [1, 1, 1, 1]


def test_a_passage_deep_in_a_long_note_is_found_and_shown(home, worker):
    paragraphs = [f"Paragraph {i}. " + " ".join(f"topic{i}x{j}" for j in range(60)) for i in range(40)]
    paragraphs[31] = "## Harbour\n\nThe vessel leaves with cash aboard."
    nid = add(home, "Long log", "\n\n".join(paragraphs))
    catch_up(worker)
    assert len(rows(home, nid)) > 10
    found = search(home, "ship leaves money aboard")
    assert ids(found) == [nid] and "vessel leaves with cash" in found["results"][0]["snippet"]


def test_search_and_writing_go_on_without_the_model(home, capfd):
    word = f"w{uuid.uuid4().hex[:10]}"
    nid = add(home, f"Written while it is down {word}")
    worker = brain_server.meaning_worker(home.config)
    with pytest.raises(brain_meaning.Unavailable):
        worker.step()
    assert not worker.postponed, "a model that is not there says nothing about the record"
    found = search(home, word)
    assert found["meaning"] == "unavailable" and ids(found, "words") == [nid]
    refused = home("GET", f"/v1/search?by=meaning&q={word}")
    assert refused.status == 503 and "search by words works" in refused.json()["error"]
    assert "unavailable now" in mcp(home, "brain_search", query=word)[1]
    assert home.ok("GET", f"/v1/nodes/{nid}/like") == {"id": nid, "embedded": False, "results": []}


def test_a_model_that_hangs_slows_one_search_and_not_the_next(home, model, monkeypatch):
    monkeypatch.setattr(brain_meaning, "QUERY_SECONDS", 0.3)
    release = threading.Event()
    model.before = lambda texts: release.wait(10) and None
    try:
        assert search(home, "slow")["meaning"] == "unavailable"
        began = time.monotonic()
        assert search(home, "slow")["meaning"] == "unavailable" and time.monotonic() - began < 0.25
    finally:
        release.set()


@pytest.mark.parametrize("answer", [
    None, b"{}", b'{"data": []}', b"not JSON", b'{"data": [{"index": 0, "embedding": [1%s]}]}' % (b"0" * 400)])
def test_a_record_the_model_fails_on_holds_up_no_other(home, model, worker, answer):
    catch_up(worker)
    good = add(home, "Fine")
    bad = add(home, "Poison")
    model.before = lambda texts: (answer or 1 / 0) if any("Poison" in text for text in texts) else None
    model.handle_error = lambda *args: None
    with pytest.raises(brain_meaning.Broken):
        worker.step()
    catch_up(worker)
    assert rows(home, good) == [(0, False)] and rows(home, bad) == []
    model.before = lambda texts: None
    worker.postponed.clear()
    catch_up(worker)
    assert rows(home, bad) == [(0, False)]


def test_a_text_too_long_for_the_model_is_read_in_part(home, model, worker):
    model.before = lambda texts: 500 if any(len(text) > 300 for text in texts) else None
    long, never = add(home, "Bike", "wheel " * 150), add(home, "Never", "x" * 50)
    catch_up(worker)
    assert rows(home, long) == [(0, False)]
    home.ok("PATCH", f"/v1/nodes/{never}", body={"body": "y" * 60})
    model.before = lambda texts: 400 if any("Never" in text for text in texts) else None
    catch_up(worker)
    assert rows(home, never) == [(0, True)], "it is asked about no more"
    other = add(home, "Later")
    model.before = lambda texts: 500
    with pytest.raises(brain_meaning.Unavailable):
        worker.step()
    assert rows(home, other) == [] and search(home, "later")["meaning"] == "unavailable"
    brain_server.MEANING["model"].broken_until = 0
    model.before = lambda texts: None
    assert never not in ids(search(home, "never", by="meaning"))
    assert home.ok("GET", f"/v1/nodes/{never}/like")["embedded"] is False


def test_like_lists_the_nearest_and_marks_the_linked(home, worker):
    one = add(home, "Bicycle wheel spoke", "bicycle wheel spoke", tags=["a"])
    twin = add(home, "Bike wheel spoke", "bike wheel spoke", tags=["b"])
    linked = add(home, "Fahrrad wheel", "fahrrad wheel brake", kind="task")
    home.ok("POST", "/v1/edges", body={"src": linked, "dst": one, "type": "about"})
    catch_up(worker)
    out = home.ok("GET", f"/v1/nodes/{one}/like")
    assert out["embedded"] and [row["id"] for row in out["results"]][:2] == [twin, linked]
    assert [row["linked"] for row in out["results"]][:2] == [[], ["subject of"]]
    assert out["results"][0]["similarity"] == 1 and one not in [row["id"] for row in out["results"]]
    assert [row["id"] for row in home.ok("GET", f"/v1/nodes/{one}/like?kind=task")["results"]] == [linked]
    assert [row["id"] for row in home.ok("GET", f"/v1/nodes/{one}/like?tag=b")["results"]] == [twin]
    failed, text = mcp(home, "brain_like", id=one, limit=2)
    lines = [line for line in text.split("\n") if not line.startswith("    ")]
    assert not failed and lines[0].startswith(f"1.00  {twin[-8:]}") and lines[1].endswith("[linked: subject of]")
    failed, text = mcp(home, "brain_search", query="fahrrad spoke")
    assert not failed and text.count("[by meaning]") == 3
    assert "[by meaning]\n    bicycle wheel spoke\n" in text and "[by meaning]\n    bike wheel spoke\n" in text
    failed, text = mcp(home, "brain_search", query="fahrrad spoke", by="words")
    assert not failed and text == "nothing found"
    fresh = add(home, "Not read yet")
    assert "not read for its meaning yet" in mcp(home, "brain_like", id=fresh)[1]


def test_the_command_line(home, worker, cluster, tmp_path):
    def brain(*args):
        env = {**os.environ, "BRAIN_URL": home.url, "BRAIN_TOKEN_FILE": str(cluster["root"] / "owner.token"),
               "BRAIN_AGENT": "1"}
        done = subprocess.run([sys.executable, "-I", "-c", CLI, *args], capture_output=True, text=True, env=env, cwd=tmp_path)
        assert done.returncode == 0, done.stderr
        return done.stdout
    tag = f"t{uuid.uuid4().hex[:8]}"
    one, two = add(home, "Vessel list", tags=[tag]), add(home, "Ship list", tags=[tag])
    catch_up(worker)
    out = brain("search", "ship", "list", f"tag:{tag}").splitlines()
    assert out == [f"{two[-8:]}  note      *Ship list  :{tag}:", f"{one[-8:]}  note      *Vessel list  :{tag}:  [by meaning]"]
    assert brain("search", "--by", "words", "ship", f"tag:{tag}").count("\n") == 1
    assert brain("like", one[-8:], "--tag", tag) == f"1.00  {two[-8:]}  note      *Ship list  :{tag}:\n"


def test_the_worker_fills_the_backlog_and_goes_on_after_a_restart(home, model, monkeypatch, capfd):
    monkeypatch.setattr(brain_meaning, "POLL_SECONDS", 0.05)
    made = [add(home, f"Backlog {i}", "bread") for i in range(40)]
    with brain_server.connect(home.config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, home.config, brain_server.SYSTEM_ACTOR, list(home.config["hiding"]), "owner", "t")
        cur.execute("INSERT INTO embedding VALUES (%s, 'a-former-model', 0, '[1,2,3]')", (made[0],))

    def wait(done):
        until = time.monotonic() + 20
        while not done():
            assert time.monotonic() < until
            time.sleep(0.02)
    first = brain_server.meaning_worker(home.config)
    first.start()
    wait(lambda: rows(home, made[-1]))
    first.stop()
    second = brain_server.meaning_worker(home.config)
    second.start()
    wait(lambda: all(rows(home, nid) for nid in made))
    late = add(home, "Written later")
    wait(lambda: rows(home, late))
    second.stop()
    assert rows(home, made[0]) == [(0, False)], "a former model's vectors are dropped"
    assert sum("Backlog 7 " in text for text in model.asked) <= 2
    said = capfd.readouterr().err
    assert "none waiting" in said and "Backlog" not in said


def test_logs_are_not_embedded(home, worker):
    home.ok("POST", "/v1/log/lines", body={"text": "a line of the log about a bicycle"})
    catch_up(worker)
    with brain_server.connect(home.config) as conn, conn.cursor() as cur:
        brain_server.set_context(cur, home.config, brain_server.SYSTEM_ACTOR, list(home.config["hiding"]), "owner", "t")
        cur.execute("SELECT count(*) AS n FROM embedding e JOIN node n ON n.id = e.node_id"
                    " WHERE n.kind IN ('message', 'line', 'block')")
        assert cur.fetchone()["n"] == 0


def test_a_service_without_a_model_searches_by_words(api, monkeypatch):
    monkeypatch.setattr(brain_server, "MEANING", {})
    word = f"w{uuid.uuid4().hex[:10]}"
    nid = add(api, f"Words only {word}")
    found = search(api, word)
    assert found["meaning"] == "off" and ids(found) == [nid]
    assert api("GET", f"/v1/search?by=meaning&q={word}").status == 503
    assert mcp(api, "brain_search", query=word)[1] == brain_format.results(found["results"])


def test_migration_017_replaces_the_table_that_was_never_used(cluster, service_config, tmp_path):
    db = "brain_before_meaning"
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    for path in (SRC / "migrations").glob("*.sql"):
        if path.name < "017-":
            shutil.copy(path, tmp_path)
    config = {**service_config, "database": f"host={cluster['sockets']} dbname={db} user=brain",
              "migrations": str(tmp_path)}
    brain_server.migrate(config)
    shutil.copy(SRC / "migrations" / "017-embeddings.sql", tmp_path)
    brain_server.migrate(config)
    with brain_server.connect(config) as conn:
        assert conn.execute("SELECT relrowsecurity AND relforcerowsecurity AS on FROM pg_class"
                            " WHERE oid = 'embedding'::regclass").fetchone()["on"]


def test_searchable_text_reads_what_a_kind_keeps_elsewhere():
    card = {"kind": "flashcard", "title": "Card", "body": None, "props": {"front": "Q?", "back": "A.", "deck": "d"}}
    assert brain_meaning.searchable_text(card) == ("Card", "Q?\n\nA.")
    paper = {"kind": "reference", "title": "Paper", "body": "Text", "props": {"abstract": "Abstract", "DOI": "10/x"}}
    assert brain_meaning.searchable_text(paper) == ("Paper", "Text\n\nAbstract")
    assert brain_meaning.searchable_text({**paper, "body": "Abstract"}) == ("Paper", "Abstract")
    note = {"kind": "note", "title": None, "body": " a ", "props": {"front": "not a card"}}
    assert brain_meaning.documents(note) == ["title: none | text: a"]
    assert brain_meaning.documents({**note, "body": ""}) == []
    assert brain_meaning.documents({**note, "title": "Only", "body": ""}) == ["title: Only | text: Only"]


def test_parts_hold_all_of_a_text_in_order():
    text = "\n\n".join(["# One", "a b. " * 400, "x" * 3000, "# Two", "short", "Ω" * 10])
    cut = brain_meaning.parts(text)
    assert all(0 < len(part) <= brain_meaning.PART for part in cut)
    assert "".join("".join(cut).split()) == "".join(text.split())
    assert brain_meaning.parts("") == [] == brain_meaning.parts(" \n\n ")
    assert brain_meaning.parts("one\n\ntwo") == ["one\n\ntwo"]
    assert len("".join(brain_meaning.parts("y" * 200_000))) == brain_meaning.TEXT_LIMIT


def test_a_vector_is_cut_and_of_length_one():
    numbers = json.loads(brain_meaning.literal([3.0, 4.0] + [0.0] * brain_meaning.DIMENSIONS))
    assert len(numbers) == brain_meaning.DIMENSIONS and math.isclose(math.hypot(*numbers), 1, abs_tol=1e-5)
    for bad in ([1.0] * 3, [0.0] * brain_meaning.DIMENSIONS, [math.nan] * brain_meaning.DIMENSIONS):
        with pytest.raises(ValueError):
            brain_meaning.literal(bad)


@pytest.mark.parametrize("query,exact,words", [
    ("power cut", "true", "power cut"),
    ("tag:home power cut", "(n.tags @> %s::text[] AND true)", "power cut"),
    ('"exact phrase" loose -not', "TEXT", "exact phrase loose"),
    ("not milk eggs", "((NOT TEXT) AND true)", "eggs"),
    ("(milk or tag:x) kind:note", "((true OR n.tags @> %s::text[]) AND n.kind = %s)", "milk"),
    ("tag:home", "n.tags @> %s::text[]", ""), ("-dish", "TEXT", ""), ('"a phrase"', "TEXT", ""),
])
def test_only_loose_words_are_left_to_the_meaning(query, exact, words):
    clause, _, asked, _ = brain_query.parse_meaning(query)
    assert (clause.replace(brain_query.TEXT, "TEXT"), asked) == (exact, words)
