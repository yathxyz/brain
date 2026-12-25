"""Faults that a hunt through what brings records into brain and what takes them
out found (0.25.0), and what their repairs must keep. Every log, card, key and
password here is invented."""

import json
import os
import re
import threading
import time

import pytest

import brain_cli
import brain_import
import brain_secrets
from test_cli import brain  # noqa: F401
from test_projection import note, project
from test_zotero_save import save, saved  # noqa: F401

WHEN = "2026-12-01T10:00:00Z"


def said(uid, text, role="user"):
    return {"type": role, "uuid": uid, "timestamp": WHEN, "cwd": "/srv/invented/fern",
            "message": {"role": role, "content": [{"type": "text", "text": text}]}}


def ran(uid, command):
    return {"type": "assistant", "uuid": uid, "timestamp": WHEN, "cwd": "/srv/invented/fern",
            "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash",
                                                          "input": {"command": command}}]}}


class Logs:
    """A folder of invented Claude Code logs, and `brain import` reading it with the owner's token."""

    def __init__(self, folder, state):
        self.folder, self.state = folder, state
        self.client = brain_cli.Client(True)

    def path(self, sid):
        return self.folder / "fern" / f"{sid}.jsonl"

    def write(self, sid, *records):
        self.path(sid).parent.mkdir(exist_ok=True)
        with self.path(sid).open("a") as log:
            log.writelines(json.dumps(record) + "\n" for record in records)

    def run(self):
        """How many sessions failed."""
        return brain_import.run(self.client, brain_cli.BrainError, ["claude"], self.state, 2**40, False, ["prv"])


@pytest.fixture
def logs(service, cluster, tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_URL", service)
    monkeypatch.setenv("BRAIN_OWNER_TOKEN_FILE", str(cluster["root"] / "owner.token"))
    folder = tmp_path / "projects"
    folder.mkdir()
    monkeypatch.setitem(brain_import.LOGS, "claude", (folder, "*/*.jsonl"))
    return Logs(folder, tmp_path / "state" / "import.json")


def held(api, sid):
    """What brain holds of a session: its messages' bodies."""
    links = api.ok("GET", f"/v1/nodes/claude-session:{sid}")["links"]
    return [api.ok("GET", f"/v1/nodes/{link['id']}")["body"] for link in links if link["kind"] == "message"]


def sent(tmp_path, *records):
    """What an import would send of a log with these records: its messages' bodies."""
    log = tmp_path / "sent.jsonl"
    log.write_text("".join(json.dumps(record) + "\n" for record in records))
    return [message["body"] for message in brain_import.claude(log).messages]


# --- coding sessions ----------------------------------------------------------

def test_tool_calls_made_after_an_import_are_imported(logs, api):
    """Whoever reads an imported session misses every tool call made between an import and the agent's next words."""
    logs.write("hunt-tools", said("t1", "Water the ferns"), ran("t2", "open the tap"))
    assert logs.run() == 0
    logs.write("hunt-tools", ran("t3", "close the tap"), said("t4", "Done.", "assistant"))
    assert logs.run() == 0
    assert "close the tap" in "\n".join(held(api, "hunt-tools"))


KEY = "\n".join(["-----BEGIN OPENSSH PRIVATE KEY-----", "aW52ZW50ZWRpbnZlbnRlZGludmVudGVkaW52ZW50ZWRpbnZlbnRlZGludmVudGVkaW52ZW",
                 "50ZWRpbnZlbnRlZAAAAA", "-----END OPENSSH PRIVATE KEY-----"])


def test_a_private_key_in_a_session_is_not_sent(tmp_path):
    """A private key pasted into a session is stored in brain, all but its first line."""
    [body] = sent(tmp_path, said("k1", f"Use this key:\n{KEY}\nfor the greenhouse."))
    assert KEY.splitlines()[1] not in body


@pytest.mark.parametrize(("line", "secret"), [
    ("export DB_PASSWORD=invented-horse-battery", "invented-horse-battery"),
    ("GREENHOUSE_TOKEN=inventedinventedinvented", "inventedinventedinvented"),
    ("aws_secret_access_key = Inv3nted/Inv3nted/Inv3ntedInv3ntedInv3nte", "Inv3nted/Inv3nted"),
    ('{"client_secret": "invented-horse-battery"}', "invented-horse-battery"),
    ("redis://:invented-horse-battery@cache.example.org/0", "invented-horse-battery"),
])
def test_a_password_in_a_setting_is_not_sent(tmp_path, line, secret):
    """`PASSWORD=...` in a session is masked, but `DB_PASSWORD=...` is stored in brain as it stands."""
    [body] = sent(tmp_path, said("p1", f"It fails with this:\n{line}"))
    assert secret not in body


def test_a_token_cut_by_the_length_of_a_line_is_not_sent(tmp_path):
    """A tool call is cut at 200 characters before it is searched for secrets, so nearly a whole token is stored."""
    token = "ghp_" + "Inv3nted" * 4 + "abcd"
    command = "push --token ".rjust(200 - len("Bash: ") - len(token) + 1, "x") + token
    [body] = sent(tmp_path, ran("c1", command))
    assert token[:-1] not in body


@pytest.mark.parametrize("text", ["[Image #1] Why are the leaves in this picture brown?",
                                  "<div class=fern> is not centred on my page. Why?"])
def test_what_the_owner_wrote_is_imported_however_it_begins(tmp_path, text):
    """A question that begins with a pasted picture, or with an HTML tag, is missing from the imported session."""
    assert sent(tmp_path, said("i1", text), said("i2", "Too much sun.", "assistant")) == [text, "Too much sun."]


def test_half_an_emoji_does_not_keep_a_session_out(logs, api):
    """One text cut inside an emoji keeps the whole session out of brain, at every import."""
    logs.write("hunt-half", said("h1", "Water the ferns"), said("h2", "Done \ud83c", "assistant"))
    assert logs.run() == 0
    assert "Water the ferns" in held(api, "hunt-half")


def test_a_line_written_twice_does_not_keep_a_session_out(logs, api):
    """A log that holds one record twice is refused whole, at every import."""
    line = said("d1", "Water the ferns")
    logs.write("hunt-twice", line, line, said("d2", "Done.", "assistant"))
    assert logs.run() == 0
    assert sorted(held(api, "hunt-twice")) == ["Done.", "Water the ferns"]


def test_a_log_removed_meanwhile_does_not_stop_the_import(logs, api):
    """The harness removes one old log during a long import, and the import ends there with a traceback."""
    for sid in ("hunt-gone-1", "hunt-gone-2", "hunt-gone-3"):
        logs.write(sid, said("g1", f"Session {sid}"))
    call = logs.client.call

    def call_and_lose_a_log(*args, **kwargs):
        logs.path("hunt-gone-2").unlink(missing_ok=True)
        return call(*args, **kwargs)

    logs.client.call = call_and_lose_a_log
    logs.run()
    assert held(api, "hunt-gone-3") == ["Session hunt-gone-3"]


def test_a_session_the_owner_deleted_does_not_fail_every_import(logs, api):
    """Once the owner deletes a session that still goes on, every later import ends as failed."""
    logs.write("hunt-deleted", said("x1", "Water the ferns"))
    assert logs.run() == 0
    api.ok("PATCH", "/v1/nodes/claude-session:hunt-deleted", body={"deleted": True})
    logs.write("hunt-deleted", said("x2", "And the moss"))
    assert logs.run() == 0
    assert api.ok("GET", "/v1/nodes/claude-session:hunt-deleted")["deleted_at"]


def test_a_title_the_owner_gave_a_session_stays(logs, api):
    """The owner renames a session, and the next import silently puts the old title back."""
    logs.write("hunt-title", said("n1", "Water the ferns"))
    assert logs.run() == 0
    api.ok("PATCH", "/v1/nodes/claude-session:hunt-title", body={"title": "How the greenhouse was saved"})
    logs.write("hunt-title", said("n2", "And the moss"))
    assert logs.run() == 0
    assert api.ok("GET", "/v1/nodes/claude-session:hunt-title")["title"] == "How the greenhouse was saved"


def test_many_tool_calls_in_a_row_are_read_in_linear_time(tmp_path):
    """A session with thousands of tool calls in a row keeps the import busy for minutes: twice the calls, four times
    the time."""
    def seconds(calls):
        records = [ran(f"m{n}", f"invented step {n} " + "of the greenhouse " * 5) for n in range(calls)]
        start = time.process_time()
        sent(tmp_path, *records)
        return time.process_time() - start

    assert seconds(800) < 8 * seconds(200)


def test_an_import_leaves_room_for_other_writers(logs, api):
    """While a long session of short messages is imported, nobody else can write for many seconds."""
    logs.write("hunt-long", *(said(f"01a00000-0000-7000-8000-{n:012d}", f"Invented words, number {n}",
                                   "assistant" if n % 2 else "user") for n in range(3500)))
    importing = threading.Thread(target=logs.run)
    importing.start()
    try:
        time.sleep(2)  # reading the log takes less
        assert importing.is_alive()
        start = time.monotonic()
        try:
            api("POST", "/v1/nodes", body={"kind": "note", "title": "Written during an import"})
        except TimeoutError:
            pass  # after 30 seconds
        waited = time.monotonic() - start
    finally:
        importing.join()
    assert waited < 5


# --- the Zotero connector -----------------------------------------------------

def test_a_paper_saved_again_after_it_was_deleted_is_there(save, api):  # noqa: F811
    """The owner deletes a reference and later saves the paper again: the browser says it is saved, and it is not."""
    paper = {"itemType": "journalArticle", "title": "Invented fern paper", "DOI": "10.0000/hunt-deleted"}
    first = saved(save, paper)
    api.ok("PATCH", f"/v1/nodes/{first['id']}", body={"deleted": True})
    reply = save(paper)
    if reply.status == 201:
        assert not api.ok("GET", f"/v1/nodes/{reply.json()['items'][0]['id']}")["deleted_at"]


def test_a_web_page_kept_as_a_note_can_still_be_saved_as_a_reference(save, api):  # noqa: F811
    """The browser says a page is saved as a reference, but brain only holds a note about that address."""
    url = "https://example.org/hunt-fern-page"
    api.ok("POST", "/v1/nodes", body={"kind": "note", "html": "<title>Ferns</title><p>Shade", "source": {"url": url}})
    reply = save({"itemType": "webpage", "title": "Ferns", "url": url})
    if reply.status == 201:
        [item] = reply.json()["items"]
        assert api.ok("GET", f"/v1/nodes/{item['id']}")["kind"] == "reference"


# --- brain export bib ---------------------------------------------------------

@pytest.fixture
def reference(api):
    """Makes references, and deletes them after the test: other tests export the same database."""
    made = []

    def make(title, **props):
        node = api.ok("POST", "/v1/nodes", token="agents", body={
            "kind": "reference", "title": title, "props": {"type": "article-journal", "title": title, **props}})
        made.append(node["id"])
        return node

    yield make
    for nid in made:
        api.ok("PATCH", f"/v1/nodes/{nid}", body={"deleted": True})


@pytest.mark.parametrize("props", [{"issued": {"date-parts": [["2020", "3", "1"]]}}, {"issued": "2020-03-01"},
                                   {"author": ["Ana Invented"]}])
def test_one_odd_reference_does_not_stop_the_export(reference, brain, props):  # noqa: F811
    """One reference whose date or author an agent wrote in another form, and `brain export bib` writes nothing."""
    reference("A sound invented paper", **{"citation-key": "soundInvented"})
    reference("An odd invented paper", **props)
    out = brain("export", "bib", check=False)
    assert out.returncode == 0 and "{soundInvented," in out.stdout, out.stderr[-300:]


def test_two_references_do_not_share_a_key(reference, brain):  # noqa: F811
    """Two references with one citation key are both exported under it, and LaTeX cites only one of them."""
    for title in ("Invented ferns, the preprint", "Invented ferns, the paper"):
        reference(title, **{"citation-key": "inventedFerns2020"})
    keys = re.findall(r"^@\w+\{(.+),$", brain("export", "bib").stdout, re.MULTILINE)
    assert len(keys) == len(set(keys))


def test_a_title_reads_the_same_in_latex(reference, brain):  # noqa: F811
    """A title with & or % breaks the LaTeX document that cites it."""
    reference("Ferns & moss: 90% shade", **{"citation-key": "fernsMoss"})
    assert r"title = {Ferns \& moss: 90\% shade}" in brain("export", "bib").stdout


HORSE = "invented-horse-battery"
KEY_LINE = KEY.splitlines()[1]


# --- found by the second reading ----------------------------------------------

@pytest.mark.parametrize("text", [
    KEY.replace("\n", "\\n"), KEY.replace("\n", "\n> "), KEY.rsplit("\n", 1)[0],
    KEY.replace("OPENSSH PRIVATE KEY", "PGP PRIVATE KEY BLOCK"),
    KEY.replace("-----\naW", "-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0011\n\naW").rsplit("\n", 1)[0],
], ids=["in JSON", "quoted", "without its end", "PGP", "encrypted, without its end"])
def test_a_private_key_in_another_dress_is_masked(text):
    """A private key in JSON, in a quotation or cut short is stored in brain."""
    assert KEY_LINE[:32] not in brain_secrets.redact(text)


@pytest.mark.parametrize("text", [
    f"MYSQL_PWD={HORSE}", f"DB_PASS={HORSE}", f'{{"accessToken":"{HORSE}"}}', f"clientSecret: '{HORSE}'",
    f"SECRET_KEY={HORSE}", f"SECRET_KEY_BASE={HORSE}", f"X-Api-Key: {HORSE}", f"private_key = {HORSE}",
    f"DB_PASSWORD_2={HORSE}", f"//npm.example.org/:_authToken={HORSE}",
    f'curl -d "{{\\"password\\":\\"{HORSE}\\"}}"',
    f"Authorization: Basic {HORSE}", f"-H 'authorization: token {HORSE}'",
    f"push --token {HORSE} now", f"login --password '{HORSE}'", f"fetch --api-key {HORSE}",
])
def test_a_password_under_another_name_is_masked(text):
    """A password given to a command, in a header or under a longer name is stored in brain."""
    assert HORSE not in brain_secrets.redact(text)


@pytest.mark.parametrize("text", ['DB_PASSWORD="invented horse battery staple"',
                                  "PASSWORD='invented horse battery staple'"])
def test_a_password_of_several_words_is_masked_whole(text):
    """Of a password with spaces only the first word is masked."""
    assert "battery" not in brain_secrets.redact(text)


@pytest.mark.parametrize("text", [
    "token = tokens[0]", 'password = os.environ["DB_PASSWORD"]', "token = request.headers.get('X')",
    "password = getpass.getpass()", "token=get_token()", "password: Optional[str] = None",
    "PASSWORD=\nGREENHOUSE_HOST=fern.example.org",
])
def test_code_and_empty_settings_are_not_masked(text):
    """Code that only names a password is changed in the imported session, and so is the line after an empty one."""
    assert brain_secrets.redact(text) == text


def test_a_token_at_the_end_of_a_long_title_is_not_sent(tmp_path):
    """A session's title is cut before it is searched for secrets, as a tool call is."""
    token = "ghp_" + "Inv3nted" * 4 + "abcd"
    log = tmp_path / "title.jsonl"
    log.write_text("")
    session = brain_import.claude(log)
    session.title = "x" * (200 - len(token)) + " " + token
    assert token[:-1] not in session.body()["title"]


def test_the_words_given_to_a_slash_command_are_imported(tmp_path):
    """What the owner writes after a slash command is missing from the imported session."""
    text = ("<command-message>water</command-message>\n<command-name>/water</command-name>\n"
            "<command-args>only the moss, not the ferns</command-args>")
    assert any("only the moss, not the ferns" in body for body in sent(tmp_path, said("s1", text)))


def test_a_record_of_another_form_does_not_stop_the_import(logs, api):  # noqa: F811
    """One record that is not as the importer expects ends the import with a traceback, at every run."""
    logs.write("refute-odd-1", {"type": "user", "uuid": "o1", "timestamp": WHEN, "message": "Only text"})
    logs.write("refute-odd-2", said("o2", "Water the ferns"))
    logs.run()
    assert held(api, "refute-odd-2") == ["Water the ferns"]


def test_two_records_under_one_id_are_both_kept(logs, api):  # noqa: F811
    """Two different texts under one id keep the session out; to drop one without a word would be no better."""
    logs.write("refute-ids", said("i1", "Water the ferns"), said("i1", "And the moss"))
    assert logs.run() == 0
    assert sorted(held(api, "refute-ids")) == ["And the moss", "Water the ferns"]


def test_every_import_during_one_run_of_tool_calls_adds_its_calls(logs, api):  # noqa: F811
    """A session imported three times while its agent only calls tools has the calls up to the first import."""
    for n in range(4):
        logs.write("refute-run", ran(f"r{n}", f"invented step {n}"))
        assert logs.run() == 0
    lines = "\n".join(held(api, "refute-run")).splitlines()
    assert sorted(lines) == [f"Bash: invented step {n}" for n in range(4)]


def test_a_session_without_a_title_of_its_own_keeps_the_owners(logs, api):  # noqa: F811
    """A session whose log has no title loses the one the owner gave it at the next import."""
    logs.write("refute-untitled", said("u1", "Watered.", "assistant"))
    assert logs.run() == 0
    api.ok("PATCH", "/v1/nodes/claude-session:refute-untitled", body={"title": "The night watering"})
    logs.write("refute-untitled", said("u2", "Again.", "assistant"))
    assert logs.run() == 0
    assert api.ok("GET", "/v1/nodes/claude-session:refute-untitled")["title"] == "The night watering"


def test_a_prompt_that_is_one_text_is_imported_from_omp(tmp_path):
    """omp's own types allow a prompt that is a text and not a list, and such a prompt is left out."""
    log = tmp_path / "omp.jsonl"
    log.write_text('{"type":"session","id":"o","timestamp":"%s"}\n{"type":"message","id":"m","timestamp":"%s",'
                   '"message":{"role":"user","content":"Water the ferns"}}\n' % (WHEN, WHEN))
    assert [m["body"] for m in brain_import.omp(log).messages] == ["Water the ferns"]


def test_a_copy_without_the_hiding_tag_does_not_open_a_note_for_good(api):
    """A note that its file hides is open to everybody after an open copy of the file came and went."""
    project(api, "r/fern.org", note("r-fern", "Hidden ferns", tags=["prv"]), tags=())
    assert api("GET", "/v1/nodes/org-id:r-fern", token="chatbots").status == 404
    project(api, "r/fern (copy).org", note("r-fern", "Hidden ferns"), tags=())
    project(api, "r/fern (copy).org", tags=())
    assert api("GET", "/v1/nodes/org-id:r-fern", token="chatbots").status == 404


def test_a_page_saved_twice_beside_a_note_of_it_is_one_reference(save, api):  # noqa: F811
    """If a reference is saved without the address that a note holds, the next save must still find it."""
    url = "https://example.org/refute-fern-page"
    api.ok("POST", "/v1/nodes", body={"kind": "note", "html": "<title>Ferns</title><p>Shade", "source": {"url": url}})
    replies = [save({"itemType": "webpage", "title": "Ferns", "url": url}) for _ in range(2)]
    if {reply.status for reply in replies} == {201}:  # to refuse both and say why is right too
        first, second = (reply.json()["items"][0]["id"] for reply in replies)
        assert first == second and api.ok("GET", f"/v1/nodes/{first}")["kind"] == "reference"


def test_an_institution_is_one_author(reference, brain):  # noqa: F811
    """BibTeX splits names at `and`, so an institute with that word in its name is cited as two authors."""
    reference("Of institutes", **{"citation-key": "instituteInvented",
                                  "author": [{"literal": "Institute of Ferns and Moss"}, {"family": "Fern", "given": "Ana"}]})
    assert "author = {{Institute of Ferns and Moss} and Fern, Ana}" in brain("export", "bib").stdout


@pytest.mark.parametrize("props", [{"author": "Ana Invented"}, {"title": 7}, {"issued": 2020}],
                         ids=["author", "title", "year"])
def test_other_odd_references_do_not_stop_the_export(reference, api, brain, props):  # noqa: F811
    """More forms that brain accepts and one of which stops the whole bibliography."""
    reference("Sound", **{"citation-key": "refuteSound"})
    api.ok("PATCH", f"/v1/nodes/{reference('Odd')['id']}", body={"set_props": props})
    out = brain("export", "bib", check=False)
    assert out.returncode == 0 and "{refuteSound," in out.stdout, out.stderr[-300:]


def test_the_older_reference_keeps_a_key_that_two_have(reference, brain):  # noqa: F811
    """A text cites the older one already. By title the newer would take its key, and the text would cite another work."""
    reference("Zebra ferns, cited for years", **{"citation-key": "refuteKey"})
    reference("A newer work", **{"citation-key": "refuteKey"})
    entries = brain("export", "bib").stdout.split("\n\n")
    [older] = [entry for entry in entries if "Zebra ferns" in entry]
    [newer] = [entry for entry in entries if "A newer work" in entry]
    assert "{refuteKey," in older and "{refuteKey," not in newer


# --- what the repairs must keep -----------------------------------------------

@pytest.mark.parametrize("text", [
    "password: see the vault", "DB_PASSWORD=", "DB_PASSWORD=\nGREENHOUSE_URL=https://ferns.example.org",
    "API_TOKEN:\n\nsomething-invented follows", "author: Ana-Invented-Fern", "authors = invented_people",
    "tokenizer = AutoTokenizer", "tokens: 123456789", "passages: twelve-of-them", "compass: north-by-west",
    "bypass=everything-else", "TOKEN_FILE=/run/secrets/greenhouse", "password_file: /etc/fern/pass",
    "DB_PASSWORD=${OTHER_PASSWORD}", "GH_TOKEN=$OTHER_TOKEN make", 'API_TOKEN="$(cat /run/token)"',
    'curl -H "Authorization: Bearer $TOKEN"', "password: <your password here>",
    "The flag --token takes something", "use --password together with --user", "--token-file /run/secrets/x",
    "--token /run/secrets/greenhouse", "--password $DB_PASSWORD", "docker run -u 1000:1000 fern",
    "commit 1d1f9bb0c2a34e5f60718293a4b5c6d7e8f90123", "/home/fern/wt/brain/src/brain_secrets.py:27",
    "see https://example.org:8443/a@b", "http://localhost:4873/@fern/moss", "ssh fern@host.example.org:22",
    "The secret of moss is shade; the token ring is old.", "pass: 12 passed", "auth: true", "secret: bool = False",
    "def login(password: str, token: str | None = None) -> bool:", "if token == expected_token:",
])
def test_ordinary_text_is_not_masked(text):
    """Words, code, paths and commits are stored as they were written."""
    assert brain_secrets.redact(text) == text


@pytest.mark.parametrize("text", [
    f"PASSWORD={HORSE}", f"password: {HORSE}", f"token = {HORSE}", f'"password": "{HORSE}"', f"api_key={HORSE}&x=1",
    f"PGPASSWORD={HORSE} psql", f"postgres://fern:{HORSE}@db.example.org/x", f"Bearer {HORSE}", f'password: "{HORSE}',
    "password=Summer(2024)", "password=h0rse[battery]"])
def test_what_is_masked_today_stays_masked(text):
    """A repair that spares code must not let through a password that has a bracket in it."""
    masked = brain_secrets.redact(text)
    assert "[redacted]" in masked and not any(part in masked for part in (HORSE, "Summer", "h0rse"))


def test_words_about_a_key_do_not_hide_the_rest_of_the_message():
    """To mask up to the end of the text, where no END line follows, would lose everything after a mention of BEGIN."""
    text = "A key starts with -----BEGIN PRIVATE KEY----- and mine does not. Why is the greenhouse cold?"
    assert brain_secrets.redact(text).endswith(" and mine does not. Why is the greenhouse cold?")


@pytest.mark.parametrize("before", ["", "token=", "--", "-----BEGIN PRIVATE KEY-----"])
@pytest.mark.parametrize("unit", ["a", "a-", "_a", "-", "--", " ", "\\n", "\\", '"', "token", "token ", "token=", "token='",
                                  'token="', "token=a.", "token=a[", "--token ", "-token", "password: ", "secret_key",
                                  "://", "://a:", "Bearer ", "authorization: basic ", "-----BEGIN PRIVATE KEY-----",
                                  "-----BEGIN PRIVATE KEY-----\n", "eyJ", "[Image #1] ", "$A"])
def test_a_long_line_is_masked_in_time(before, unit):
    """The time to mask a line grows in step with its length, whatever is repeated in it."""
    text = before + (unit * (50_000 // len(unit) + 1))[:50_000]
    start = time.process_time()
    brain_secrets.redact(text)
    assert time.process_time() - start < 2


def test_a_note_about_a_password_setting_can_be_written(api):
    """What is masked in a log is too broad to refuse a note over: it must not move into the service's check."""
    for body in ("Set DB_PASSWORD=invented-horse in the file", "author_token = something-invented", "run --token a-b-c-d-e"):
        api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "About settings", "body": body})


def test_a_log_that_ends_with_tool_calls_is_imported_and_not_sent_twice(logs, api):  # noqa: F811
    """If the last calls are held back and the log is noted as read, a session that ends with them never gets them."""
    logs.write("refute-end", said("e1", "Water the ferns"), ran("e2", "open the tap"), ran("e3", "close the tap"))
    for _ in range(2):
        assert logs.run() == 0
    assert sorted(held(api, "refute-end")) == ["Bash: open the tap\nBash: close the tap", "Water the ferns"]


def test_tool_calls_are_not_doubled_when_the_state_is_lost(logs, api):  # noqa: F811
    """The importer reads a log again from its start, and brain holds each call once."""
    logs.write("refute-state", ran("q1", "open the tap"))
    assert logs.run() == 0
    logs.write("refute-state", ran("q2", "close the tap"), said("q3", "Done.", "assistant"))
    assert logs.run() == 0
    before = sorted(held(api, "refute-state"))
    logs.state.unlink()
    assert logs.run() == 0
    assert sorted(held(api, "refute-state")) == before


def test_a_new_title_in_the_log_is_taken(logs, api):  # noqa: F811
    """A session is retitled when its harness gives it another title."""
    logs.write("refute-retitle", {"type": "ai-title", "aiTitle": "Ferns"}, said("t1", "Water the ferns"))
    assert logs.run() == 0
    logs.write("refute-retitle", {"type": "ai-title", "aiTitle": "Ferns and moss"}, said("t2", "And the moss"))
    assert logs.run() == 0
    assert api.ok("GET", "/v1/nodes/claude-session:refute-retitle")["title"] == "Ferns and moss"


@pytest.mark.parametrize("text", [
    "<system-reminder>\nInvented.\n</system-reminder>", "<environment_context>\n<cwd>/srv</cwd>\n</environment_context>",
    "<task-notification>\nInvented.\n</task-notification>\nRead the output file.", "<skill>\nInvented\n</skill>",
    "<some_new-wrapper of=harness>Invented</some_new-wrapper>", "<tick>10:00</tick>", "[Image #1]", "[Image #1] [Image #2]",
    "[Image: original 3024x1964, displayed at 2000x1299.]", "[Image: source: /srv/invented.png]",
    "# AGENTS.md instructions for /srv", "Caveat: The messages below were generated by the user",
    "<command-name>/clear</command-name>\n<command-message>clear</command-message>\n<command-args></command-args>",
    "<local-command-stdout>Invented</local-command-stdout>"])
def test_what_the_harness_wrote_stays_out(tmp_path, text):
    """A harness's own text is not the owner's words, and neither is a tag that nobody has listed yet."""
    assert sent(tmp_path, said("h1", text), said("h2", "Yes.", "assistant")) == ["Yes."]


def test_addresses_are_not_escaped_in_the_bibliography(reference, brain):  # noqa: F811
    """BibLaTeX reads url and doi as they are: an escaped & or _ there breaks the link."""
    reference("With an address", **{"URL": "https://example.org/a_b?x=1&y=%20", "DOI": "10.0000/fern_moss#1"})
    out = brain("export", "bib").stdout
    assert "url = {https://example.org/a_b?x=1&y=%20}" in out and "doi = {10.0000/fern_moss#1}" in out


def test_an_odd_card_can_still_be_changed(api):
    """If the service checks a card's props, then only those a write changes: an odd one must stay repairable."""
    card = api.ok("POST", "/v1/nodes", body={"kind": "flashcard", "title": "Odd", "tags": ["own"],
                                             "props": {"front": "Q", "back": "A"}})["id"]
    api.ok("PATCH", f"/v1/nodes/{card}", body={"title": "Odd, renamed"})
    api.ok("PATCH", f"/v1/nodes/{card}", body={"set_props": {"tags": ["fern"], "deck": "Ferns"}})
    api.ok("PATCH", f"/v1/nodes/{card}", body={"deleted": True})


# --- found by another provider's model in these repairs ---------------------------------------------------------------

def test_a_lost_answer_loses_no_tool_call(logs, api):
    """brain holds the second call, but its answer got lost; the third must not join it, for that message is held."""
    logs.write("outside-lost", ran("o1", "invented step 1"))
    assert logs.run() == 0
    logs.write("outside-lost", ran("o2", "invented step 2"))
    call = logs.client.call

    def lost(*args, **kwargs):
        call(*args, **kwargs)
        raise brain_cli.BrainError("no answer")

    logs.client.call = lost
    assert logs.run() == 1
    logs.client.call = call
    logs.write("outside-lost", ran("o3", "invented step 3"))
    assert logs.run() == 0
    lines = "\n".join(held(api, "outside-lost")).splitlines()
    assert sorted(lines) == [f"Bash: invented step {n}" for n in (1, 2, 3)]


def test_a_very_long_run_of_tool_calls_fits_in_requests(tmp_path):
    bodies = sent(tmp_path, *[ran(f"v{n}", f"{n} " + "x" * 300) for n in range(12000)])
    assert sum(body.count("\n") + 1 for body in bodies) == 12000
    assert max(map(len, bodies)) < 2_000_000


def test_a_line_that_is_not_json_is_named(tmp_path, capsys):
    log = tmp_path / "odd.jsonl"
    log.write_text(json.dumps(said("j1", "Water the ferns")) + "\n{half a line\n" + json.dumps(said("j2", "And the moss"))
                   + '\n{"still being wri')
    assert [m["body"] for m in brain_import.claude(log).messages] == ["Water the ferns", "And the moss"]
    assert capsys.readouterr().err.count("line 2 is not JSON") == 1


@pytest.mark.parametrize("before", ["{0}", ".."], ids=["absolute", "relative"])
def test_a_worktree_is_filed_under_its_repository(tmp_path, before):
    (tmp_path / "Fern Atlas" / ".git" / "worktrees" / "fix-index").mkdir(parents=True)
    tree = tmp_path / "fix-index" / "src"
    tree.mkdir(parents=True)
    (tree.parent / ".git").write_text(f"gitdir: {before.format(tmp_path)}/Fern Atlas/.git/worktrees/fix-index\n")
    assert brain_import.project_of(str(tree)) == "fern-atlas"


def test_a_worktree_of_a_bare_repository_is_filed_under_it(tmp_path):
    (tmp_path / "fix-9").mkdir()
    (tmp_path / "fix-9" / ".git").write_text(f"gitdir: {tmp_path}/Fern Atlas.git/worktrees/fix-9\n")
    assert brain_import.project_of(str(tmp_path / "fix-9")) == "fern-atlas"


def test_a_password_on_the_line_after_its_name_is_masked():
    assert "ferns-and-moss" not in brain_secrets.redact('{"password":\n    "ferns-and-moss"}')
    prose = "What is the password:\nnobody told me anything"
    assert brain_secrets.redact(prose) == prose


def test_a_key_in_short_lines_is_masked():
    text = "-----BEGIN PRIVATE KEY-----\naW52ZW50ZWRp\nbnZlbnRlZGlu\n-----END PRIVATE KEY-----"
    assert brain_secrets.redact(text) == "[redacted]"


@pytest.mark.parametrize("text", [
    r'{"password": "abc\"only-ferns-and-moss"}', r"password='12345678\'ferns-and-moss'",
    r'password="ab,\\ferns"', r'password="ab,ferns\"', r"password='ab,\\ferns'",
])
def test_a_password_with_a_backslash_in_it_is_masked_whole(text):
    assert "ferns" not in brain_secrets.redact(text)


def test_a_pipe_named_as_a_repository_stops_no_import(tmp_path):
    os.mkfifo(tmp_path / ".git")
    assert brain_import.project_of(str(tmp_path))


@pytest.mark.parametrize("deleted", [False, True])
def test_a_reference_with_its_doi_only_as_an_identifier_is_found(save, api, deleted):  # noqa: F811
    doi = f"10.5555/FERN.ONLY.{deleted}"
    kept = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": f"Ferns by name {deleted}",
                                             "identifiers": [{"scheme": "doi", "value": doi}]})
    if deleted:
        api.ok("PATCH", f"/v1/nodes/{kept['id']}", body={"deleted": True})
    out = save({"itemType": "journalArticle", "title": f"Ferns by name {deleted}", "DOI": doi.lower()})
    assert out.status == 409 if deleted else out.json()["items"][0]["id"] == kept["id"]


def test_a_deleted_reference_is_found_by_its_doi_in_any_case(save, api):  # noqa: F811
    api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Holds the DOI",
                                      "identifiers": [{"scheme": "doi", "value": "10.5555/fern.case"}]})
    paper = {"itemType": "journalArticle", "title": "Ferns in any case", "DOI": "10.5555/Fern.Case"}
    first = save(paper).json()["items"][0]["id"]
    api.ok("PATCH", f"/v1/nodes/{first}", body={"deleted": True})
    assert save({**paper, "DOI": "10.5555/fern.case"}).status == 409


def test_a_memory_with_empty_links_can_be_added(api):
    api.ok("POST", "/v1/nodes", body={"kind": "memory", "title": "Zanzibar ferns prefer invented limestone", "links": {}})


def test_a_reference_deleted_with_a_doi_in_capitals_is_found(save, api):  # noqa: F811
    kept = api.ok("POST", "/v1/nodes", body={"kind": "reference", "title": "Ferns in capitals",
                                             "props": {"DOI": "10.5555/FERN.CAPS"},
                                             "identifiers": [{"scheme": "doi", "value": "10.5555/FERN.CAPS"}]})
    paper = {"itemType": "journalArticle", "title": "Ferns in capitals", "DOI": "10.5555/fern.caps"}
    assert save(paper).json()["items"][0]["id"] == kept["id"]
    api.ok("PATCH", f"/v1/nodes/{kept['id']}", body={"deleted": True})
    assert save(paper).status == 409


def test_every_boundary_of_an_import_is_kept(tmp_path, monkeypatch):
    """Else a message split because it grew too long would be cut elsewhere at the next import, and sent twice."""
    monkeypatch.setattr(brain_import, "TOOLS_BYTES", 100)
    log = tmp_path / "grown.jsonl"
    held, boundaries = {}, []
    for n in range(12):
        with log.open("a") as file:
            file.write(json.dumps(ran(f"g{n}", f"invented step {n}")) + "\n")
        if n in (0, 4, 5, 9, 11):
            session = brain_import.claude(log, boundaries)
            boundaries.append(session.last_tool)
            held |= {m["id"]: m["body"] for m in session.messages if m["id"] not in held}
    lines = "\n".join(held.values()).splitlines()
    assert sorted(lines) == sorted(f"Bash: invented step {n}" for n in range(12))
