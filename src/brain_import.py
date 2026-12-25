"""brain import: coding sessions from the harnesses' own logs into brain, as
`session` nodes containing `message` nodes.

What is kept: the owner's messages, the agent's replies, and one line per tool
call ("Bash: build the server"). What is not: tool output, thinking, sub-agent
sidechains, compaction summaries, and what the harness injects into the
conversation (hook output such as brain's own snapshot, system reminders,
environment context). Secrets are redacted before anything is sent.

Sessions are filed under the repository they ran in (props.project) and
carry the tags the command is given; a session brain already holds keeps
its own, and its new messages carry them too. A state file remembers each
log's size and modification time, so a run only reads logs that changed;
the service skips messages it already holds, so re-reading a log is
harmless.
"""

import json
import os
import re
import socket
import sys
import time
from pathlib import Path

from brain_secrets import redact

HOME = Path.home()
LOGS = {
    "claude": (HOME / ".claude" / "projects", "*/*.jsonl"),
    "codex": (HOME / ".codex" / "sessions", "*/*/*/*.jsonl"),
    "omp": (HOME / ".omp" / "agent" / "sessions", "*/*.jsonl"),
}
# Text the harness wrote into the user's turn: tagged wrappers (<system-reminder>,
# <task-notification>, <environment_context>, ...), image notes, instructions files.
# HTML's own tags are the owner's; so is what follows a pasted picture's mark.
HTML = ("a|abbr|article|aside|audio|b|blockquote|body|br|button|canvas|caption|center|cite|code|col|colgroup|dd|del"
        "|details|dialog|div|dl|dt|em|embed|fieldset|figcaption|figure|font|footer|form|h[1-6]|head|header|hr|html|i"
        "|iframe|img|input|ins|kbd|label|legend|li|link|main|mark|meta|nav|noscript|ol|option|p|picture|pre|progress|q|s"
        "|samp|script|section|select|small|span|strong|style|sub|sup|svg|table|tbody|td|textarea|tfoot|th|thead|title|tr"
        "|u|ul|var|video")
INJECTED = re.compile(rf"\s*(<(?!(?:{HTML})[\s>/])[a-z][\w-]*[\s>/]|(?:\[Image #\d+\]\s*)+\Z"
                      r"|\[Image(?! #\d+\])[ #:]|# AGENTS\.md instructions|Caveat: The messages below)")
# A slash command: its name and the words the owner gave it.
COMMAND = re.compile(r"\s*<command-(?:name|message)>")
# Private-use characters: the icons omp puts in its titles.
ICONS = re.compile("[-\U000f0000-\U000ffffd\U00100000-\U0010fffd]")
BODY_CHARS = 100_000
TOOLS_BYTES = 1_500_000  # of one message of tool calls; the service takes 2 MiB a request
BATCH_BYTES = 512 * 1024
BATCH_MESSAGES = 200  # each request holds the change lock until it ends


def clean(text):
    """Redacted, and without what PostgreSQL text cannot hold: NUL bytes and halves of a character."""
    return redact(text.replace("\x00", "").encode("utf-16", "surrogatepass").decode("utf-16", "replace"))


def command_words(text):
    """What the owner typed for a slash command; None for one without words of his own."""
    name = re.search(r"<command-name>(.*?)</command-name>", text, re.DOTALL)
    words = re.search(r"<command-args>(.*)</command-args>", text, re.DOTALL)
    return f"{name[1].strip()} {words[1].strip()}" if name and words and words[1].strip() else None


class Session:
    def __init__(self, harness, sid, sent_to=()):
        self.harness = harness
        self.id = sid
        self.title = None
        self.cwd = None
        self.started = None
        self.messages = []
        self.tools = None
        self.tools_bytes = 0
        self.last_tool = None  # the call that ends the log, if one does
        self.sent_to = frozenset(sent_to)  # each call that ended it at an import: a message brain may hold ends there
        self.ids = {}

    def new_id(self, mid, content):
        """MID, or None for a record the log holds twice; another record under the same id gets one of its own."""
        number = 1
        while (held := self.ids.setdefault(mid if number == 1 else f"{mid}~{number}", content)) is not content:
            if held == content:
                return None
            number += 1
        return mid if number == 1 else f"{mid}~{number}"

    def say(self, mid, role, when, text):
        text = text.strip()
        if role == "user" and COMMAND.match(text):
            text = command_words(text)
        if not text or (role == "user" and INJECTED.match(text)):
            return
        mid = self.new_id(mid, (role, text))
        if mid is None:
            return
        self.tools = self.last_tool = None
        text = clean(text)  # before the cut, which could leave part of a secret that no longer looks like one
        if len(text) > BODY_CHARS:
            text = text[:BODY_CHARS] + f"\n[... {len(text) - BODY_CHARS} more characters not imported]"
        self.messages.append({"id": mid, "role": role, "occurred_at": when, "body": text})

    def tool(self, mid, when, name, summary):
        """Consecutive tool calls become one message, a line each. A message brain holds never changes, so the
        calls made since the last import start a new one."""
        line = clean(" ".join(f"{name}: {summary}".split()))[:200]
        mid = self.new_id(mid, ("tools", line))
        if mid is None:
            return
        size = len(json.dumps(line, ensure_ascii=False).encode())
        if self.tools is None or self.last_tool in self.sent_to or self.tools_bytes + size > TOOLS_BYTES:
            self.tools_bytes = 0
            self.tools = {"id": mid, "role": "tools", "occurred_at": when, "body": ""}
            self.messages.append(self.tools)
        self.tools_bytes += size
        self.tools["body"] = (self.tools["body"] + "\n" + line).strip()
        self.last_tool = mid

    def body(self):
        """What the service is sent, but for the messages."""
        project = project_of(self.cwd)
        title = self.title or next((m["body"] for m in self.messages if m["role"] == "user"), None)
        if title:
            title = clean(" ".join(ICONS.sub("", title).split()))[:200] or None
        props = {"host": socket.gethostname(), "project": project, "cwd": self.cwd}
        return {
            "harness": self.harness,
            "id": self.id,
            "title": title,
            "occurred_at": self.started,
            "props": {k: v for k, v in props.items() if v},
        }


def project_of(cwd):
    """The repository a directory is in, named as brain names projects."""
    if not cwd:
        return None
    path = Path(cwd)
    top = next((p for p in (path, *path.parents) if (p / ".git").exists()), path)
    try:  # a linked worktree is its repository, as for `brain remember`
        pointer = (top / ".git").read_text(errors="replace") if (top / ".git").is_file() else ""
        shared = re.fullmatch(r"gitdir: (.+?)/?\.git/worktrees/[^/]+\s*", pointer)
        top = Path(os.path.normpath(top / shared[1])) if shared else top
    except OSError:  # gone since, or not to be read
        pass
    return re.sub(r"[^a-z0-9_-]+", "-", top.name.lower()).strip("-") or None


def records(path):
    """A log's JSON lines; a line still being written is skipped until next time."""
    with path.open(errors="replace") as log:
        for number, line in enumerate(log):
            try:
                record = json.loads(line)
            except ValueError:
                if line.endswith("\n") and line.strip():
                    print(f"brain import: {path}: line {number + 1} is not JSON and is left out", file=sys.stderr)
                continue
            if isinstance(record, dict):
                yield number, record


def summary(arguments):
    """The part of a tool call's arguments that says what it did."""
    if isinstance(arguments, str):
        files = re.findall(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", arguments, re.MULTILINE)
        if files:
            return ", ".join(files)
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return arguments.splitlines()[0] if arguments.strip() else ""
    if not isinstance(arguments, dict):
        return ""
    for key in ("description", "intent", "i", "file_path", "path", "pattern", "query", "url",
                "cmd", "command", "prompt"):
        value = arguments.get(key)
        if isinstance(value, list):
            value = " ".join(map(str, value))
        if isinstance(value, str) and value.strip():
            return value.strip().splitlines()[0]
    return ""


def claude(path, sent_to=()):
    session = Session("claude", path.stem, sent_to)
    for _, record in records(path):
        kind = record.get("type")
        if kind == "ai-title":
            session.title = record.get("aiTitle") or session.title
            continue
        if kind not in ("user", "assistant") or record.get("isSidechain") or record.get("isMeta") \
                or record.get("isCompactSummary"):
            continue
        session.cwd = session.cwd or record.get("cwd")
        session.started = session.started or record.get("timestamp")
        content = (record.get("message") or {}).get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            mid = f"{record.get('uuid')}:{index}"
            if block.get("type") == "text":
                session.say(mid, kind, record.get("timestamp"), block.get("text") or "")
            elif block.get("type") == "tool_use":
                session.tool(mid, record.get("timestamp"), block.get("name"), summary(block.get("input")))
    return session


def codex(path, sent_to=()):
    session = None
    for number, record in records(path):
        payload = record.get("payload") or {}
        when = record.get("timestamp")
        if record.get("type") == "session_meta":
            source = payload.get("source")
            if isinstance(source, dict) and "subagent" in source:
                return None
            if session is None:
                session = Session("codex", payload.get("id") or path.stem, sent_to)
                session.cwd = payload.get("cwd")
                session.started = payload.get("timestamp") or when
            continue
        if session is None or record.get("type") != "response_item":
            continue
        kind = payload.get("type")
        if kind == "message" and payload.get("role") in ("user", "assistant"):
            text = "\n".join(c.get("text") or "" for c in payload.get("content") or [] if isinstance(c, dict))
            session.say(f"l{number}", payload["role"], when, text)
        elif kind == "function_call":
            session.tool(f"l{number}", when, payload.get("name"), summary(payload.get("arguments")))
        elif kind == "custom_tool_call":
            session.tool(f"l{number}", when, payload.get("name"), summary(payload.get("input")))
    return session


def omp(path, sent_to=()):
    session, retitled = None, None
    for _, record in records(path):
        kind = record.get("type")
        if kind == "title":
            # Kept at the top of the log and rewritten as the session goes on.
            retitled = record.get("title") or retitled
        elif kind == "session":
            session = Session("omp", record.get("id") or path.stem, sent_to)
            session.cwd = record.get("cwd")
            session.started = record.get("timestamp")
            session.title = record.get("title")
        elif kind == "message" and session is not None:
            message = record.get("message") or {}
            role = message.get("role")
            if role not in ("user", "assistant"):
                continue
            content = message.get("content") or []
            for index, block in enumerate([{"type": "text", "text": content}] if isinstance(content, str) else content):
                if not isinstance(block, dict):
                    continue
                mid = f"{record.get('id')}:{index}"
                if block.get("type") == "text":
                    session.say(mid, role, record.get("timestamp"), block.get("text") or "")
                elif block.get("type") == "toolCall":
                    session.tool(mid, record.get("timestamp"), block.get("name"), summary(block.get("arguments")))
    if session is not None and retitled:
        session.title = retitled
    return session


PARSERS = {"claude": claude, "codex": codex, "omp": omp}


def batches(messages):
    """Messages in requests of at most BATCH_BYTES and BATCH_MESSAGES."""
    batch, size = [], 0
    for message in messages:
        length = len(json.dumps(message))
        if batch and (size + length > BATCH_BYTES or len(batch) == BATCH_MESSAGES):
            yield batch
            batch, size = [], 0
        batch.append(message)
        size += length
    yield batch


def run(client, error_type, harnesses, state_path, rate, dry_run, tags=()):
    """Import every changed log, each session and its messages under TAGS;
    returns how many sessions failed."""
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}

    def note(path, seen):
        state[str(path)] = seen
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, state_path)

    failed = 0
    totals = {"sessions": 0, "added": 0, "present": 0}
    for harness in harnesses:
        root, pattern = LOGS[harness]
        for path in sorted(root.glob(pattern)):
            held = state.get(str(path)) or []
            try:
                stat = path.stat()
                seen = [stat.st_size, stat.st_mtime_ns]
                if held[:2] == seen:
                    continue
                session = PARSERS[harness](path, held[2:])
            except Exception as error:  # gone, unreadable, or not as its harness writes them: the others still count
                failed += 1
                print(f"brain import: {path}: cannot be read: {type(error).__name__}: {error}", file=sys.stderr)
                continue
            boundaries = held[2:]
            if session and session.last_tool and session.last_tool not in boundaries:
                boundaries = [*boundaries, session.last_tool]
            seen += boundaries
            if session is None or not session.messages:
                state[str(path)] = seen
                continue
            body = session.body()
            if dry_run:
                print(f"{harness} {session.id} {len(session.messages):>4} messages  "
                      f"{body['title'] or ''}"[:160])
                continue
            if boundaries != held[2:]:
                # If the answer gets lost, the calls made until the next import must not join a message brain holds.
                note(path, [None, None, *boundaries])
            try:
                for messages in batches(session.messages):
                    request = {**body, "tags": list(tags), "messages": messages}
                    out = client.call("POST", "/v1/sessions", body=request)
                    if out.get("deleted"):
                        break
                    totals["added"] += out["added"]
                    totals["present"] += out["present"]
                    # Its writes reach the backup host through the replication Lemonguard
                    # waits on: keep a backfill from crowding it.
                    time.sleep(len(json.dumps(request)) / rate)
            except error_type as error:
                failed += 1
                print(f"brain import: {path}: {error}", file=sys.stderr)
                continue
            if out.get("deleted"):
                continue  # not noted as read: if the owner restores the session, the next import goes on with it
            totals["sessions"] += 1
            note(path, seen)
    if not dry_run:
        print(f"{totals['sessions']} sessions read: {totals['added']} messages added, "
              f"{totals['present']} already held" + (f"; {failed} failed" if failed else ""))
    return failed
