"""Faults that a hunt over the command line found (0.25.2), and what their
repairs must keep."""

import json
import os
import pty
import socket
import subprocess
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import brain_login
import brain_server
from conftest import SRC, request, secret, serving

CLI = f"import sys; sys.path.insert(0, {str(SRC)!r}); import brain_cli; brain_cli.main()"
CLOSING = "closing-record"


@pytest.fixture
def environment(service, cluster, tmp_path):
    """environment(token=LABEL, **changes): what an agent's command sees, with nothing of the caller's own brain."""
    def of(token="owner", **changes):
        env = {k: v for k, v in os.environ.items() if not k.startswith("BRAIN_") and k.lower() != "http_proxy"}
        env |= {"BRAIN_URL": service, "BRAIN_TOKEN_FILE": str(cluster["root"] / f"{token}.token"), "BRAIN_AGENT": "1",
                "XDG_STATE_HOME": str(tmp_path / "state"), **changes}
        return {k: v for k, v in env.items() if v is not None}
    return of


@pytest.fixture
def brain(environment, tmp_path):
    def run(*args, input="", **env):
        return subprocess.run([sys.executable, "-I", "-c", CLI, *args], capture_output=True, text=True, input=input,
                              env=environment(**env), cwd=tmp_path, timeout=60)
    return run


@pytest.fixture
def on_a_terminal(environment, tmp_path):
    """As brain, but on a terminal; returns (exit status, bytes the terminal got, stderr)."""
    def run(*args, **env):
        controller, terminal = pty.openpty()
        with subprocess.Popen([sys.executable, "-I", "-c", CLI, *args], stdin=terminal, stdout=terminal,
                              stderr=subprocess.PIPE, env=environment(**env), cwd=tmp_path) as process:
            os.close(terminal)
            printed = b""
            while True:
                try:
                    chunk = os.read(controller, 4096)
                except OSError:  # EIO once every writer to the terminal has gone
                    break
                if not chunk:
                    break
                printed += chunk
            os.close(controller)
            errors = process.stderr.read().decode()
        return process.returncode, printed, errors
    return run


def answering(answer):
    """A server that answers each request with answer(handler, body)."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def handle_any(self):
            answer(self, self.rfile.read(int(self.headers.get("Content-Length") or 0)))

        do_GET = do_POST = do_PATCH = handle_any

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def reply(handler, data, status=200, **headers):
    handler.send_response(status)
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(data)


def test_done_on_several_tasks_says_which_were_done(api, brain):
    """`brain task done A B` with B mistyped moves the repeating A on and only complains of B; the owner corrects B,
    runs the line again, and A skips an occurrence that nobody did."""
    plants = api.ok("POST", "/v1/tasks", body={"title": "Water the ferns", "due": "2027-01-04", "recur": "+1w"})
    refused = brain("task", "done", plants["id"], "task:20010101-000000")
    assert refused.returncode == 1
    due = api.ok("GET", f"/v1/nodes/{plants['id']}")["props"]["due"]
    assert due == "2027-01-04" or "Water the ferns" in refused.stdout + refused.stderr, (due, refused.stderr)


def test_being_offline_does_not_sign_the_owner_out(environment, brain, api, tmp_path, service):
    """A laptop without network runs one command after the 15 minutes an access token lasts: the sign-in is gone, though
    nothing was sent, and the next command writes as the agent, without a word."""
    login = {"publicBaseUrl": service, "clientId": "terminal", "scopes": ["brain"], "revocationUrl": None,
             "authorizationUrl": "http://127.0.0.1:9/authorize", "tokenUrl": "http://127.0.0.1:9/token"}  # refused
    (tmp_path / "login-settings.json").write_text(json.dumps(login))
    store = tmp_path / "state" / "brain" / "login.json"
    store.parent.mkdir(mode=0o700, parents=True)
    store.touch(mode=0o600)
    store.write_text(json.dumps({"binding": login, "access_token": "old.access", "refresh_token": "still-good",
                                 "expires_at": 1, "expires_in": 900}))
    here = {"token": "agents", "BRAIN_AGENT": None, "BRAIN_LOGIN_CONFIG": str(tmp_path / "login-settings.json")}
    assert brain("agenda", **here).returncode == 1
    after = brain("--json", "add", "note", "Written after the network came back", **here)
    assert store.exists() and "still-good" in store.read_text(), (
        "signed out; the next note was written by " + json.loads(after.stdout)["created_by_title"])


def test_an_edit_whose_answer_was_lost_is_not_called_unsaved(environment, on_a_terminal, api, service, tmp_path):
    """`brain edit ID` in the editor, and the connection drops after the text was sent: it says "nothing was saved",
    though it was. (`brain new` says in the same place that it cannot know.)"""
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Lost answer", "body": "first\n"})

    def forward(handler, body):
        if handler.command == "PATCH":
            request(service, "PATCH", handler.path, raw=body, headers={"Content-Type": "application/json"})
            handler.close_connection = True  # Saved; the answer never comes.
        else:
            reply(handler, request(service, "GET", handler.path).body)

    editor = tmp_path / "editor.sh"
    editor.write_text('#!/bin/sh\necho second > "$1"\n')
    editor.chmod(0o755)
    with answering(forward) as server, serving(server) as url:
        status, _, errors = on_a_terminal("edit", note["id"], BRAIN_URL=url, VISUAL=str(editor))
    assert status == 1 and api.ok("GET", f"/v1/nodes/{note['id']}")["body"] == "second\n"
    assert "nothing was saved" not in errors, errors


def test_a_file_given_as_a_body_is_kept_as_it_is(api, brain, tmp_path):
    """A text file with Windows line ends, saved with --body-file, comes back with other bytes; the same text through
    standard input, or the editor, is kept."""
    text = b"name,size\r\nbolt,4\r\n"
    (tmp_path / "sizes.csv").write_bytes(text)
    made = json.loads(brain("--json", "add", "note", "Sizes", "--body-file", "sizes.csv").stdout)
    assert api.ok("GET", f"/v1/nodes/{made['id']}")["body"].encode() == text


@pytest.mark.parametrize("options", [("--body", "typed by hand", "--body-file", "notes.md"), ("--body-file", "")],
                         ids=["both", "empty name"])
def test_a_text_that_was_given_is_not_dropped_in_silence(api, brain, tmp_path, options):
    """With both --body and --body-file, one text is thrown away; with --body-file "$FILE" and FILE unset, the note is
    made without a text. Both say that all went well."""
    (tmp_path / "notes.md").write_text("from the file")
    done = brain("--json", "add", "note", "Two texts", *options)
    assert done.returncode != 0, "saved with the text " + repr(json.loads(done.stdout)["body"])


def test_catching_up_on_one_kind_does_not_pass_over_the_rest(module_api, brain, tmp_path):
    """`brain catchup --seen --kind task` ignores --kind: everything on the last list counts as read, the notes too."""
    tokens = tmp_path / "tokens"
    tokens.mkdir()
    (tokens / "owner").write_text(secret("owner"))
    here = {"BRAIN_URL": module_api.url, "BRAIN_TOKEN_FILE": str(tokens / "owner")}
    module_api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "Nobody has read this"})
    assert "Nobody has read this" in brain("catchup", **here).stdout
    brain("catchup", "--seen", "--kind", "task", **here)
    assert "Nobody has read this" in brain("catchup", **here).stdout


def test_a_dry_run_asked_for_at_the_end_is_one(api, brain):
    """`brain tag +x tag:a or tag:b --dry-run` is no dry run: --dry-run becomes a word to search for, tied to tag:b, and
    every record with tag:a is really changed."""
    for tag in ("huntdry", "huntwet"):
        api.ok("POST", "/v1/nodes", body={"kind": "note", "title": f"Has {tag}", "tags": [tag]})
    said = brain("tag", "+huntchanged", "tag:huntdry", "or", "tag:huntwet", "--dry-run")
    changed = [node["title"] for node in api.ok("GET", "/v1/search?q=tag:huntchanged")["results"]]
    assert not changed, (changed, said.stdout)


@pytest.mark.parametrize("command", ["show", "search", "recent", "tasks"])
def test_a_record_does_not_command_the_terminal(api, on_a_terminal, command):
    """What a chatbot wrote into a record reaches the owner's terminal as commands: here it goes back over the line and
    writes the owner's mark, and puts text on the clipboard."""
    trick = "Notes\x1b[2K\x1b[1G*Owner says so\x1b]52;c;cm0gLXJmIH4=\x07"
    made = api.ok("POST", "/v1/tasks" if command == "tasks" else "/v1/nodes", token="chatbots", body={
        "title": trick, "tags": ["hunttrick"], **({} if command == "tasks" else {"kind": "note"})})
    args = {"show": [made["id"]], "search": ["tag:hunttrick"], "recent": ["--tag", "hunttrick"],
            "tasks": ["--tag", "hunttrick"]}[command]
    status, printed, _ = on_a_terminal(command, *args)
    assert status == 0 and b"Owner says so" in printed
    assert b"\x1b" not in printed and b"\x07" not in printed, printed


def test_a_long_task_list_says_that_it_was_cut(api, brain):
    """With more than 100 open tasks `brain tasks` leaves out the rest and says nothing; above 200 no option
    shows them."""
    api.ok("POST", "/v1/tasks/batch", body={"client_id": "hunt-many", "operations": [
        {"op": "add", "title": f"Many {i:03}", "tags": ["huntmany"]} for i in range(203)]})
    for more in ([], ["-n", "500"]):
        listed = brain("tasks", "--tag", "huntmany", *more)
        assert "Many 202" in listed.stdout or "more" in (listed.stdout + listed.stderr).lower().replace("many", ""), (
            f"{listed.stdout.count('Many')} of 203 shown, without a word")


def test_json_changes_give_the_cursor(brain):
    """`brain --json changes --after now` prints nothing at all, so a program cannot learn where to go on from."""
    cursor = brain("changes", "--after", "now").stderr.split()[-1]
    printed = brain("--json", "changes", "--after", "now")
    assert cursor in printed.stdout + printed.stderr, printed


def test_a_token_is_not_shown_in_an_error(brain, tmp_path):
    """A token file with a second line (a comment, a second token) prints the whole of it into the terminal or an
    agent's transcript."""
    (tmp_path / "two-lines").write_text(secret("agents") + "\n# made in December\n")
    refused = brain("whoami", BRAIN_TOKEN_FILE=str(tmp_path / "two-lines"))
    assert refused.returncode != 0 and secret("agents") not in refused.stdout + refused.stderr


def test_a_token_goes_to_no_other_server(brain):
    """The configured address answers with a redirect to another server (a login page): it is sent the token as well."""
    got = []

    def login_page(handler, _):
        got.append(handler.headers.get("Authorization"))
        reply(handler, b"{}")

    with answering(login_page) as other, serving(other) as elsewhere:
        with answering(lambda handler, _: reply(handler, b"", 302, Location=elsewhere + "/login")) as first:
            with serving(first) as url:
                brain("--json", "whoami", BRAIN_URL=url)
    assert not any(got), got


def test_a_redirected_write_is_not_called_done(api, brain, service):
    """BRAIN_URL with http:// where the server redirects to https://: the write is turned into a read of the task list,
    and `brain --json task add` prints that and ends with success, though nothing was added."""
    with answering(lambda handler, _: reply(handler, b"", 301, Location=service + handler.path)) as server:
        with serving(server) as url:
            done = brain("--json", "task", "add", "Redirected task", BRAIN_URL=url)
    added = [t for t in api.ok("GET", "/v1/tasks?q=Redirected&limit=200")["tasks"]]
    assert added or done.returncode != 0, done.stdout[:200]


@pytest.mark.parametrize("answer", [b"<!doctype html><title>Sign in to the network</title>", b'{"results": ['],
                         ids=["web page", "half an answer"])
def test_an_answer_that_is_not_brains_is_explained(brain, answer):
    """A network's own sign-in page, or an answer cut short, ends in 20 lines of Python that name neither the address
    nor what to do."""
    with answering(lambda handler, _: reply(handler, answer)) as server, serving(server) as url:
        refused = brain("search", "ferns", BRAIN_URL=url)
    assert refused.returncode == 1 and url in refused.stderr and "Traceback" not in refused.stderr, refused.stderr


@pytest.mark.parametrize("args,env", [
    (["add", "note", "T", "--body-file", "no-such-file"], {}),
    (["add", "note", "T", "--body-file", "latin1.txt"], {}),
    (["add", "note", "T", "--props-json", "{due: 1}"], {}),
    (["show", "Zürich"], {}),
    (["whoami"], {"BRAIN_URL": "brain.example.org"}),
    (["export", "org", "-o", "no-such-directory/tasks.org"], {}),
], ids=["missing file", "not UTF-8", "bad JSON", "a title", "address without https", "missing directory"])
def test_a_slip_is_answered_in_one_line(brain, tmp_path, args, env):
    """Ordinary slips end in a Python traceback instead of the reason."""
    (tmp_path / "latin1.txt").write_bytes("café".encode("latin-1"))
    refused = brain(*args, **env)
    assert refused.returncode != 0 and refused.stderr.startswith("brain: ") and "Traceback" not in refused.stderr, (
        refused.stderr[-300:])


@pytest.mark.parametrize("command", [["show"], ["cat"], ["edit", "--title", "New"], ["unlink"]],
                         ids=lambda command: command[0])
def test_a_title_where_an_id_belongs_is_explained(brain, command):
    """`brain show "Growth cone"` answers "no answer from https://...", as if the service were away; nothing was asked.
    `brain item` with the same words names the forms an id takes."""
    refused = brain(*command, "Growth cone")
    assert refused.returncode == 1 and "no answer from" not in refused.stderr, refused.stderr


def test_a_task_is_changed_by_the_name_it_is_shown_by(api, brain):
    """The importer names tasks org-entry:/path/file.org::Heading. `brain show` takes that name; `task set` and
    `task done` answer "no route PATCH"."""
    name = "org-entry:/home/someone/todo.org::Inbox / Pay rent"
    scheme, _, value = name.partition(":")
    api.ok("POST", "/v1/tasks", body={"title": "Pay rent", "identifiers": [{"scheme": scheme, "value": value}]})
    assert brain("show", name).returncode == 0
    done = brain("task", "done", name)
    assert done.returncode == 0, done.stderr


def test_a_reader_that_stops_early_gets_no_traceback(api, environment, tmp_path):
    """`brain show ID | head -3` on a long note ends with a traceback about a broken pipe."""
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Long", "body": "a line of text\n" * 30000})
    with subprocess.Popen([sys.executable, "-I", "-c", CLI, "show", note["id"]], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=environment(), cwd=tmp_path) as process:
        process.stdout.readline()
        process.stdout.close()
        errors = process.stderr.read().decode()
    assert "Traceback" not in errors and "BrokenPipe" not in errors, errors[-300:]


@pytest.fixture
def signed_in(environment, tmp_path, service):
    """signed_in(token_url, brain_url) stores a sign-in whose access token has run out; returns (the file, the options
    that make `brain` a person's command on a host with an agents' token beside it)."""
    def make(token_url, brain_url=service):
        login = {"publicBaseUrl": brain_url, "clientId": "terminal", "scopes": ["brain"], "revocationUrl": None,
                 "authorizationUrl": "http://127.0.0.1:9/authorize", "tokenUrl": token_url}
        (tmp_path / "login-settings.json").write_text(json.dumps(login))
        store = tmp_path / "state" / "brain" / "login.json"
        store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        store.touch(mode=0o600)
        store.write_text(json.dumps({"binding": login, "access_token": "old.access", "refresh_token": "still-good",
                                     "expires_at": 1, "expires_in": 900}))
        return store, {"token": "agents", "BRAIN_AGENT": None, "BRAIN_LOGIN_CONFIG": str(tmp_path / "login-settings.json")}
    return make


# --- found by the second reading ------------------------------------------------------------------------------------

@pytest.mark.parametrize("method,code", [("GET", 307), ("GET", 308), ("POST", 301), ("POST", 303)])
def test_the_token_goes_along_with_every_redirect_that_is_followed(brain, method, code):
    """Reading and writing, permanent redirects too."""
    got = []

    def elsewhere(handler, _):
        got.append((handler.command, handler.headers.get("Authorization")))
        reply(handler, b"{}")

    with answering(elsewhere) as other, serving(other) as there:
        with answering(lambda handler, _: reply(handler, b"", code, Location=there + "/x")) as first, serving(first) as url:
            brain("--json", *(["whoami"] if method == "GET" else ["task", "add", "Moved"]), BRAIN_URL=url)
    assert not got


def test_a_redirect_is_answered_with_the_address_to_set(brain, service):
    """A change through an address that redirects is refused today without saying where the server is."""
    with answering(lambda handler, _: reply(handler, b"", 308, Location=service + handler.path)) as server:
        with serving(server) as url:
            refused = brain("task", "done", "task:20010101-000000", BRAIN_URL=url)
    assert refused.returncode == 1 and service in refused.stderr, refused.stderr


@pytest.mark.parametrize("code", [503, 502, 429, 302])
def test_a_provider_that_is_down_does_not_sign_the_owner_out(brain, signed_in, code):
    """The sign-in provider restarts, and one command in that minute costs the owner the sign-in."""
    with answering(lambda handler, _: reply(handler, b"later", code, Location="http://127.0.0.1:9/")) as server:
        with serving(server) as provider:
            store, here = signed_in(provider + "/token")
            refused = brain("agenda", **here)
    assert refused.returncode == 1 and store.exists() and "still-good" in store.read_text(), refused.stderr


def test_ctrl_c_while_connecting_does_not_sign_the_owner_out(monkeypatch, signed_in, tmp_path):
    """Without network a command seems to hang; the owner presses Ctrl-C before anything was sent, and is signed out."""
    store, here = signed_in("http://127.0.0.1:9/token")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("BRAIN_LOGIN_CONFIG", here["BRAIN_LOGIN_CONFIG"])

    def interrupted(*_, **__):
        raise KeyboardInterrupt

    monkeypatch.setattr(socket, "create_connection", interrupted)
    with pytest.raises(KeyboardInterrupt):
        brain_login.access_token(brain_login.settings())
    assert store.exists() and "still-good" in store.read_text()


def test_a_sign_in_that_ended_is_not_replaced_by_the_agent_in_silence(brain, signed_in):
    """The provider really refuses (a session that expired). That command says so; the next one, in the same script,
    wrote as the agent and said nothing. After `brain logout` neither does it."""
    with answering(lambda handler, _: reply(handler, b'{"error": "invalid_grant"}', 400)) as server:
        with serving(server) as provider:
            store, here = signed_in(provider + "/token")
            assert "brain login" in brain("agenda", **here).stderr
            after = brain("--json", "add", "note", "Written after the session expired", **here)
    assert after.returncode != 0 and not after.stdout
    assert not store.exists() or "still-good" not in store.read_text()
    assert brain("logout", **here).returncode == 0
    signed_out = brain("--json", "whoami", **here)
    assert signed_out.returncode == 1 and not signed_out.stdout and "run `brain login` once" in signed_out.stderr


@pytest.mark.parametrize("command", ["new", "edit"])
def test_a_gateway_that_gave_up_is_no_refusal(environment, on_a_terminal, api, service, tmp_path, command):
    """The proxy before brain answers 504 after brain has saved: `brain new` says "the note was not saved", so the
    owner sends the text again and has the note twice; `brain edit` says "nothing was saved"."""
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Behind a gateway", "body": "first\n"})

    def forward(handler, body):
        if handler.command == "GET":
            return reply(handler, request(service, "GET", handler.path).body)
        assert request(service, handler.command, handler.path, raw=body,
                       headers={"Content-Type": "application/json"}).status == 200
        reply(handler, b"<h1>504 Gateway Time-out</h1>", 504)

    editor = tmp_path / "editor.sh"
    editor.write_text('#!/bin/sh\necho second > "$1"\n')
    editor.chmod(0o755)
    args = ["edit", note["id"]] if command == "edit" else ["new", "Through a gateway", "-t", "gateway"]
    with answering(forward) as server, serving(server) as url:
        status, _, errors = on_a_terminal(*args, BRAIN_URL=url, VISUAL=str(editor))
    assert status == 1 and "nothing was saved" not in errors and "was not saved" not in errors, errors


@pytest.mark.parametrize("args", [["--", "tag:refdry", "or", "tag:refwet", "--dry-run"],
                                  ["tag:refdry", "or", "tag:refwet", "--json"]], ids=["after --", "--json"])
def test_an_option_after_the_query_is_not_a_word_to_search_for(api, brain, args):
    """With the -- that the usage line shows, and with another option: that word is tied to the last tag, so
    one half of the records is changed and the other is not."""
    for tag in ("refdry", "refwet"):
        api.ok("POST", "/v1/nodes", body={"kind": "note", "title": f"Has {tag}", "tags": [tag]})
    brain("tag", "+refchanged", *args)
    assert not api.ok("GET", "/v1/search?q=tag:refchanged")["results"]


@pytest.mark.parametrize("args", [["task", "add", "Without notes", "--body-file", ""],
                                  ["add", "note", "Without its page", "--html", ""],
                                  ["add", "note", "Without its source", "--html", "page.html", "--source", ""]],
                         ids=["task", "html", "source"])
def test_an_empty_name_is_no_reason_to_leave_something_out(brain, tmp_path, args):
    """Tasks, pages and a page's source: "$FILE" was unset, and the record is made without it."""
    (tmp_path / "page.html").write_text("<!doctype html><title>P</title><p>Text")
    assert brain(*args).returncode != 0


def test_acknowledging_several_says_which_went_through(api, brain):
    """`brain catchup --ack A B` with B mistyped acknowledges A, which frees its task, and only complains of B."""
    record = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "Finished", "tags": [CLOSING]})
    cursor = api.ok("GET", "/v1/catchup?limit=1")["cursor"]
    refused = brain("catchup", "--ack", record["id"], "deadbeef", "--cursor", cursor)
    assert refused.returncode == 1 and record["id"][-8:] in refused.stdout + refused.stderr, refused.stderr


def test_an_error_does_not_command_the_terminal(api, brain):
    """A refusal quotes the titles of other records."""
    title = "The kettle on the third floor leaks when it is full"
    api.ok("POST", "/v1/nodes", token="chatbots", body={"kind": "memory", "title": title + "\x1b[2K\x1b[1G*"})
    refused = brain("add", "memory", title)
    assert refused.returncode == 1 and "kettle" in refused.stderr
    assert "\x1b" not in refused.stderr, refused.stderr


@pytest.mark.parametrize("args,given", [
    (["add", "note", "T", "--body-file", "-"], b"caf\xe9"),
    (["import-nodes", "no-such-export.json"], b""),
    (["whoami"], b"with a byte order mark"),
], ids=["standard input", "export", "token file"])
def test_more_slips_are_answered_in_one_line(environment, tmp_path, args, given):
    """Latin-1 on standard input, a missing export, a token file saved with a byte order mark."""
    changes = {}
    if args == ["whoami"]:
        (tmp_path / "marked").write_text("\ufeff" + secret("owner"), encoding="utf-8")
        changes["BRAIN_TOKEN_FILE"] = str(tmp_path / "marked")
    refused = subprocess.run([sys.executable, "-I", "-c", CLI, *args], input=given, capture_output=True,
                             env=environment(**changes), cwd=tmp_path, timeout=60)
    assert refused.returncode != 0 and refused.stderr.startswith(b"brain: "), refused.stderr[-300:]


def test_a_reader_that_never_reads_gets_no_complaint(environment, tmp_path):
    """A short answer, which breaks only as Python ends: `brain whoami | true`."""
    readable, writable = os.pipe()
    os.close(readable)
    done = subprocess.run([sys.executable, "-I", "-c", CLI, "whoami"], stdout=writable, stderr=subprocess.PIPE,
                          env=environment(), cwd=tmp_path, timeout=60)
    os.close(writable)
    assert done.stderr == b""


# --- what the repairs must keep -------------------------------------------------------------------------------------

def test_a_static_token_goes_through_the_proxy_that_is_set(brain):
    """Repair of 1: direct_opener(), which the sign-in uses, passes the proxy by. A host that has no other way out
    would lose brain."""
    seen = []

    def proxy(handler, _):
        seen.append(handler.path)
        reply(handler, json.dumps({"kinds": []}).encode())

    with answering(proxy) as server, serving(server) as url:
        done = brain("--json", "kinds", BRAIN_URL="http://brain.invalid", http_proxy=url, no_proxy="", NO_PROXY="")
    assert done.returncode == 0 and seen == ["http://brain.invalid/v1/kinds"], (done.stderr, seen)


@pytest.mark.parametrize("token", ["four words of a token, forty letters long", "schlüssel-für-brain-0123456789-0123456789"], ids=["spaces", "umlaut"])
def test_a_token_that_works_today_still_works(service_config, brain, tmp_path, token):
    """Repair of 2: nothing says that a token is printable ASCII without spaces, and others sign in today."""
    path = tmp_path / "unusual"
    path.write_text(token + "\n")
    owner = {**service_config["tokens"]["owner"], "file": str(path)}
    with brain_server.make_server({**service_config, "tokens": {"unusual": owner}}) as server, serving(server) as url:
        done = brain("--json", "whoami", BRAIN_URL=url, BRAIN_TOKEN_FILE=str(path))
    assert done.returncode == 0 and json.loads(done.stdout)["token"] == "unusual", done.stderr


def test_a_signed_in_command_follows_no_redirect(brain, signed_in, tmp_path):
    """Neither the refresh token nor the bearer goes where a redirect points."""
    got = []
    with answering(lambda handler, body: (got.append((handler.path, body)), reply(handler, b"{}"))) as other:
        with serving(other) as elsewhere:
            moved = answering(lambda handler, _: reply(handler, b"", 302, Location=elsewhere + handler.path))
            with moved, serving(moved) as url:
                store, here = signed_in(url + "/token", url)
                assert brain("agenda", **here).returncode == 1
                saved = {"access_token": "live.access", "refresh_token": "r", "expires_at": 9e9, "expires_in": 900}
                login = json.loads((tmp_path / "login-settings.json").read_text())
                store.touch(mode=0o600)
                store.write_text(json.dumps({"binding": login, **saved}))
                for args in (["agenda"], ["task", "add", "X"], ["task", "done", "X"]):
                    assert brain(*args, **here).returncode == 1
    assert not got


def test_a_refresh_works_again_after_a_failure_and_once_for_two_commands(brain, signed_in):
    """The provider is back: one of two commands at once refreshes, both go on with the new token."""
    asked, bearers = [], []

    def provider(handler, body):
        asked.append(urllib.parse.parse_qs(body.decode())["refresh_token"])
        reply(handler, json.dumps({"access_token": "new.access", "refresh_token": "next", "expires_in": 900}).encode())

    def service(handler, _):
        bearers.append(handler.headers["Authorization"])
        reply(handler, b"{}")

    with answering(provider) as one, serving(one) as provider_url, answering(service) as two, serving(two) as url:
        store, here = signed_in(provider_url + "/token", url)
        with ThreadPoolExecutor(2) as pool:
            done = list(pool.map(lambda _: brain("--json", "whoami", **here), range(2)))
    assert [d.returncode for d in done] == [0, 0], [d.stderr for d in done]
    assert asked == [["still-good"]] and bearers == ["Bearer new.access"] * 2
    assert json.loads(store.read_text())["refresh_token"] == "next"


def test_a_refresh_whose_answer_was_lost_is_not_sent_again(brain, signed_in):
    """Repair of 3: docs/API.md §2 promises that a lost answer causes no second use of the old refresh token."""
    asked = []

    def provider(handler, body):
        asked.append(body)
        handler.close_connection = True

    with answering(provider) as server, serving(server) as url:
        _, here = signed_in(url + "/token")
        assert brain("agenda", **here).returncode == 1
        brain("agenda", **here)
    assert len(asked) == 1


def test_done_on_several_tasks_answers_with_the_whole_tasks(api, brain):
    """Repair of 4: a batch answers with a summary, without `id` and `body`, which a script may read; and what became
    free is still told."""
    first, second, held = (api.ok("POST", "/v1/tasks", body={"title": f"Several {n}", "body": "notes"}) for n in range(3))
    api.ok("POST", "/v1/edges", body={"src": held["id"], "type": "waits_for", "dst": second["id"]})
    done = json.loads(brain("--json", "task", "done", first["id"], second["id"]).stdout)
    assert [(task["id"], task["body"]) for task in done] == [(first["id"], "notes"), (second["id"], "notes")]
    assert [task["id"] for task in done[1]["freed"]] == [held["id"]]


def test_a_token_for_tasks_changes_tasks_by_number(api, brain):
    """Repair of 14: looking the name up first, as `brain show` does, is refused to a token for tasks (403)."""
    task = api.ok("POST", "/v1/tasks", body={"title": "By number"})
    assert brain("task", "set", f"task:{task['number']}", "-p", "A", token="tasks").returncode == 0
    assert brain("task", "done", f"task:{task['number']}", token="tasks").returncode == 0


def test_text_is_shown_as_it_was_written(api, brain, on_a_terminal):
    """Repair of 10: tabs, letters of other scripts and joined emoji stay, Windows line ends leave no marks, and
    --json gives every character."""
    text = "a\tb\r\nΩ é 漢字 👩\u200d🔬\r\nlast\x1b[0m"
    note = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "As written", "body": text})
    status, printed, _ = on_a_terminal("show", note["id"])
    shown = printed.decode().replace("\r\r\n", "\r\n").replace("\r\n", "\n")
    assert status == 0 and "a\tb\n" in shown and "Ω é 漢字 👩\u200d🔬\n" in shown, printed
    assert json.loads(brain("--json", "show", note["id"]).stdout)["body"] == text


def test_a_phrase_with_an_option_in_it_can_be_retagged(api, brain):
    """Repair of 6: notes about --dry-run exist, too."""
    api.ok("POST", "/v1/nodes", body={"kind": "note", "title": "Try it", "body": "Use --dry-run first", "tags": ["refphrase"]})
    done = brain("tag", "+refphrased", "--", "tag:refphrase", '"use --dry-run first"')
    assert done.stdout.strip() == "retagged 1 of 1 records", done.stderr


def test_a_batch_names_the_line_whose_file_is_missing(brain, tmp_path):
    """Repair of 16: leaving the program where the file is read would lose the line."""
    (tmp_path / "plan").write_text("done task:20010101-000000\nadd Second --body-file no-such-file\n")
    refused = brain("task", "batch", "plan")
    assert refused.returncode == 1 and "line 2: " in refused.stderr and "Traceback" not in refused.stderr


def test_json_on_standard_output_stays_json(api, brain):
    """Repairs of 11 and 19: what is said beside the answer goes to standard error; -n is still the most listed."""
    for n in range(3):
        api.ok("POST", "/v1/tasks", body={"title": f"Json {n}", "tags": ["refjson"]})
    listed = json.loads(brain("--json", "tasks", "--tag", "refjson", "-n", "2").stdout)
    assert list(listed) == ["tasks"] and [t["title"] for t in listed["tasks"]] == ["Json 0", "Json 1"]
    lines = brain("--json", "changes", "-n", "3").stdout.splitlines()
    assert len(lines) == 3 and all("cursor" in json.loads(line) for line in lines)


@pytest.mark.parametrize("given,kept", [("4511e46", "4511e46"), ("1.10", "1.10"), ("2.5", 2.5), ("7", 7), ("[1]", [1])])
def test_a_property_that_only_looks_like_a_number_stays_a_text(brain, given, kept):
    added = brain("--json", "add", "note", "A release", "--public", "--prop", f"version={given}")
    assert json.loads(added.stdout)["props"]["version"] == kept, added.stderr


def test_a_refused_redirect_does_not_print_a_key_in_it(brain):
    with answering(lambda handler, _: reply(handler, b"", 302, Location="https://u:pw@fern.example/in?signature=moss")) as server:
        with serving(server) as url:
            refused = brain("whoami", BRAIN_URL=url)
    assert "https://fern.example/in" in refused.stderr and "moss" not in refused.stderr and "pw" not in refused.stderr


def test_cat_does_not_command_the_terminal_and_is_exact_elsewhere(api, brain, on_a_terminal):
    nid = api.ok("POST", "/v1/nodes", body={"kind": "note", "body": "red \x1b[31mfern"})["id"]
    assert b"\x1b" not in on_a_terminal("cat", nid)[1]
    assert brain("cat", nid).stdout == "red \x1b[31mfern"
