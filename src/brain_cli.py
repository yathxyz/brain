"""brain: the command line for the brain service (shared memory for people
and agents). Run `brain guide` for how and when to use it.

Configuration (environment):
  BRAIN_URL               the service, e.g. https://brain.example.org
  BRAIN_AGENT             says who acts, and nothing else does: set (not empty,
                          not 0), an agent; not set, the owner. The profile
                          that starts an agent harness sets it
  BRAIN_TOKEN_FILE        the agents' token, used when an agent acts
  BRAIN_OWNER_TOKEN_FILE  the owner's token, used when the owner acts; without
                          it, the sign-in that `brain login` stored
  BRAIN_LOGIN_CONFIG      JSON settings for `brain login`
  BRAIN_SESSION           this session's id; otherwise taken from
                          WB_SESSION or CLAUDE_CODE_SESSION_ID when set
  BRAIN_TASK              the task an agent works on (task:..., project:...): what
                          `brain task gate` checks
  BRAIN_PROJECT           the project memories are filed under; otherwise
                          the name of the git repository around the current
                          directory
  XDG_STATE_HOME          state for `brain login`, session import and editing
  VISUAL, EDITOR          the editor `brain new` and `brain edit` run
  BRAIN_NOTE_TAGS         the tags `brain new` gives a note when -t names
                          none, separated by spaces or commas
  BRAIN_HARNESS           the harness `brain remember` names; otherwise
                          claude or omp when their environment says so
"""

import argparse
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

import brain_bib
import brain_format
import brain_gate
import brain_import
import brain_location
import brain_login
import brain_nodes_import
import brain_org
import brain_page
import brain_signin
import brain_task_import
import brain_tasks
import brain_zotero

GUIDE = Path(__file__).resolve().parents[2] / "share" / "brain" / "guide.md"
VERSION = "unpackaged"  # set by package.nix at install
# The most bytes `brain wake` prints with the memory log, unless --max-bytes says otherwise.
WAKE_BYTES = 20000


class BrainError(Exception):
    """A request the service refused (STATUS, its HTTP status, and PAYLOAD,
    its answer) or that had no answer (STATUS None)."""

    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


def session_id():
    if os.environ.get("BRAIN_SESSION"):
        return os.environ["BRAIN_SESSION"]
    for variable, harness in (("WB_SESSION", "workbench"), ("CLAUDE_CODE_SESSION_ID", "claude-code")):
        if os.environ.get(variable):
            return f"{harness}:{os.environ[variable]}"
    return ""


def project_name():
    if os.environ.get("BRAIN_PROJECT"):
        return os.environ["BRAIN_PROJECT"]
    try:
        top, own, shared = map(Path, subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"],
            capture_output=True, text=True, timeout=5, check=True).stdout.splitlines())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    # A linked worktree is its repository, whose .git it shares, or which is a bare NAME.git.
    if shared.name == ".git":
        folder = shared.parent
    else:
        folder = shared.with_suffix("") if own != shared and shared.suffix == ".git" else top
    return re.sub(r"[^a-z0-9_-]+", "-", folder.name.lower()).strip("-") or None


def harness():
    """The coding harness this runs under, for a line of the memory log; None when unknown."""
    if os.environ.get("BRAIN_HARNESS"):
        return os.environ["BRAIN_HARNESS"]
    if os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    if os.environ.get("OMP_BRAIN") == "1":
        return "omp"
    return None


# What an agent harness leaves in the environment of the commands it runs, and its name. omp sets
# Claude Code's mark beside its own, so it comes first. Not WB_SESSION: Workbench's plain terminals have it too.
HARNESS_MARKS = {
    "OMPCODE": "omp",
    "OMP_BRAIN": "omp",
    "CLAUDECODE": "Claude Code",
    "CLAUDE_CODE_SESSION_ID": "Claude Code",
    "CODEX_THREAD_ID": "Codex",
    "CODEX_SESSION_ID": "Codex",
    "CODEX_CI": "Codex",
    "CODEX_SANDBOX": "Codex",
    "CODEX_SANDBOX_NETWORK_DISABLED": "Codex",
    "ANTIGRAVITY_AGENT": "Antigravity",
    "AI_AGENT": None,  # its value is the name
}


def agent_acts():
    """Whether an agent acts here, or the owner: BRAIN_AGENT alone says it. Refused where a
    harness shows but BRAIN_AGENT does not: a forgotten profile must not make an agent the owner."""
    if os.environ.get("BRAIN_AGENT", "") not in ("", "0"):
        return True
    for mark, name in HARNESS_MARKS.items():
        if os.environ.get(mark):
            name = name or f"the agent harness {os.environ[mark]}"
            sys.exit(f"brain: this runs under {name} ({mark} is set), but BRAIN_AGENT is not set, so nothing was done:"
                     f" the profile that starts {name} must set BRAIN_AGENT=1")
    return False


class Client:
    def __init__(self):
        self.agent = agent_acts()
        self.login_config = None
        self.open = brain_signin.static_opener().open
        self.source = "BRAIN_TOKEN_FILE" if self.agent else "BRAIN_OWNER_TOKEN_FILE"
        path = os.environ.get(self.source)
        if path:
            self.url = os.environ.get("BRAIN_URL", "").rstrip("/")
            if not self.url:
                sys.exit("brain: BRAIN_URL is not set")
            if not self.url.lower().startswith(("http://", "https://")):
                sys.exit(f"brain: BRAIN_URL is not an address with http:// or https://: {self.url}")
            try:
                self.token = Path(path).read_text().strip()
            except OSError as error:
                sys.exit(f"brain: cannot read the token in {path}: {error.strerror}")
            except UnicodeDecodeError:
                sys.exit(f"brain: {path} holds no token: it is not text")
            # What no header can carry; http.client would show the token in its refusal.
            if re.search(r"[\x00-\x08\x0a-\x1f\x7f]|[^\x00-\xff]", self.token):
                sys.exit(f"brain: {path} holds more than one line, or a character that no token has")
        elif self.agent:
            sys.exit("brain: BRAIN_AGENT is set, so an agent acts here, but BRAIN_TOKEN_FILE, the agents' token, is not set")
        else:
            config = brain_login.settings()
            # Never the agents' token instead: the owner would write as an agent without knowing it.
            if config is None or not brain_login.signed_in():
                sys.exit("brain: run `brain login` once on this computer: the owner acts here (BRAIN_AGENT is not set)"
                         " and is not signed in, and BRAIN_OWNER_TOKEN_FILE is not set"
                         + ("; BRAIN_LOGIN_CONFIG, which `brain login` needs, is not set either" if config is None else ""))
            self.source = "the stored sign-in"
            self.login_config = config
            self.url = config["publicBaseUrl"]
            self.open = brain_signin.direct_opener().open

    def call(self, method, path, query=None, body=None, read=json.load, data=None, headers=None):
        """The service's answer. BODY is sent as JSON; or DATA as it is, with the HEADERS that tell of it."""
        url = self.url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None}, doseq=True)
        # Not as \u escapes, which make a page in another script twice as large or more.
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode(errors="surrogatepass")
            headers = {"Content-Type": "application/json"}
        request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            # Also refresh in long-lived commands (changes --follow, zotero-connector).
            token = brain_login.access_token(self.login_config) if self.login_config else self.token
        except brain_login.LoginError as error:
            raise BrainError(str(error)) from None
        request.add_header("Authorization", f"Bearer {token}")
        request.add_header("X-Brain-Session", session_id())
        try:
            with self.open(request, timeout=60) as response:
                try:
                    return read(response)
                except ValueError:
                    changed = "" if method == "GET" else "; what you sent may have been done all the same"
                    raise BrainError(f"{self.url} gave an answer that is not brain's, or half of one{changed}") from None
        except urllib.error.HTTPError as error:
            if 300 <= error.code < 400 and error.headers.get("Location"):
                setting = "the sign-in's publicBaseUrl" if self.login_config else "BRAIN_URL"
                # Without its query, which can hold a key.
                there = urllib.parse.urlsplit(urllib.parse.urljoin(url, error.headers["Location"]))
                raise BrainError(f"{self.url} redirects to {there.scheme}://{there.netloc.rpartition('@')[2]}{there.path}"
                                 f" (HTTP {error.code}), where nothing was sent: correct {setting}", error.code) from None
            try:
                payload = json.load(error)
            except (ValueError, OSError, http.client.HTTPException):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            message = payload.get("error", error.reason)
            if payload.get("similar"):
                message += "\n" + brain_format.similar(payload["similar"])
            raise BrainError(f"{message} (HTTP {error.code})", error.code, payload) from None
        except urllib.error.URLError as error:
            raise BrainError(f"cannot reach {self.url}: {error.reason}") from None
        except (OSError, http.client.HTTPException) as error:
            # Sent, but the answer was lost on the way (a timeout, a dropped connection).
            raise BrainError(f"no answer from {self.url}: {error or type(error).__name__}") from None

    def resolve(self, ref):
        """A node id, or an identifier written scheme:value (doi:10.1000/x)."""
        if ":" in ref:
            scheme, value = ref.split(":", 1)
            return self.call("GET", "/v1/resolve", {"scheme": scheme, "value": value})["id"]
        # Into an address: an id needs no quoting, and a title given for one is then refused as no id.
        return urllib.parse.quote(ref, safe="")


def clean(text):
    """TEXT for a terminal, which would obey the control characters in a record."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "\ufffd", text.replace("\r\n", "\n"))


def say(text, **where):
    print(clean(text), **where)


def may_be_done(error):
    """Whether a write may have been done though it failed: no answer, or one of a gateway or a broken service."""
    return error.status is None or error.status >= 500


def call_again(client, method, path, body):
    """A write whose client_id makes a resend store nothing new: sent again,
    up to 3 times a second apart, when no answer came or the service failed (5xx)."""
    for attempt in range(4):
        try:
            return client.call(method, path, body=body)
        except BrainError as error:
            if attempt == 3 or error.status is not None and error.status < 500:
                raise
        time.sleep(1)


def stdin_text(parser, text):
    """TEXT as given, or when it is omitted or -, standard input with one
    trailing newline removed. Omitted with a terminal there, the usage."""
    if text is None and sys.stdin.isatty():
        parser.error("give the text, or pipe it in")
    if text is None or text == "-":
        text = sys.stdin.read()
        return text[:-1] if text.endswith("\n") else text
    return text


BLOCK = "a block: copy its id from the prompt or the wake, like 16-31"


def block_argument(text, generation=False):
    """(lo, hi, generation) of a block as the prompts and the wake print it,
    A-B, and with GENERATION A-B:G (generation None without :G)."""
    match = re.fullmatch(r"([0-9]+)-([0-9]+)" + (r"(?::([0-9]+))?" if generation else ""), text)
    if not match:
        sys.exit(f"brain: {text!r} is not {BLOCK}")
    lo, hi = int(match[1]), int(match[2])
    width = hi - lo + 1
    if width < 2 or width & (width - 1) or lo % width:
        sys.exit(f"brain: {text} is not {BLOCK}")
    return lo, hi, int(match[3]) if generation and match[3] is not None else None


def then_next(out):
    """The next compression's prompt, after a blank line, when one is due."""
    return "\n\n" + brain_format.compress_prompt(out["next"]) if out.get("next") else ""


def read_body(args):
    if args.body_file is None:
        return args.body
    try:
        return sys.stdin.read() if args.body_file == "-" else Path(args.body_file).read_bytes().decode()
    except OSError as error:
        raise BrainError(f"cannot read the text in {args.body_file!r}: {error.strerror}") from None
    except UnicodeDecodeError:
        raise BrainError(f"the text in {args.body_file!r} is not UTF-8") from None


def page_options(args):
    """What --html and --source ask for, as the fields of a write."""
    fields = {}
    if args.html is not None:
        try:
            fields["html"] = (sys.stdin.buffer.read() if args.html == "-" else Path(args.html).read_bytes()).decode()
        except OSError as error:
            sys.exit(f"brain: cannot read {args.html!r}: {error.strerror}")
        except UnicodeDecodeError:
            sys.exit("brain: the page is not UTF-8")
    if args.source is not None:
        source = {"url": args.source, "provider": args.provider, "version": args.source_version}
        fields["source"] = {key: value for key, value in source.items() if value is not None}
    elif args.provider or args.source_version:
        sys.exit("brain: --provider and --source-version say more about --source URL")
    return fields


def is_page(node):
    """Whether NODE is an HTML page brain holds, a note or an artifact."""
    page = node["props"].get("page")
    return node["kind"] in ("note", "artifact") and isinstance(page, dict) and page.get("format") == "html"


def page_bytes(client, nid, revision=None):
    """The page a note is, exactly as it was given."""
    return client.call("GET", f"/v1/nodes/{nid}/html", {"revision": revision}, read=lambda response: response.read())


def upload(client, path, record):
    """Have brain keep the file at PATH: sent as it is read, with RECORD, what to say of it."""
    if not Path(path).is_file():
        raise BrainError(f"{path} is no file here")
    try:
        file = open(path, "rb")
    except OSError as error:
        raise BrainError(f"cannot read {path}: {error.strerror}") from None
    with file:
        size = os.fstat(file.fileno()).st_size

        def parts():
            left = size
            while left:
                data = file.read(min(left, 65536))
                if not data:
                    raise EOFError
                left -= len(data)
                yield data

        record = {"title": Path(path).name, **record, "props": {"filename": Path(path).name}}
        try:
            return client.call("POST", "/v1/files", data=parts(), headers={
                "Content-Type": "application/octet-stream", "Content-Length": str(size),
                "X-Brain-File": json.dumps(record)})
        except EOFError:
            raise BrainError(f"{path} became shorter while it was sent: nothing was saved") from None
        except BrainError as error:
            if error.status is None:
                raise BrainError(f"{error}\nbrain: {path} is probably not saved: brain breaks off what it"
                                 " refuses, such as a file that is too large. Look with brain recent before"
                                 " sending it again") from None
            raise


def fetch(client, ref, output, force):
    """Write the file brain keeps as REF to OUTPUT, or here under its own name. It is
    put there only whole, and over another file only with FORCE."""
    node = client.call("GET", f"/v1/nodes/{urllib.parse.quote(ref, safe='')}")
    target = Path(output or brain_location.bare_name(node["props"].get("filename") or node["title"], node["id"]))
    exists = BrainError(f"{target} exists: --force writes over it, -o FILE writes elsewhere")
    if not force and os.path.lexists(target):
        raise exists
    try:
        handle, partial = tempfile.mkstemp(prefix=".brain-", dir=target.parent)
    except OSError as error:
        raise BrainError(f"cannot write {target}: {error.strerror}") from None
    try:
        with open(handle, "wb") as file:
            def save(response):
                digest = hashlib.sha256()
                while data := response.read(65536):
                    digest.update(data)
                    file.write(data)
                return digest.hexdigest()
            digest = client.call("GET", f"/v1/nodes/{node['id']}/content", read=save)
        if digest != node["props"]["sha256"]:
            raise BrainError(f"the file did not arrive whole: nothing was written to {target}")
        if not force:
            os.close(os.open(target, os.O_CREAT | os.O_EXCL))
        os.replace(partial, target)
    except FileExistsError:
        raise exists from None
    except OSError as error:
        raise BrainError(f"cannot write {target}: {error.strerror}") from None
    finally:
        Path(partial).unlink(missing_ok=True)
    return {"id": node["id"], "path": str(target), "size": node["props"]["size"], "sha256": digest}


def parse_props(pairs, props_json):
    try:
        props = json.loads(props_json) if props_json else {}
    except ValueError as error:
        sys.exit(f"brain: --props-json is not JSON: {error}")
    if not isinstance(props, dict):
        sys.exit("brain: --props-json must be a JSON object")
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        if not sep:
            sys.exit(f"brain: --prop takes key=value, not {pair!r}")
        try:
            props[key] = json.loads(value)
        except ValueError:
            props[key] = value
        # A version (1.10) or a commit (4511e46) is a text, and not the number it would be as JSON.
        if isinstance(props[key], float) and json.dumps(props[key]) != value:
            props[key] = value
    return props


def parse_identifiers(values):
    identifiers = []
    for value in values or []:
        scheme, sep, rest = value.partition(":")
        if not sep or not scheme or not rest:
            sys.exit(f"brain: --id takes scheme:value, not {value!r}")
        identifiers.append({"scheme": scheme, "value": rest})
    return identifiers


def hiding_text(hiding):
    if not hiding:
        return "no tag you may use hides a record: what you add is open to every client of brain"
    return "\n".join(["tags that hide a record (what carries none is open to every client of brain):",
                      *(f"  {tag:<8} from all but {who}" for tag, who in hiding.items())])


def none_or(value):
    return None if value == "none" else value


def task_fields(args):
    body = {}
    for key in ("state", "priority", "due", "scheduled", "recur", "waiting_on", "checklist_source"):
        value = getattr(args, key, None)
        if value is not None:
            body[key] = none_or(value)
    text = read_body(args)
    if text is not None:
        body["body"] = text
    return body


def join_cursors(words):
    """The arguments with each `--after CURSOR` as one word: a page cursor may
    start with -, and argparse would take it for an option."""
    words, joined = iter(words), []
    for word in words:
        if word == "--":
            return [*joined, word, *words]
        value = next(words, None) if word == "--after" else None
        joined.append(word if value is None else f"{word}={value}")
    return joined


def retag_words(words):
    """`brain tag`'s arguments, as notmuch reads them: +a adds a tag, -b
    removes one, and the query starts at -- or at the first word that is
    neither. Returns the request for POST /v1/tag."""
    body = {"add": [], "remove": [], "dry_run": False}
    at = 0
    while at < len(words) and words[at] != "--" and words[at][:1] in ("+", "-"):
        if words[at] == "--dry-run":
            body["dry_run"] = True
        else:
            body["add" if words[at][0] == "+" else "remove"].append(words[at][1:])
        at += 1
    if at < len(words) and words[at] == "--":
        at += 1
    # Read as a word to search for, it would let a preview change records.
    if option := next((word for word in words[at:] if re.match("--[a-z]", word)), None):
        sys.exit(f"brain: {option} goes before the query; to search for it, put it in quotes: '\"{option}\"'")
    body["query"] = " ".join(words[at:])
    if not body["query"] or not (body["add"] or body["remove"]):
        sys.exit("brain: tag takes changes and a query: brain tag +a -b [--dry-run] -- QUERY")
    return body


def file_note(node):
    """Why a note kept in a file has no text in brain, or None for any other record."""
    if node["kind"] != "note" or "sources" not in node["props"]:
        return None
    paths = ", ".join(node["props"]["sources"]) or "a file that no longer holds it"
    return (f"brain: {node['id']} is a note kept in a file, with no text in brain: its text is in {paths},"
            " under the notes directory of the edwind that projects it")


def editor():
    """The editor to run, as a command, after checking there is a terminal to run it in."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("brain: this command runs an editor and needs a terminal; without one,"
                 " use brain add note or brain edit with --body-file")
    command = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not command:
        sys.exit("brain: set VISUAL or EDITOR to the editor to write in")
    return shlex.split(command)


def edit_text(command, text, name="note.md"):
    """Run the editor on TEXT in a file only the user can read, under
    $XDG_STATE_HOME/brain/drafts: kept text has to outlive a logout or a
    reboot, which empty $XDG_RUNTIME_DIR. Returns the text the editor leaves
    and the file, which the caller removes once the text is saved and keeps
    otherwise."""
    drafts = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "brain" / "drafts"
    try:
        drafts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        drafts.mkdir(mode=0o700, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="brain-", dir=drafts))
    except OSError as error:
        sys.exit(f"brain: cannot make a place for the text under {drafts}: {error.strerror}")
    path = directory / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(text.encode())
    try:
        failed = subprocess.run([*command, str(path)]).returncode != 0
    except OSError as error:
        sys.exit(f"brain: cannot run the editor: {error}; the text is in {path}")
    except KeyboardInterrupt:
        print(f"brain: interrupted; nothing was sent, and the text is in {path}", file=sys.stderr)
        sys.exit(130)
    if failed:
        sys.exit(f"brain: the editor failed; nothing was sent, and the text is in {path}")
    try:
        return path.read_bytes().decode(), path
    except UnicodeDecodeError:
        sys.exit(f"brain: the text is not UTF-8; nothing was sent, and it is in {path}")


def discard(path):
    shutil.rmtree(path.parent)


def note_tags(args):
    if args.tags:
        return args.tags
    return [tag for tag in re.split(r"[\s,]+", os.environ.get("BRAIN_NOTE_TAGS", "")) if tag]


def task_operations(args, *, batch=False):
    """Translate one parsed add/set/done command for either task endpoint."""
    if args.action == "add":
        body = {"title": " ".join(args.title), **task_fields(args)}
        if args.tags:
            body["tags"] = args.tags
        # Only in a batch does omission mean "inherit the batch prefix".
        if args.client_id is not None and (batch or args.client_id):
            body["client_id"] = args.client_id
        yield {"op": "add", **body}
    elif args.action == "set":
        body = task_fields(args)
        if args.title:
            body["title"] = args.title
        if args.tags:
            body["add_tags"] = args.tags
        if args.untag:
            body["remove_tags"] = args.untag
        if args.expect_revision is not None:
            body["expect_revision"] = args.expect_revision
        if args.base_revision is not None:
            body["base_revision"] = args.base_revision
        if args.delete:
            body["deleted"] = True
        if args.apply_checklist:
            body["apply_checklist"] = True
        if not body:
            raise BrainError("nothing to change")
        yield {"op": "set", "ref": args.ref, **body}
    else:
        for ref in args.refs:
            yield {"op": "done", "ref": ref, "cancel": args.cancel}


def task_command(client, args):
    results = []
    for body in task_operations(args):
        action = body.pop("op")
        if action == "add":
            return client.call("POST", "/v1/tasks", body=body)
        ref = body.pop("ref")
        if action == "done":
            body = {"state": "cancelled" if body["cancel"] else "done"}
        try:
            results.append(client.call("PATCH", f"/v1/tasks/{urllib.parse.quote(ref, safe='')}", body=body))
        except BrainError as error:
            if not results:
                raise
            done = "\n".join(map(brain_format.task_line, results))
            raise BrainError(f"{ref}: {error}\nThose named before it are done; leave them out when you try again:\n{done}",
                             error.status, error.payload) from None
    return results if args.action == "done" else results[0]


def fetch_task(client, ref):
    task = client.call("GET", f"/v1/nodes/{client.resolve(ref)}")
    if task["kind"] != "task":
        raise BrainError(f"{ref} is a {task['kind']}, not a task")
    return task


def chosen_wait(task, blocker):
    for wait in task["waits_for"]:
        if wait["id"] == blocker["id"]:
            return wait
    raise BrainError(f"{task['title']} does not wait for {blocker['title']}")


def wait_command(client, args):
    """brain task wait, unwait and go-ahead: the task as it then stands."""
    task = fetch_task(client, args.ref)
    others = [fetch_task(client, ref) for ref in args.others or ()]
    if args.action == "wait":
        props = {**({"why": args.why} if args.why else {}), **({"prepare": True} if args.may_prepare else {})}
        if args.until:
            # A milestone: a task of its own, part of the one waited for, and hidden as that is.
            if len(others) != 1:
                raise BrainError("--until names a milestone of one task: give --for once")
            client.call("POST", "/v1/tasks", body={
                "title": args.until, "tags": others[0]["tags"],
                "links": [{"type": "contains", "from": others[0]["id"]},
                          {"type": "waits_for", "from": task["id"], "props": props}]})
        else:
            for other in others:
                client.call("POST", "/v1/edges", body={"src": task["id"], "type": "waits_for", "dst": other["id"],
                                                       "props": props})
    elif args.action == "unwait":
        for wait in [chosen_wait(task, other) for other in others]:
            client.call("POST", f"/v1/edges/{wait['edge_id']}/retract")
    else:
        waits = [chosen_wait(task, other) for other in others] if others else [
            wait for wait in task["waits_for"] if not wait["finished"] and wait["ahead"] is None]
        if not waits:
            raise BrainError(f"{task['title']} waits for nothing")
        for wait in waits:
            client.call("POST", "/v1/edges", body={"src": task["id"], "type": "goes_ahead_of", "dst": wait["id"],
                                                   "props": {"why": args.why}})
    return fetch_task(client, task["id"])


def last_list(client, name="catchup"):
    """Where the cursor of the last list NAME shown is kept, for --seen to mean that
    list and not what came since. One for each token: an agent that lists
    under the same user does not move what the owner was shown."""
    who = "sign-in" if client.login_config else client.token
    key = hashlib.sha256(f"{client.url}\n{who}".encode()).hexdigest()[:16]
    home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return home / "brain" / f"{name}-{key}"


def shown_cursor(client, *names):
    """The newest cursor of the last lists shown under NAMES, or None."""
    kept = [last_list(client, name) for name in names]
    return max((path.read_text().strip() for path in kept if path.exists()), key=lambda cursor: int(cursor or 0),
               default=None)


def keep_cursor(client, name, cursor):
    kept = last_list(client, name)
    kept.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    kept.write_text(cursor + "\n")


def show_closing_records(client, args):
    """Print the records --ack names when no list was shown here, and say how to
    acknowledge them as printed."""
    if args.json:
        raise BrainError("nothing was listed here yet: run brain catchup first, or give --cursor, that of the list shown")
    # First: a record that changes after this line is refused for this cursor.
    cursor = client.call("GET", "/v1/catchup", {"limit": 1})["cursor"]
    for ref in args.ack:
        record = client.call("GET", f"/v1/nodes/{client.resolve(ref)}")
        if record["kind"] != "note" or "closing-record" not in record["tags"]:
            raise BrainError(f"{ref} is not a closing record")
        say(brain_format.node(record), flush=True)
    raise BrainError("nothing is acknowledged yet, for no list was shown here. When you have read the above:\n"
                     f"brain catchup --ack {' '.join(args.ack)} --cursor {cursor}")


def catchup_command(client, args):
    """brain catchup, --seen and --ack. Listing moves nothing in brain."""
    shown = shown_cursor(client, "catchup")
    try:
        if args.seen is not None:
            cursor = args.seen or shown
            if not cursor:
                raise BrainError("nothing was listed here yet: run brain catchup first")
            out = client.call("POST", "/v1/catchup/seen", body={"cursor": cursor})
            if not args.json:
                print(f"caught up to {out['seen']['cursor']}")
            return out
        if args.ack:
            cursor = args.cursor or shown
            if not cursor:
                show_closing_records(client, args)
            out = []
            for ref in args.ack:
                out.append(client.call("POST", "/v1/catchup/acknowledged", body={"id": ref, "cursor": cursor}))
                if not args.json:
                    say(f"{brain_format.short_id(out[-1]['id'])} acknowledged", flush=True)
            return out
    except BrainError as error:
        if error.status == 403 and client.agent:
            raise BrainError(f"{error}\nAn agent acts here (BRAIN_AGENT is set). The owner runs this in their own terminal: "
                             f"brain catchup {'--ack ' + ' '.join(args.ack) if args.ack else '--seen'}") from None
        raise
    query = {"new": "1", "kind": args.kind, "tag": args.tag, "limit": 200}
    out = client.call("GET", "/v1/catchup", query)
    page = out
    while page["more"]:
        page = client.call("GET", "/v1/catchup", {**query, "before": page["changes"][-1]["cursor"]})
        out["changes"] += page["changes"]
    out["more"] = False
    if out.pop("more_artifacts", False):
        out["artifacts"] = artifact_pages(client, {"news": "1", "tag": args.tag})["results"]
    if args.json:
        return out
    say(brain_format.catchup(out))
    if args.kind or args.tag:
        print("\nThis is a part of what is new, so it does not count for --seen.")
        return out
    keep_cursor(client, "catchup", out["cursor"])
    if out["changes"]:
        print("\nRead it all? brain catchup --seen", end="")
        print(";  a finished agent or one page: brain catchup --ack ID" if out.get("artifacts") or any(
            "acknowledged" in change["node"] for change in out["changes"]) else "")
    return out


def artifact_pages(client, query):
    """The whole list of artifacts, page after page."""
    out = page = client.call("GET", "/v1/artifacts", query)
    while page["more"]:
        page = client.call("GET", "/v1/artifacts", {**query, "offset": len(out["results"])})
        out["results"] += page["results"]
    out["more"] = False
    return out


def artifacts_command(client, args):
    """brain artifacts: the list, --check, and the owner's --answered and --not-needed."""
    if args.check:
        return check_sources(client, args)
    if done := args.answered or args.not_needed:
        cursor = shown_cursor(client, "artifacts", "catchup")
        if not cursor:
            raise BrainError("nothing was listed here yet: run brain artifacts first")
        out = []
        for ref in done:
            out.append(client.call("POST", "/v1/artifacts/answered", body={
                "id": ref, "cursor": cursor, "answer": "answered" if args.answered else "not needed"}))
            if not args.json:
                say(f"{brain_format.short_id(out[-1]['id'])} no longer waits", flush=True)
        return out
    out = artifact_pages(client, {"state": args.state, "project": args.project, "tag": args.tag})
    if not args.json:
        say(brain_format.artifacts(out, folded=not args.all and not args.state))
        if not args.state and not args.project and not args.tag:
            keep_cursor(client, "artifacts", out["cursor"])
            if out["counts"]["waits"]:
                print("\nAnswered one? brain artifacts --answered ID (or --not-needed ID)")
    return out


def this_host():
    return socket.gethostname().partition(".")[0].lower()


# A record can name any folder here. So git looks only into one that this user owns, whatever else the user
# allows it (the empty safe.directory), and starts none of the programs that a folder's own settings can name.
GIT = ("git", "--no-pager", "--literal-pathspecs", "-c", "safe.directory=", "-c", "safe.bareRepository=explicit",
       "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")
GIT_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0"}


def git(folder, *words):
    """What git says in FOLDER, or None where it refuses or there is no repository."""
    try:
        done = subprocess.run([*GIT, "-C", str(folder), *words], capture_output=True, text=True, timeout=60,
                              env={**os.environ, **GIT_ENV})
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def folder_of(path):
    return path if path.is_dir() else path.parent


def made_of(names):
    """The source of an artifact made of the files or folders NAMES here, at the commit that is out."""
    paths = [Path(name).resolve() for name in names]
    if missing := [str(path) for path in paths if not path.exists()]:
        raise BrainError(f"--from names nothing here: {', '.join(missing)}")
    source = {"host": this_host(), "paths": [str(path) for path in paths]}
    top = git(folder_of(paths[0]), "rev-parse", "--show-toplevel")
    commit = top and git(top, "rev-parse", "--verify", "HEAD")
    if not commit:
        return source
    if not all(path.is_relative_to(top) for path in paths):
        raise BrainError("--from names paths of more than one repository")
    if git(top, "status", "--porcelain", "--", *source["paths"]):
        print("brain: what it is made of has changes that are not committed; the commit noted does not have them",
              file=sys.stderr)
    return {**source, "commit": commit, **({"whole": True} if Path(top) in paths else {})}


def moved_since(source):
    """(id, day) of the first commit here that changed what SOURCE names since its commit; None when it is as it
    was, False when that cannot be told here."""
    if not all(Path(path).is_absolute() for path in source["paths"]):
        return False
    top = git(folder_of(Path(source["paths"][0])), "rev-parse", "--show-toplevel")
    # What is out here says something of that commit only when it came after it.
    if not top or git(top, "merge-base", "--is-ancestor", source["commit"], "HEAD") is None:
        return False
    if git(top, "diff-tree", "--quiet", "--no-ext-diff", "--no-textconv", source["commit"], "HEAD", "--",
           *source["paths"]) is not None:
        return None
    since = git(top, "rev-list", "--reverse", "--timestamp", f"{source['commit']}..HEAD", "--", *source["paths"])
    if not since:
        return False
    stamp, commit = since.splitlines()[0].split()
    return commit, f"{datetime.fromtimestamp(int(stamp), timezone.utc):%Y-%m-%d}"


def check_sources(client, args):
    """Tell brain which artifacts made on this machine have a source that has moved on, or has not after all."""
    out = []
    for entry in artifact_pages(client, {"project": args.project})["results"]:
        source = entry["source"]
        if not source or not source["commit"] or source["host"] != this_host() or entry["state"] in ("replaced", "parked"):
            continue
        moved = moved_since(source)
        if moved is False:
            say(f"{brain_format.short_id(entry['id'])}  not checked: its source is not here, not this user's, or not at that commit or after it: {entry['title']}",
                file=sys.stderr)
            continue
        found = {"commit": moved[0], "at": moved[1]} if moved else {"commit": None}
        try:
            told = client.call("POST", "/v1/artifacts", body={
                "id": entry["id"], "moved": {**found, "revision": entry["revision"]}})
        except BrainError as error:
            if error.status != 409:
                raise
            say(f"{brain_format.short_id(entry['id'])}  {error}", file=sys.stderr)  # Changed while this looked.
            continue
        out.append(told)
        if not args.json and told["told"] != "unchanged":
            say(brain_format.artifact(told))
    if not args.json:
        print(f"{len(out)} checked, {sum(told['told'] != 'unchanged' for told in out)} changed")
    return out


def artifact_address(name):
    """How NAME, as given on the command line, names an artifact: the fields of a request."""
    if re.match(r"https?://", name, re.IGNORECASE):
        return {"url": name}
    if name.startswith(("url:", "path:")):
        return {"id": name}
    host, colon, path = name.partition(":")
    if colon and path.startswith("/") and brain_location.valid_host(host):
        return {"host": host, "path": path}
    if "/" in name or os.path.exists(name):
        path = os.path.abspath(name)  # As HOST:/path would name it: links are not followed.
        if not os.path.exists(path):
            raise BrainError(f"{name} is nothing here; on another machine it is HOST:/path")
        return {"host": this_host(), "path": path}
    return {"id": name}


def artifact_ref(name):
    """The reference to the artifact NAME names, an id or an address."""
    place = artifact_address(name)
    return place.get("id") or (f"url:{place['url']}" if "url" in place else f"path:{place['host']}:{place['path']}")


def tell_artifact(client, args):
    """brain artifact: tell brain of a finished thing, or what is now true of one."""
    body = artifact_address(args.address)
    if "id" in body and args.at:
        body = {**artifact_address(args.at), **body}
    task = os.environ.get("BRAIN_TASK", "")
    project = args.project or (task.removeprefix("project:") if task.startswith("project:") and args.title else None)
    for name, value in (("title", args.title), ("about", args.about), ("type", args.type), ("project", project),
                        ("provider", args.provider), ("version", args.version), ("changed_at", args.changed),
                        ("replaces", args.replaces and [artifact_ref(old) for old in args.replaces]), ("tags", [] if args.public else args.tags)):
        if value is not None:
            body[name] = value
    if args.no_project:
        body["project"] = None
    if args.source:
        body["source"] = made_of(args.source)
    if args.version_now:
        ref = urllib.parse.quote(artifact_ref(args.address), safe="")
        body["moved"] = {"version": args.version_now, "revision": client.call("GET", f"/v1/nodes/{ref}")["revision"]}
    if args.waits:
        body |= {"state": "waits", "question": args.waits}
    elif args.outdated:
        body |= {"state": "outdated", "why": args.outdated}
    elif args.parked is not None:
        body |= {"state": "parked", "why": args.parked or None}
    elif args.current or args.unjudged:
        body["state"] = "current" if args.current else "unjudged"
    out = client.call("POST", "/v1/artifacts", body=body)
    if not args.json:
        say(f"{out['told']}\n{brain_format.artifact(out)}")
    return out


def gate():
    """The answer of `brain task gate` to Claude Code. Only a wait stops an
    agent: where brain gives no answer, the call goes on with a warning."""
    ref = os.environ.get("BRAIN_TASK")
    if not ref:
        return None
    try:
        call = json.load(sys.stdin)
        why = brain_gate.refusal(fetch_task(Client(), ref), call["tool_name"], call.get("tool_input") or {})
    except (BrainError, SystemExit, ValueError, KeyError) as error:
        if getattr(error, "status", None) == 404:
            return None  # No such task, so none that waits: a project without a task of its own.
        return {"systemMessage": f"brain could not say whether {ref} waits for another task, so nothing is held: {error}"}
    return why and {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": why}}


def parse_task_line(parser, raw):
    line, cr, tail = raw.decode("utf-8").partition("\r")
    if cr and tail != "\n":
        raise BrainError("bare CR is not allowed; use LF or CRLF line endings")
    line = line.removesuffix("\n").lstrip()
    if not line or line.startswith("#"):
        return
    words = shlex.split(line)
    # argparse normally prints and exits, including for a help option. Keep
    # both out of batch output and surface the diagnostic at the source line.
    diagnostic = StringIO()
    with redirect_stderr(diagnostic), redirect_stdout(diagnostic):
        try:
            command = parser.parse_args(words)
        except SystemExit as error:
            if not error.code:
                raise BrainError("help is not a batch operation; use brain task <action> --help") from None
            raise BrainError(diagnostic.getvalue().strip()) from None
    if command.action not in ("add", "set", "done"):
        raise BrainError(f"a batch takes add, set and done, not {command.action}")
    return command


def batch_commands(parser, lines, *, from_stdin):
    stdin_user = "the batch" if from_stdin else None
    number = 1
    try:
        for raw in lines:
            command = parse_task_line(parser, raw)
            if command is not None:
                if getattr(command, "body_file", None) == "-":
                    if stdin_user is not None:
                        raise BrainError(f"--body-file - cannot read stdin; {stdin_user} already uses it")
                    stdin_user = f"line {number}"
                yield number, command
            number += 1
    except (BrainError, OSError, ValueError) as error:
        raise BrainError(f"line {number}: {error}") from None


def task_batch(client, args, parser):
    plan = []
    count = 0
    stdin = args.file == "-"
    try:
        source = nullcontext(sys.stdin.buffer) if stdin else open(args.file, "rb")
        with source as lines:
            for number, command in batch_commands(parser, lines, from_stdin=stdin):
                count += len(command.refs) if command.action == "done" else 1
                if count > brain_tasks.BATCH_LIMIT:
                    raise BrainError(f"a batch may contain at most {brain_tasks.BATCH_LIMIT} operations")
                plan.append((number, command))
    except OSError as error:
        raise BrainError(f"cannot read task batch: {error}") from None

    # Resolving a body may open a file or block on stdin. Do it only once the
    # whole plan fits and ownership of stdin is unambiguous.
    operations = []
    for number, command in plan:
        try:
            for operation in task_operations(command, batch=True):
                operation["line"] = number
                operations.append(operation)
        except (BrainError, OSError, ValueError) as error:
            raise BrainError(f"line {number}: {error}") from None
    body = {"operations": operations, "dry_run": args.dry_run}
    if args.client_id is not None:
        body["client_id"] = args.client_id
    return client.call("POST", "/v1/tasks/batch", body=body)


def card_pages(client, path):
    """Every card GET PATH lists, page after page; the last page's other fields."""
    cards, after = [], None
    while True:
        page = client.call("GET", path, {"after": after})
        cards += page["cards"]
        after = page["next_cursor"]
        if after is None:
            return {**page, "cards": cards, "next_cursor": None}


DECK_TITLE_CHARS = 1000  # a node's title, as the service takes it


def deck_title_problem(name):
    if "\n" in name or "\r" in name:
        return "a title is one line"
    if len(name) > DECK_TITLE_CHARS:
        return f"a title is at most {DECK_TITLE_CHARS} characters"
    return None


def decks_from_props(client, dry_run):
    """Each card the caller sees whose props.deck is a text and which is in no
    deck, into the note of that title tagged deck: found, or made with the tag
    deck, every hiding tag any of those cards carries and the other tags all of
    them carry. props.deck stays as it is. Names no title can be are left out,
    and every deck is looked up before any is written."""
    waiting = {}
    for card in card_pages(client, "/v1/cards")["cards"]:
        name = (card["props"] or {}).get("deck")
        if isinstance(name, str) and name.strip() and not card["decks"]:
            waiting.setdefault(name, []).append(card)
    hiding = set(client.call("GET", "/v1/whoami")["hiding"])
    report, skipped = [], []
    for name, cards in sorted(waiting.items()):
        ids = [card["id"] for card in cards]
        problem = deck_title_problem(name)
        if problem:
            skipped.append({"title": name, "reason": problem, "cards": ids})
            continue
        found = client.call("GET", "/v1/titles", {"title": name, "kind": "note", "tag": "deck",
                                                  "limit": 2})["results"]
        if len(found) > 1:
            raise BrainError(f"several notes tagged deck are titled {name!r} "
                             f"({', '.join(brain_format.short_id(row['id']) for row in found)}): "
                             "add the cards to one with brain deck add")
        tags = [set(card["tags"]) for card in cards]
        hidden = set().union(*tags) & hiding
        report.append({"title": name, "deck": found[0]["id"] if found else None, "created": not found,
                       "tags": found[0]["tags"] if found else sorted(set.intersection(*tags) | hidden | {"deck"}),
                       "cards": ids})
    if not dry_run:
        for entry in report:
            if entry["created"]:
                entry["deck"] = client.call("POST", "/v1/nodes", body={"kind": "note", "title": entry["title"],
                                                                        "tags": entry["tags"]})["id"]
            for start in range(0, len(entry["cards"]), 500):
                client.call("POST", f"/v1/decks/{entry['deck']}/cards",
                            body={"cards": entry["cards"][start:start + 500]})
    return {"dry_run": dry_run, "decks": report, "skipped": skipped}


def decks_from_props_text(out):
    lines = []
    for entry in out["decks"]:
        cards = brain_format.count(len(entry["cards"]), "card")
        deck = f"deck {brain_format.short_id(entry['deck'])} " if entry["deck"] else "deck "
        made = f"{deck}{json.dumps(entry['title'], ensure_ascii=False)} (tags {' '.join(entry['tags'])})"
        if out["dry_run"]:
            lines.append(f"would create {made} and add {cards}" if entry["created"] else f"would add {cards} to {made}")
        else:
            lines.append(f"created {made} and added {cards}" if entry["created"] else f"added {cards} to {made}")
    for entry in out["skipped"]:
        name = json.dumps(entry["title"][:40], ensure_ascii=False) + ("..." if len(entry["title"]) > 40 else "")
        lines.append(f"cannot make a deck titled {name}: {entry['reason']} "
                     f"({brain_format.count(len(entry['cards']), 'card')})")
    return "\n".join(lines) or "nothing to do: every card with a props.deck is in a deck"


def compress_command(client, args, parser):
    """brain compress: the next prompt, an answer to one, a redo or the count.
    A refusal (409) says what is due instead, as the service's answer does."""
    block, redo = args.block is not None, args.redo is not None
    if (redo or args.count) and block or redo and args.count:
        parser.error("give a block to answer, --redo or --count, one of them")
    if args.count:
        out = client.call("GET", "/v1/log/blocks")
        if not args.json:
            print(out["due"])
        return out
    if not redo and not block:
        out = client.call("GET", "/v1/log/blocks")
        if not args.json:
            say(brain_format.compress_prompt(out["next"]) if out["next"] else "Nothing to compress.")
        return out
    lo, hi, generation = block_argument(args.redo if redo else args.block, generation=True)
    try:
        if redo:
            body = {"lo": lo, "hi": hi, **({} if generation is None else {"generation": generation})}
            out = client.call("POST", "/v1/log/redo", body=body)
            done = f"Dropped {out['dropped']} summar{'y' if out['dropped'] == 1 else 'ies'} from #{lo}-{hi} up."
        else:
            out = client.call("POST", "/v1/log/blocks", body={"lo": lo, "hi": hi, "generation": generation or 0,
                                                              "text": stdin_text(parser, args.text)})
            done = f"Saved #{lo}-{hi}."
    except BrainError as error:
        if error.status != 409:
            raise
        print(f"brain: {error}", file=sys.stderr, flush=True)
        if args.json:
            json.dump(error.payload, sys.stdout, indent=2, ensure_ascii=False)
            print()
        elif error.payload.get("next"):
            say(brain_format.compress_prompt(error.payload["next"]))
        sys.exit(1)
    if not args.json:
        say(done + then_next(out))
    return out


def main():
    try:
        try:
            command()
        finally:
            sys.stdout.flush()
    except (BrainError, brain_login.LoginError) as error:
        sys.exit(f"brain: {clean(str(error))}")
    except BrokenPipeError:
        # Whoever read this (head, less) has gone. Not by SIGPIPE's default: that would also end a write
        # to the service whose connection drops, without a word.
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        sys.exit(141)


def tasks_listed(client, query, limit):
    """The first LIMIT tasks, page by page, and whether there are more."""
    rows, limit = [], max(1, limit)
    while True:
        asked = min(200, limit + 1 - len(rows))
        page = client.call("GET", "/v1/tasks", {**query, "limit": asked, "offset": len(rows)})["tasks"]
        rows += page
        if len(page) < asked or len(rows) > limit:
            return rows[:limit], len(rows) > limit


def command():
    parser = argparse.ArgumentParser(prog="brain", description="Shared memory for people and agents. "
                                     "Start with `brain guide`.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--json", action="store_true", help="print the service's JSON")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("guide", help="how and when to use brain (read this first)")
    commands.add_parser("login", help="sign in from any browser, including over SSH",
                        description="Open the printed link on any device. Confirm only if the page shows the "
                        "same code as your terminal. Requires BRAIN_LOGIN_CONFIG. The sign-in is the "
                        "owner's; where BRAIN_AGENT is set, an agent acts, with the agents' token.")
    commands.add_parser("logout", help="remove the stored sign-in; revoke it if configured")
    commands.add_parser("whoami", help="who acts here, the owner or an agent, and why; then the actor, trust and hiding tags")
    commands.add_parser("kinds", help="node kinds, edge types and the tags that hide a record")

    p = commands.add_parser("search", help="search by words, tags, kind, task ID and UTC occurrence date")
    p.add_argument("query", nargs="+", help="words, tag:x, kind:x, link:x, task:YYYYMMDD-HHMMSS, date:YYYY-MM-DD or "
                   "date:YYYY-MM-DD..YYYY-MM-DD (UTC occurrence days, inclusive); combine with and, or, not, ( ); "
                   "* finds everything")
    p.add_argument("--kind")
    p.add_argument("-n", "--limit", type=int, default=10)
    p.add_argument("--deleted", action="store_true", help="include deleted nodes")
    p.add_argument("--links", metavar="X[,Y]", help="under each hit, where its links that read so lead (brain kinds)")
    p.add_argument("--by", choices=("both", "words", "meaning"),
                   help="by the words, by what they mean, or both (default); tags, kinds, dates, IDs, "
                   "\"phrases\" and -exclusions are exact in each")

    p = commands.add_parser("like", help="the records nearest in meaning to one, those linked to it marked")
    p.add_argument("id")
    p.add_argument("--kind")
    p.add_argument("--tag", help="only nodes that carry this tag")
    p.add_argument("-n", "--limit", type=int, default=10)

    commands.add_parser("tag", help="add and remove tags on all a search finds: tag +a -b [--dry-run] -- QUERY")

    p = commands.add_parser("recent", help="recently written nodes")
    p.add_argument("--kind")
    p.add_argument("--tag", help="only nodes that carry this tag")
    p.add_argument("--session", help="only nodes written in this session")
    p.add_argument("-n", "--limit", type=int, default=20)

    p = commands.add_parser("wake", help="the memories to start a session with")
    p.add_argument("--lines", type=int, help="at most this many lines (default 96)")
    p.add_argument("--max-bytes", type=int, help=f"at most this many bytes (with the memory log: default"
                   f" {WAKE_BYTES}; without it, the lowest-ranked lines are dropped to fit)")
    p.add_argument("--project", help="rank this project's memories first (default: the git repository)")

    p = commands.add_parser("zoom", help="open a summary of the memory log into its halves; without one, the log")
    p.add_argument("block", nargs="?", metavar="A-B", help="a summary's range, as the wake prints it")

    p = commands.add_parser("recall", help="the newest lines of the memory log that match a regex, case aside")
    p.add_argument("regex", help="a PostgreSQL regex, matched against each line as printed: #N YYYY-MM-DD text")

    remember = p = commands.add_parser("remember", help="add a line to the memory log: one line, at most 280 bytes")
    p.add_argument("line", nargs="?", help="the line; omitted or -, it is read from standard input")
    p.add_argument("--about", action="append", metavar="REF",
                   help="a record the line is about (repeatable, at most 4): an id or scheme:value")
    p.add_argument("--client-id", help="makes a remember run again return the first one's line "
                   "(default: a new key, which a retry after a lost answer keeps)")
    p.add_argument("--at", metavar="WHEN", help="owner only, to import older memories, oldest first (positions keep"
                   " the order they are sent in): when it happened, YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS with Z or"
                   " ±HH:MM")

    compressing = p = commands.add_parser("compress", help="the memory log's next compression, or answer one")
    p.add_argument("block", nargs="?", metavar="A-B[:G]", help="the block the prompt names, to answer it")
    p.add_argument("text", nargs="?", help="its summary, one line; omitted or -, it is read from standard input")
    p.add_argument("--redo", metavar="A-B[:G]", help="drop this summary and those above it, to compress them again")
    p.add_argument("--count", action="store_true", help="print how many compressions are due")

    commands.add_parser("decks", help="the decks: records that contain flashcards, with how many")
    p = commands.add_parser("deck", help="a deck's cards; deck add or deck remove changes them")
    p.add_argument("words", nargs="+", metavar="DECK | add DECK CARD... | remove DECK CARD...",
                   help="a deck (id or scheme:value) to list its cards, or add or remove, a deck and cards")
    p = commands.add_parser("due", help="the flashcards to review now, in order")
    p.add_argument("--deck", action="append", metavar="REF", help="only this deck's cards (repeatable)")
    p.add_argument("-n", "--limit", type=int, help="how many cards to list (1-100, default 20)")
    p.add_argument("--new", type=int, metavar="N", help="how many new cards may be started in a day (default 10)")
    p.add_argument("--tz", help="the IANA time zone in which a day begins, at 04:00 (default UTC)")
    p = commands.add_parser("decks-from-props", help="once: put each card whose props.deck names a deck, and"
                            " which is in none, into the note of that title tagged deck, made if need be")
    p.add_argument("--dry-run", action="store_true", help="say what would be done, and do nothing")
    p = commands.add_parser("reviews", help="card reviews, in the order brain received them, after a cursor")
    p.add_argument("--card", metavar="REF", help="only this card's reviews")
    p.add_argument("--after", default="0", help="a cursor from an earlier answer")
    p.add_argument("-n", "--limit", type=int, default=100)

    p = commands.add_parser("show", help="a node with its identifiers and links")
    p.add_argument("ref", help="node id or scheme:value identifier")
    p.add_argument("--history", action="store_true", help="also print earlier versions")

    p = commands.add_parser("item", help="open a note or reference with its ordered documents and files")
    p.add_argument("ref", help="parent record id or scheme:value identifier")
    p.add_argument("-n", "--limit", type=int, help="parts per page (1–20)")
    p.add_argument("--after", help="continue from the previous page's cursor")

    def content_options(p, *, creating=False):
        text = p.add_mutually_exclusive_group()
        text.add_argument("--body", help="body text")
        text.add_argument("--body-file", help="read the body from a file, or - for stdin")
        p.add_argument("--html", metavar="FILE", help="a whole HTML page instead of a body, for a note; - for stdin")
        p.add_argument("--source", metavar="URL", help="with --html: where the page is kept elsewhere, e.g. its"
                       " claude.ai address; brain add with the same URL updates the note that holds it")
        p.add_argument("--provider", help="with --source: who keeps it there (default: the URL's host)")
        p.add_argument("--source-version", metavar="VERSION", help="with --source: its version there")
        p.add_argument("--prop", action="append", metavar="KEY=VALUE",
                       help="set a property (VALUE is JSON when it can be; 1.10 or 4511e46 stays a text)")
        p.add_argument("--props-json", help="properties as a JSON object")
        p.add_argument("--id", action="append", dest="ids", metavar="SCHEME:VALUE",
                       help="attach an external identifier (doi:..., url:..., org-id:...)")
        visibility = p.add_mutually_exclusive_group() if creating else p
        visibility.add_argument("--tag", "-t", action="append", dest="tags", metavar="TAG",
                                help="a tag to file it under (repeatable); `brain whoami` lists the tags that hide a record")
        if creating:
            visibility.add_argument("--public", action="store_const", const=[], dest="tags",
                                    help="deliberately leave it untagged; a new item part otherwise copies its parents' tags")
        p.add_argument("--occurred", help="when it happened, with its time and Z or UTC offset, e.g. 2026-12-24T14:30:00+01:00 "
                       "(a day alone is not taken); omitted means undated")

    p = commands.add_parser("add", help="add a node")
    p.add_argument("kind", help='e.g. note, reference or file. `brain add file PATH` has brain keep the file. '
                   'With --prop or --props-json it makes a record that only tells of a file, under the title given: '
                   'location is {"kind":"unknown"}, {"kind":"body"}, or {"kind":"path","host":…,"path":…}')
    p.add_argument("title", nargs="?", help="for a file that brain is to keep, its path here")
    p.add_argument("--title", dest="file_title", metavar="TITLE",
                   help="the title of a file that brain is to keep (default: its name)")
    content_options(p, creating=True)
    p.add_argument("--link", action="append", metavar="TYPE:REF",
                   help="link the new node to REF (repeatable), e.g. attached:<parent> for a file")
    p.add_argument("--links-json", help='inline links as a JSON list, e.g. '
                   '\'[{"type":"contains","from":"citekey:paper","key":"doc:000010"}]\' for a new document note')
    p.add_argument("--force", action="store_true",
                   help="add a memory even though similar ones exist; with --source, write over a page changed in brain")

    p = commands.add_parser("cat", help="print a record's body exactly as brain holds it: of an HTML page, its source")
    p.add_argument("ref", help="node id or scheme:value identifier")
    p.add_argument("--text", action="store_true", help="of an HTML page, the text brain reads in it")

    p = commands.add_parser("get", help="write a file that brain keeps to disk")
    p.add_argument("ref", help="the file's record: node id or scheme:value identifier")
    p.add_argument("-o", "--output", metavar="FILE", help="write it here (default: in this folder, under its own name)")
    p.add_argument("--force", action="store_true", help="write over a file that is there")

    p = commands.add_parser("page", help="open a note that is an HTML page in the browser, in a sandbox without"
                            " network access, or write it to a file")
    p.add_argument("ref", help="node id or scheme:value identifier")
    p.add_argument("-o", "--output", metavar="FILE", help="write the page here, exactly as it is, and open nothing")
    p.add_argument("--revision", type=int, help="the page as it was at this revision of the note")

    p = commands.add_parser("new", help="write a new note in $VISUAL or $EDITOR")
    p.add_argument("title", nargs="+")
    p.add_argument("--tag", "-t", action="append", dest="tags", metavar="TAG",
                   help="a tag to file it under (repeatable); without one, the tags in BRAIN_NOTE_TAGS")

    p = commands.add_parser("edit", help="change a node (keeps the old version); with no options,"
                            " edit its body in $VISUAL or $EDITOR")
    p.add_argument("ref")
    p.add_argument("--title")
    content_options(p)
    p.add_argument("--unset", action="append", metavar="KEY", help="remove a property")
    p.add_argument("--untag", action="append", metavar="TAG", help="remove a tag (repeatable)")
    p.add_argument("--kind")
    p.add_argument("--trust", choices=["external", "agent", "owner"],
                   help="set trust (only the owner raises it to owner)")
    p.add_argument("--delete", action="store_true", help="tombstone the node")
    p.add_argument("--undelete", action="store_true")
    p.add_argument("--expect-revision", type=int,
                   help="fail instead of overwriting if someone else changed it first")

    p = commands.add_parser("link", help="add an edge: SRC TYPE DST")
    p.add_argument("src")
    p.add_argument("type", help="e.g. PARENT contains NOTE, or FILE attached PARENT (no key)")
    p.add_argument("dst")
    p.add_argument("--key", help="tells parallel edges apart; on contains, doc: and exactly six ASCII digits "
                   "order a document note within its note or reference parent")
    p.add_argument("--confidence", type=float, help="for inferred edges, 0..1")
    p.add_argument("--method", help="manual (default), agent, embedding, ...")

    p = commands.add_parser("import", help="coding sessions from Claude Code, Codex and omp logs")
    p.add_argument("--harness", action="append", choices=list(brain_import.LOGS),
                   help="only this harness's logs (repeatable; default all)")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    p.add_argument("--state", type=Path, default=state_home / "brain" / "import.json",
                   help="what was already read (default %(default)s)")
    p.add_argument("--tag", "-t", action="append", dest="tags", metavar="TAG", required=True,
                   help="a tag for the sessions and their messages (repeatable, at least one). A session"
                   " brain already holds keeps its own tags, and its new messages carry them too. A hiding"
                   " tag needs a token cleared for it (`brain whoami` lists those you may use)")
    p.add_argument("--rate-kib", type=int, default=256, help="send at most this many KiB a second")
    p.add_argument("--dry-run", action="store_true", help="list the sessions that would be sent")

    p = commands.add_parser("unlink", help="retract an edge by its id")
    p.add_argument("edge")

    p = commands.add_parser("journal", help="add or list Markdown journal entries by authored date")
    actions = p.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="write a journal entry")
    listing = actions.add_parser("list", help="list a day or an inclusive range")
    for action in (add, listing):
        action.add_argument("date", metavar="DATE", help="authored calendar date, YYYY-MM-DD")
    add.add_argument("--tz", default="UTC", help="authored IANA time zone (default UTC)")
    add.add_argument("--occurred", metavar="INSTANT", help="offset-bearing timestamp on DATE in --tz "
                     "(default: first instant of the local day)")
    listing.add_argument("--tz", help="display instants in this IANA zone instead of each entry's authored zone; "
                         "does not change which entries are listed")
    add.add_argument("--title", help="default: the date")
    content = add.add_mutually_exclusive_group(required=True)
    content.add_argument("--body", help="Markdown text")
    content.add_argument("--body-file", help="read Markdown from a file, or - for stdin")
    add.add_argument("--file", action="append", dest="files", default=[], metavar="PATH",
                     help="a file for brain to keep with the entry, under the entry's tags (repeatable)")
    visibility = add.add_mutually_exclusive_group()
    visibility.add_argument("--tag", "-t", action="append", dest="tags",
                            help="a tag (repeatable); without one, use BRAIN_NOTE_TAGS")
    visibility.add_argument("--public", action="store_true", help="deliberately leave this entry untagged")
    listing.add_argument("--to", metavar="END", help="last date, inclusive (default: DATE)")
    listing.add_argument("-n", "--limit", type=int, help="page size (1–200, default 20)")
    listing.add_argument("--after", metavar="CURSOR", help="continue from the preceding page's next_cursor")

    def task_options(p):
        p.add_argument("--state", choices=["todo", "next", "waiting", "hold", "someday", "done", "cancelled"])
        p.add_argument("--priority", "-p", choices=["A", "B", "C", "none"])
        p.add_argument("--due", help="YYYY-MM-DD or YYYY-MM-DDTHH:MM; none clears it")
        p.add_argument("--scheduled", help="when to start or do it; none clears it")
        p.add_argument("--recur", help="Org interval (+1w, ++1d, .+1m), weekdays (tue,thu), or up to 366 fixed dates "
                       "(dates:2026-12-04,2026-12-18); none clears it")
        p.add_argument("--tag", "-t", action="append", dest="tags", help="a tag (repeatable)")
        p.add_argument("--waiting-on", help="who or what it waits on; none clears it")
        p.add_argument("--checklist-source", metavar="REF", help="copy a held note's steps now and on repeat; none detaches it")
        text = p.add_mutually_exclusive_group()
        text.add_argument("--body", help="notes")
        text.add_argument("--body-file", help="read the notes from a file, or - for stdin")

    task_parser = commands.add_parser("task", help="add or change tasks individually or in a batch")
    actions = task_parser.add_subparsers(dest="action", required=True)
    a = actions.add_parser("add", help="add a task")
    a.add_argument("title", nargs="+")
    task_options(a)
    a.add_argument("--client-id", help="makes a retried add return the first one's task")
    a = actions.add_parser("set", help="change a task")
    a.add_argument("ref", help="task:YYYYMMDD-HHMMSS, a node id, or its short id")
    a.add_argument("--title")
    task_options(a)
    a.add_argument("--untag", action="append", metavar="TAG", help="remove a tag (repeatable)")
    a.add_argument("--apply-checklist", action="store_true", help="refresh the task's steps from its note now")
    a.add_argument("--base-revision", type=int, help="merge changes against this revision")
    a.add_argument("--expect-revision", type=int)
    a.add_argument("--delete", action="store_true")
    a = actions.add_parser("done", help="mark tasks done (a repeating one moves to its next date)")
    a.add_argument("refs", nargs="+")
    a.add_argument("--cancel", action="store_true", help="cancelled instead of done")
    a = actions.add_parser("wait", help="let a task wait until another is done")
    a.add_argument("ref", help="the task that waits")
    a.add_argument("--for", action="append", dest="others", metavar="REF", required=True,
                   help="the task it waits for (repeatable: it waits for all)")
    a.add_argument("--until", metavar="TEXT", help="wait only for this part of it, which becomes a task of its own")
    a.add_argument("--may-prepare", action="store_true", help="it may be researched and designed, not built")
    a.add_argument("--why", help="the reason, one line")
    a = actions.add_parser("unwait", help="end a wait (the owner; or the session that set it, for ten minutes)")
    a.add_argument("ref", help="the task that waits")
    a.add_argument("--for", action="append", dest="others", metavar="REF", required=True, help="what it waits for")
    a = actions.add_parser("go-ahead", help="let a waiting task start all the same (the owner only)")
    a.add_argument("ref", help="the task that waits")
    a.add_argument("--for", action="append", dest="others", metavar="REF", help="only past this one (default: all)")
    a.add_argument("--why", required=True, help="the reason, one line; it is kept with the wait")
    a = actions.add_parser("tree", help="which tasks wait for which")
    a.add_argument("ref", nargs="?", help="only what hangs together with this task")
    a = actions.add_parser("ready", help="whether a task may start: exit code 0 yes, 3 no, any other no answer")
    a.add_argument("ref")
    a.add_argument("--prepare", action="store_true", help="whether it may at least be prepared")
    actions.add_parser("gate", help="hold an agent whose task ($BRAIN_TASK) waits: a PreToolUse hook of Claude Code")
    a = actions.add_parser("batch", help="apply a file of task commands as one transaction")
    a.add_argument("file", nargs="?", default="-", metavar="FILE",
                   help="one shell-quoted add/set/done per line; - or omitted for stdin")
    a.add_argument("--dry-run", action="store_true", help="preview without saving changes")
    a.add_argument("--client-id", metavar="PREFIX", help="derive stable client ids for adds without their own")

    p = commands.add_parser("tasks", help="list tasks, all or those a search finds")
    p.add_argument("query", nargs="*", help="as for search, e.g. words, tag:x, task:YYYYMMDD-HHMMSS, date:YYYY-MM-DD")
    p.add_argument("--state", default="open", help="open (default), closed, all, or states with commas")
    p.add_argument("--tag", help="only tasks that carry this tag")
    p.add_argument("-n", "--limit", type=int, default=100)

    p = commands.add_parser("agenda", help="overdue, then due or scheduled by day, then next actions")
    p.add_argument("--from", dest="start", help="first day, YYYY-MM-DD (default today, UTC)")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--tag", help="only tasks that carry this tag")
    p.add_argument("--projections", action=argparse.BooleanOptionalAction,
                   help="show later occurrences of repeating tasks (default: on for text, off for JSON)")

    p = commands.add_parser("changes", help="writes after a cursor, oldest first (the change feed)")
    p.add_argument("--after", default="0", help="a cursor from an earlier answer, or now")
    p.add_argument("--kind", help="only these node kinds, with commas")
    p.add_argument("--wait", type=int, default=0, help="seconds to wait for a change when there is none")
    p.add_argument("--follow", action="store_true", help="keep printing changes as they come")
    p.add_argument("-n", "--limit", type=int, default=100)

    p = commands.add_parser("catchup", help="what is new to the owner in brain: finished agents, then day by day")
    p.add_argument("--kind", help="only these kinds, with commas")
    p.add_argument("--tag", help="only records that carry this tag")
    what = p.add_mutually_exclusive_group()
    what.add_argument("--seen", nargs="?", const="", metavar="CURSOR",
                      help="you have read the last whole list shown here, or up to CURSOR (`cursor` with --json)")
    what.add_argument("--ack", nargs="+", metavar="ID", help="you have read these closing records, or seen these pages and builds")
    p.add_argument("--cursor", help="with --ack: that of the list you read them in, if not the last one shown here")

    p = commands.add_parser("artifact", help="tell brain of a page, film or build made for the owner, or of its state")
    p.add_argument("address", help="where it is: a web address, a path here, HOST:/path, or the id of a record")
    p.add_argument("title", nargs="?", help="what it is called (needed the first time)")
    p.add_argument("--about", metavar="TEXT", help="what it is, in one line")
    p.add_argument("--at", metavar="ADDRESS", help="with an id: where it is now")
    project = p.add_mutually_exclusive_group()
    project.add_argument("--project", metavar="NAME", help="the project that made it (default: that of BRAIN_TASK)")
    project.add_argument("--no-project", action="store_true", help="it is no project's; takes off the one it has")
    p.add_argument("--from", action="append", dest="source", metavar="PATH",
                   help="a file or subfolder here that it is made of (repeatable); its commit is noted")
    p.add_argument("--type", help="one word: page, film, picture, build, report, ... (default: by its address)")
    p.add_argument("--provider", help="who serves it, if the address does not say")
    p.add_argument("--version", help="its version at that address")
    p.add_argument("--version-now", metavar="VERSION", help="the version you found there; another makes it out of date")
    what = p.add_mutually_exclusive_group()
    what.add_argument("--current", action="store_true", help="it is as it should be (what a new one is)")
    what.add_argument("--waits", metavar="QUESTION", help="it waits for the owner, with the one question")
    what.add_argument("--outdated", metavar="WHY", help="it is out of date")
    what.add_argument("--parked", nargs="?", const="", metavar="WHY", help="it is put aside")
    what.add_argument("--unjudged", action="store_true", help="nobody has judged it")
    p.add_argument("--replaces", action="append", metavar="ID",
                   help="an older artifact it takes the place of, by id or address (repeatable)")
    p.add_argument("--changed", metavar="WHEN", help="when the thing last changed, if not now (ISO, with offset)")
    tags = p.add_mutually_exclusive_group()
    tags.add_argument("--tag", "-t", action="append", dest="tags", metavar="TAG", help="the tags it has (repeatable)")
    tags.add_argument("--public", action="store_true", help="no tags, also when what it replaces has some")

    p = commands.add_parser("artifacts", help="pages, films and builds made for the owner, each with its state")
    p.add_argument("--state", help="only these, with commas: waits, current, outdated, unjudged, replaced, parked")
    p.add_argument("--project", metavar="NAME", help="only this project's")
    p.add_argument("--tag", help="only records that carry this tag")
    p.add_argument("--all", action="store_true", help="the replaced and the parked too, which are only counted otherwise")
    what = p.add_mutually_exclusive_group()
    what.add_argument("--answered", nargs="+", metavar="ID", help="you have answered what these waited for")
    what.add_argument("--not-needed", nargs="+", metavar="ID", help="what these waited for needs no answer")
    what.add_argument("--check", action="store_true", help="see here whether what each is made of has changed since")

    p = commands.add_parser("export", help="tasks as an Org file, or references as BibLaTeX (read-only copies)")
    p.add_argument("format", choices=["org", "bib"])
    p.add_argument("--state", default="all", help="tasks: open, closed or all (default)")
    p.add_argument("--tag", help="tasks: only those that carry this tag")
    p.add_argument("-o", "--output", help="write here (atomically) instead of to stdout")

    p = commands.add_parser("import-tasks", help="Org files, VTODOs and control-panel tasks, once")
    p.add_argument("sources", nargs="+", metavar="SOURCE[=TAG,TAG]",
                   help="an Org file or directory, a directory of .ics files, or a tasks.json; the tags"
                   " go on each of its tasks beside the task's own")
    p.add_argument("--apply", action="store_true", help="write; without it, only report")
    p.add_argument("--report", help="also write the full report here as JSON")

    p = commands.add_parser("import-nodes", help="references and flashcards from the old nodes database's JSON export, once")
    p.add_argument("export", type=Path)
    p.add_argument("--tag", "-t", action="append", dest="tags", metavar="TAG", default=[],
                   help="a tag for the imported nodes (repeatable)")
    p.add_argument("--source-host", metavar="NAME", help="machine on which the export's absolute POSIX attachment paths live")
    p.add_argument("--flashcards", action="store_true", help="also import the flashcards")
    p.add_argument("--rate-kib", type=int, default=256, help="send at most this many KiB a second")
    p.add_argument("--apply", action="store_true", help="write; without it, only report")

    p = commands.add_parser("zotero-connector", help="serve the Zotero Connector's local protocol, saving into brain")
    p.add_argument("--listen", default="127.0.0.1", help="address (default %(default)s)")
    p.add_argument("--port", type=int, default=23119, help="port; the extension uses %(default)s")
    p.add_argument("--tag", "-t", action="append", dest="tags", metavar="TAG", default=[],
                   help="a tag for saved references (repeatable)")

    # `brain tag` reads its own words: -b there removes a tag and is no option.
    argv = sys.argv[1:]
    at = next((i for i, word in enumerate(argv) if not word.startswith("-")), None)
    retag = None
    if at is not None and argv[at] == "tag" and not {"-h", "--help"} & {*argv[at + 1:]}:
        retag, argv = retag_words(argv[at + 1:]), argv[:at + 1]
    args = parser.parse_args(join_cursors(argv))
    if args.command == "catchup" and args.cursor and not args.ack:
        parser.error("--cursor goes with --ack")
    if args.command == "catchup" and args.seen is not None and (args.kind or args.tag):
        parser.error("--seen is for everything on the list; --kind and --tag do not go with it")

    if args.command == "guide":
        print(GUIDE.read_text())
        return

    if args.command in ("login", "logout"):
        if args.command == "logout":
            brain_login.logout()
        else:
            if agent_acts():
                sys.exit("brain: BRAIN_AGENT is set, so an agent acts here; only the owner signs in, in their own terminal")
            brain_login.login(brain_login.settings())
            if os.environ.get("BRAIN_OWNER_TOKEN_FILE"):
                print("BRAIN_OWNER_TOKEN_FILE is set here: commands use that token, not this sign-in.", file=sys.stderr)
        return

    if args.command == "task" and args.action == "gate":
        if answer := gate():
            print(json.dumps(answer))
        return
    client = Client()
    out = None

    if args.command == "whoami":
        out = client.call("GET", "/v1/whoami")
        if not args.json:
            if out["trust"] == ("owner" if client.agent else "agent"):
                print(f"WRONG TOKEN: {client.source} should hold {'an agent' if client.agent else 'the owner'}'s token,"
                      f" but brain gives it the trust {out['trust']}")
            print(f"{'an agent' if client.agent else 'the owner'}, because BRAIN_AGENT is {'' if client.agent else 'not '}set"
                  f" (credential: {client.source})")
            print(f"{out['actor_name']} (token {out['token']}): trust {out['trust']}")
            print(hiding_text(out["hiding"]))
    elif args.command == "kinds":
        out = client.call("GET", "/v1/kinds")
        if not args.json:
            print("kinds:")
            for k in out["kinds"]:
                print(f"  {k['name']:<10} {k['description']}" + ("  (immutable)" if k["immutable"] else ""))
            print("edge types (forwards / backwards):")
            for t in out["edge_types"]:
                print(f"  {t['name']:<12} / {t['inverse'] or t['name']:<14} {t['description']}")
            print(hiding_text(out["hiding"]))
    elif args.command in ("search", "recent"):
        query = {"limit": args.limit, "kind": args.kind}
        if args.command == "search":
            query.update(q=" ".join(args.query), deleted="1" if args.deleted else None, by=args.by, links=args.links)
        else:
            query.update(session=args.session, tag=args.tag)
        out = client.call("GET", f"/v1/{args.command}", query)
        if not args.json:
            say("\n".join(brain_format.search_lines(out)) if args.command == "search"
                  else brain_format.results(out["results"]))
    elif args.command == "like":
        out = client.call("GET", f"/v1/nodes/{urllib.parse.quote(args.id, safe='')}/like",
                          {"limit": args.limit, "kind": args.kind, "tag": args.tag})
        if not args.json:
            say("\n".join(brain_format.like_lines(out)))
    elif args.command == "tag":
        if retag is None:
            parser.parse_args(["tag", "--help"])
        out = client.call("POST", "/v1/tag", body=retag)
        if not args.json:
            left = [f"{out[key]} {what}" for key, what in (("unchanged", "already read so"),
                                                           ("refused", "are not yours to change")) if out[key]]
            print(f"{'would retag' if out['dry_run'] else 'retagged'} {out['changed']} of {out['matched']} records"
                  + (f" ({', '.join(left)})" if left else ""))
    elif args.command == "wake":
        out = client.call("GET", "/v1/wake", {"lines": args.lines, "project": args.project or project_name(),
                                              "max_bytes": WAKE_BYTES if args.max_bytes is None else args.max_bytes})
        if not args.json:
            say(brain_format.wake(out, args.max_bytes))
    elif args.command == "zoom":
        query = {}
        if args.block is not None:
            lo, hi, _ = block_argument(args.block)
            query = {"lo": lo, "hi": hi}
        out = client.call("GET", "/v1/log/zoom", query)
        if not args.json:
            say(brain_format.zoom(out))
    elif args.command == "recall":
        out = client.call("GET", "/v1/log/recall", {"q": args.regex})
        if not args.json:
            say(brain_format.recall(out))
    elif args.command == "remember":
        body = {"text": stdin_text(remember, args.line), "about": args.about or [], "project": project_name(),
                "harness": harness(), "client_id": str(uuid.uuid4()) if args.client_id is None else args.client_id, "at": args.at}
        out = call_again(client, "POST", "/v1/log/lines", {k: v for k, v in body.items() if v is not None})
        if not args.json:
            print(f"Saved as #{out['props']['pos']}." + then_next(out))
    elif args.command == "compress":
        out = compress_command(client, args, compressing)
    elif args.command == "decks":
        out = client.call("GET", "/v1/decks")
        if not args.json:
            say(brain_format.decks(out["decks"]))
    elif args.command == "deck":
        action, *refs = args.words
        if action in ("add", "remove"):
            if len(refs) < 2:
                parser.error(f"deck {action} takes a deck and at least one card")
            deck = urllib.parse.quote(refs[0], safe="")
            out = client.call("POST", f"/v1/decks/{deck}/cards" + ("/remove" if action == "remove" else ""),
                              body={"cards": refs[1:]})
            if not args.json:
                done = out["added" if action == "add" else "removed"]
                print(f"{'added' if action == 'add' else 'removed'} {brain_format.count(len(done), 'card')}"
                      f" {'to' if action == 'add' else 'from'} deck {brain_format.short_id(out['deck'])}")
        elif refs:
            parser.error("deck takes one deck to list, or add or remove, a deck and cards")
        else:
            out = card_pages(client, f"/v1/decks/{urllib.parse.quote(action, safe='')}")
            if not args.json:
                say(brain_format.deck(out))
    elif args.command == "due":
        out = client.call("GET", "/v1/due", {"deck": args.deck, "limit": args.limit, "new": args.new, "tz": args.tz})
        if not args.json:
            say(brain_format.due(out))
    elif args.command == "decks-from-props":
        out = decks_from_props(client, args.dry_run)
        if not args.json:
            say(decks_from_props_text(out))
    elif args.command == "reviews":
        out = client.call("GET", "/v1/reviews", {"after": args.after, "card": args.card, "limit": args.limit})
        if not args.json:
            say(brain_format.reviews(out["reviews"]))
            print(f"cursor {out['cursor']}", file=sys.stderr)
    elif args.command == "item":
        ref = urllib.parse.quote(args.ref, safe="")
        out = client.call("GET", f"/v1/items/{ref}", {"limit": args.limit, "after": args.after})
        if not args.json:
            say(brain_format.item(out))
    elif args.command == "show":
        nid = client.resolve(args.ref)
        out = client.call("GET", f"/v1/nodes/{nid}")
        if args.history:
            out["history"] = client.call("GET", f"/v1/nodes/{nid}/history")["revisions"]
        if not args.json:
            say(brain_format.node(out, out.get("history", ())))
    elif args.command == "get":
        out = fetch(client, args.ref, args.output, args.force)
        if not args.json:
            print(out["path"])
    elif args.command == "add":
        keep = args.kind == "file" and args.title is not None and not args.prop and args.props_json is None
        if args.file_title is not None and not keep:
            parser.error("--title is for a file that brain is to keep; any other title comes right after the kind")
        try:
            links = json.loads(args.links_json) if args.links_json is not None else []
        except ValueError:
            sys.exit("brain: --links-json must be a JSON list of links")
        if not isinstance(links, list):
            sys.exit("brain: --links-json must be a JSON list of links")
        for link in args.link or []:
            rel, sep, ref = link.partition(":")
            if not sep:
                sys.exit(f"brain: --link takes TYPE:REF, not {link!r}")
            links.append({"type": rel, "to": client.resolve(ref)})
        page = page_options(args)
        if keep:
            if page:
                parser.error("--html and --source are for a note")
            if not Path(args.title).is_file():
                sys.exit(f"brain: no file {args.title} here. To record that a file exists elsewhere, say what is"
                         " known of it, such as --prop filename=NAME (brain guide)")
            if args.tags is None and not links:
                sys.exit("brain: who may see this file? Give it a tag (-t), the tags of the record it belongs to"
                         " (--link attached:REF), or leave it open to every client of brain (--public)")
            record = {"title": args.file_title, "body": read_body(args), "occurred_at": args.occurred,
                      "tags": args.tags, "identifiers": parse_identifiers(args.ids), "links": links}
            out = upload(client, args.title, {key: value for key, value in record.items() if value is not None})
        else:
            props = parse_props(args.prop, args.props_json)
            if args.kind == "memory" and "project" not in props and project_name():
                props["project"] = project_name()
            body = {
                "kind": args.kind,
                "title": args.title,
                "body": read_body(args),
                "props": props,
                "force": args.force,
                "occurred_at": args.occurred,
                "identifiers": parse_identifiers(args.ids),
                "links": links,
            }
            if args.tags is not None:
                body["tags"] = args.tags
            if page and body["body"] is None:
                del body["body"]
            out = client.call("POST", "/v1/nodes", body={**body, **page})
        if not args.json:
            say(brain_format.results([out]) + brain_format.inherited_tags(out)
                  + (f"\n  {out['imported']}, revision {out['revision']}" if out.get("imported") else "")
                  + ("\n  a record only: brain does not hold the file" if args.kind == "file" and not keep else ""))
    elif args.command == "cat":
        node = client.call("GET", f"/v1/nodes/{client.resolve(args.ref)}")
        if file_note(node):
            sys.exit(file_note(node))
        if node["body"] is None:
            sys.exit(f"brain: {node['id']} has no body")
        data = page_bytes(client, node["id"], node["revision"]) if is_page(node) and not args.text else node["body"].encode()
        sys.stdout.buffer.write(clean(data.decode(errors="replace")).encode() if sys.stdout.isatty() else data)
        sys.stdout.flush()
        return
    elif args.command == "page":
        node = client.call("GET", f"/v1/nodes/{client.resolve(args.ref)}")
        data = page_bytes(client, node["id"], args.revision)
        if args.output:
            try:
                Path(args.output).write_bytes(data)
            except OSError as error:
                sys.exit(f"brain: cannot write {args.output}: {error.strerror}")
            return
        # In a directory only the user can read, left there: the browser opens it in its own time.
        path = Path(tempfile.mkdtemp(prefix="brain-page-")) / "page.html"
        path.write_text(brain_page.sandboxed(data.decode(), node["title"] or "page"), encoding="utf-8", newline="")
        print(path)
        if not webbrowser.open(path.as_uri()):
            sys.exit("brain: no browser to open it in; the file above shows it in a sandbox")
        return
    elif args.command == "new":
        command = editor()
        text, path = edit_text(command, "")
        if not text.strip():
            discard(path)
            sys.exit("brain: nothing was written, so no note was made")
        # Without an answer from the service (a timeout, a connection reset, an
        # answer cut short, Ctrl-C) the note may have been made all the same.
        unsure = (f"brain: the note may not have been saved, or may have been: look with brain recent"
                  f" before sending its text again; it is in {path}")
        try:
            out = client.call("POST", "/v1/nodes", body={"kind": "note", "title": " ".join(args.title),
                                                         "body": text, "tags": note_tags(args)})
        except BrainError as error:
            if may_be_done(error):
                sys.exit(f"brain: {error}\n{unsure}")
            hint = ("\nbrain: an agent acts here (BRAIN_AGENT is set); if the note is private, it is the owner's to make, in their own terminal"
                    if error.status == 403 and client.agent else "")
            sys.exit(f"brain: {error}\nbrain: the note was not saved; its text is in {path}{hint}")
        except BaseException:
            print(unsure, file=sys.stderr)
            raise
        discard(path)
        if not args.json:
            say(brain_format.results([out]))
    elif args.command == "edit" and all(value is None or value is False for key, value in vars(args).items()
                                        if key not in ("json", "command", "ref")):
        command = editor()
        node = client.call("GET", f"/v1/nodes/{client.resolve(args.ref)}")
        if file_note(node):
            sys.exit(file_note(node))
        if node["deleted_at"]:
            sys.exit(f"brain: {node['id']} is deleted; brain edit {args.ref} --undelete restores it")
        page = is_page(node)
        before = page_bytes(client, node["id"], node["revision"]).decode() if page else node["body"] or ""
        text, path = edit_text(command, before, "page.html" if page else "note.md")
        unsure = (f"brain: your text may not have been saved, or may have been: look with brain show {args.ref}"
                  f" before sending it again; it is in {path}")
        if text == before:
            discard(path)
            print("unchanged: nothing was sent")
            return
        try:
            out = client.call("PATCH", f"/v1/nodes/{node['id']}",
                              body={"html" if page else "body": text, "expect_revision": node["revision"]})
        except BrainError as error:
            if error.status == 409:
                sys.exit(f"brain: {error}\nbrain: the record changed meanwhile, so nothing was saved;"
                         f" your text is in {path}")
            sys.exit(f"brain: {error}\n" + (unsure if may_be_done(error)
                                            else f"brain: nothing was saved; your text is in {path}"))
        except BaseException:
            print(unsure, file=sys.stderr)
            raise
        discard(path)
        if not args.json:
            say(f"{brain_format.results([out])}  (revision {out['revision']})")
    elif args.command == "edit":
        nid = client.resolve(args.ref)
        body = {}
        for field, value in (("title", args.title), ("kind", args.kind), ("add_tags", args.tags),
                             ("remove_tags", args.untag), ("trust", args.trust), ("occurred_at", args.occurred)):
            if value is not None:
                body[field] = value
        text = read_body(args)
        if text is not None:
            body["body"] = text
        body.update(page_options(args))
        props = parse_props(args.prop, args.props_json)
        if props:
            body["set_props"] = props
        if args.unset:
            body["unset_props"] = args.unset
        if args.ids:
            body["identifiers"] = parse_identifiers(args.ids)
        if args.delete or args.undelete:
            body["deleted"] = bool(args.delete)
        if args.expect_revision is not None:
            body["expect_revision"] = args.expect_revision
        out = client.call("PATCH", f"/v1/nodes/{nid}", body=body)
        if not args.json:
            say(f"{brain_format.results([out])}  (revision {out['revision']})")
    elif args.command == "link":
        body = {"src": client.resolve(args.src), "type": args.type, "dst": client.resolve(args.dst),
                "key": args.key, "confidence": args.confidence, "method": args.method}
        out = client.call("POST", "/v1/edges", body={k: v for k, v in body.items() if v is not None})
        if not args.json:
            print(f"edge {out['id']} ({out['trust']} trust)")
    elif args.command == "import":
        failed = brain_import.run(client, BrainError, args.harness or list(brain_import.LOGS), args.state,
                                  args.rate_kib * 1024, args.dry_run, args.tags)
        if failed:
            sys.exit(1)
        return
    elif args.command == "unlink":
        out = client.call("POST", f"/v1/edges/{urllib.parse.quote(args.edge, safe='')}/retract")
        if not args.json:
            print(f"retracted edge {out['id']}")
    elif args.command == "journal" and args.action == "add":
        tags = [] if args.public else note_tags(args)
        if not tags and not args.public:
            parser.error("journal add needs --tag, BRAIN_NOTE_TAGS, or --public to publish an untagged entry")
        body = {"date": args.date, "tz": args.tz, "body": read_body(args), "tags": tags}
        if args.title is not None:
            body["title"] = args.title
        if args.occurred is not None:
            body["occurred_at"] = args.occurred
        for path in args.files:
            if not os.access(path, os.R_OK) or not Path(path).is_file():
                sys.exit(f"brain: {path} is no file that can be read here: nothing was saved")
        out = client.call("POST", "/v1/journal", body=body)
        if not args.json:
            say(brain_format.results([out]))
        files = []
        for path in args.files:
            try:
                files.append(upload(client, path, {"links": [{"type": "attached", "to": out["id"]}]}))
            except BrainError as error:
                sys.exit(f"brain: {error}\nbrain: the entry is saved as {out['id']}, with {len(files)} of its"
                         f" {len(args.files)} files; add the others with"
                         f" brain add file PATH --link attached:{out['id']}")
        if files:
            out["files"] = files
            if not args.json:
                say(brain_format.results(files))
    elif args.command == "journal":
        out = client.call("GET", "/v1/journal", {"date": args.date, "to": args.to, "tz": args.tz,
                                                  "limit": args.limit, "after": args.after})
        if not args.json:
            say(brain_format.journal(out))
    elif args.command == "task" and args.action == "batch":
        out = task_batch(client, args, task_parser)
        if not args.json:
            say(brain_format.task_batch(out))
    elif args.command == "task" and args.action in ("wait", "unwait", "go-ahead"):
        out = wait_command(client, args)
        if not args.json:
            say(brain_format.task_line(out))
    elif args.command == "task" and args.action == "tree":
        only = fetch_task(client, args.ref) if args.ref else None
        out = client.call("GET", "/v1/tasks/waits")
        if not args.json:
            say(brain_format.tree(out["tasks"], only and only["id"])
                  or (f"{only['title']} waits for nothing, and nothing waits for it" if only
                      else "no task waits for another"))
    elif args.command == "task" and args.action == "ready":
        out = fetch_task(client, args.ref)
        if args.json:
            json.dump({key: out[key] for key in ("id", "number", "title", "may", "waits_for", "unread")}, sys.stdout, indent=2,
                      ensure_ascii=False)
            print()
        else:
            say(f"{out['title']} {brain_format.waits(out) or 'may start'}")
        sys.exit(0 if out["may"] == "go" or out["may"] == "prepare" and args.prepare else 3)
    elif args.command == "task":
        out = task_command(client, args)
        if args.action == "set" and args.delete and out["deleted_at"]:
            out["deleted"] = True
            if not args.json:
                say(f"deleted task:{out['number']}  {out['title']}")
        elif not args.json:
            say("\n".join(brain_format.task_line(t) + "".join(f"\n  clash on {c['field']}: was {c['was']!r}"
                                                               for c in t.get("clashes", ()))
                            for t in (out if isinstance(out, list) else [out])))
    elif args.command == "tasks":
        rows, more = tasks_listed(client, {"state": args.state, "tag": args.tag, "q": " ".join(args.query) or None},
                                  args.limit)
        out = {"tasks": rows}
        if not args.json:
            say(brain_format.tasks(rows))
        if more:
            print(f"There are more than these {len(rows)}: -n N lists N", file=sys.stderr)
    elif args.command == "agenda":
        project = not args.json if args.projections is None else args.projections
        out = client.call("GET", "/v1/agenda", {"from": args.start, "days": args.days, "tag": args.tag,
                                                "projections": "1" if project else None})
        if not args.json:
            say(brain_format.agenda(out))
    elif args.command == "changes":
        cursor = args.after
        while True:
            out = client.call("GET", "/v1/changes", {"after": cursor, "kind": args.kind, "limit": args.limit,
                                                     "wait": 50 if args.follow else args.wait or None})
            for change in out["changes"]:
                if args.json:
                    print(json.dumps(change, ensure_ascii=False, default=str), flush=True)
                elif "node" in change:
                    node = change["node"]
                    say(f"{change['cursor']} {change['op']:<9} {node['kind']:<9} "
                          f"{brain_format.record_ref(node)} {node['title'] or '(untitled)'}", flush=True)
                else:
                    edge = change["edge"]
                    say(f"{change['cursor']} {change['op']:<9} edge      {brain_format.short_id(edge['src'])} "
                          f"{edge['type']} {brain_format.short_id(edge['dst'])}", flush=True)
            cursor = out["cursor"]
            if not args.follow:
                print(f"cursor {cursor}", file=sys.stderr)
                return
    elif args.command == "catchup":
        out = catchup_command(client, args)
    elif args.command == "artifact":
        out = tell_artifact(client, args)
    elif args.command == "artifacts":
        out = artifacts_command(client, args)
    elif args.command == "export":
        if args.format == "bib":
            # The change feed is never pruned, so from the start it holds every reference, each as
            # it is now. Pruning it would silently drop old references from the file.
            references, cursor = {}, "0"
            while True:
                page = client.call("GET", "/v1/changes", {"after": cursor, "kind": "reference", "limit": 200})
                for change in page["changes"]:
                    references[change["node"]["id"]] = change["node"]
                if not page["changes"]:
                    break
                cursor = page["cursor"]
            text = brain_bib.export([n for n in references.values() if not n["deleted_at"]])
        else:
            tasks = []
            while True:
                page = client.call("GET", "/v1/tasks", {"state": args.state, "tag": args.tag, "limit": 200,
                                                        "offset": len(tasks)})["tasks"]
                tasks += page
                if len(page) < 200:
                    break
            tasks.sort(key=lambda t: brain_format.task_order(t))
            text = brain_org.export(tasks, datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if args.output:
            target = Path(args.output)
            partial = target.with_name(f".{target.name}.partial")
            try:
                partial.write_text(text)
                partial.replace(target)
            except OSError as error:
                sys.exit(f"brain: cannot write {target}: {error.strerror}")
        else:
            print(text)
        return
    elif args.command == "import-nodes":
        try:
            export = json.loads(args.export.read_text())
        except (OSError, ValueError) as error:
            sys.exit(f"brain: cannot read the export {args.export}: {error}")
        if brain_nodes_import.run(client, BrainError, export, args.tags, args.apply, args.rate_kib * 1024,
                                  args.flashcards, source_host=args.source_host):
            sys.exit(1)
        return
    elif args.command == "zotero-connector":
        brain_zotero.run(client, BrainError, args.listen, args.port, args.tags)
        return
    elif args.command == "import-tasks":
        report = brain_task_import.run(client, BrainError, args.sources, args.apply, args.report)
        print(brain_task_import.summary(report, args.apply))
        if report["invalid"]:
            sys.exit(1)
        return

    if args.json:
        json.dump(out, sys.stdout, indent=2, ensure_ascii=False, default=str)
        print()


if __name__ == "__main__":
    main()
