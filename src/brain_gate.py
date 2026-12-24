"""What an agent working on a task may do while the task waits for another:
`brain task gate`, a PreToolUse hook of Claude Code, asks refusal() before
every tool call. It guards against slips, not against an agent set on
getting round it: reading is always free, and a shell command is judged by
its words alone.
"""

import os
import shlex
import tempfile
from pathlib import Path

import brain_format

EDITS = ("Edit", "Write", "NotebookEdit")
HELPERS = ("Agent", "Task", "Workflow")
DOCUMENTS = (".md", ".org", ".txt")
DRAWINGS = (".html", ".svg")
GIT_READS_AND_SAVES = ("status", "log", "diff", "show", "add", "commit")


def is_document(path):
    path = Path(os.path.normpath(path))
    return path.suffix in DOCUMENTS or path.suffix in DRAWINGS and (
        "docs" in path.parts or path.is_relative_to(tempfile.gettempdir()))


def only_records(command):
    """Whether a shell command is one brain or git command that builds nothing."""
    if "$" in command or "`" in command:
        return False
    words = shlex.shlex(command.strip(), posix=True, punctuation_chars=";&|<>()\n")
    words.whitespace, words.commenters, words.whitespace_split = " \t", "", True
    try:
        words = list(words)
    except ValueError:
        return False
    if any(word and not word.strip(";&|<>()\n") for word in words):
        return False
    return words[:1] == ["brain"] or words[:1] == ["git"] and words[1:2] and words[1] in GIT_READS_AND_SAVES


def refusal(task, tool, given):
    """Why this tool call must wait, or None when it may go on. TASK is the
    record of the task the session works on, GIVEN the tool's input."""
    if task["may"] == "go":
        return None
    if task["may"] == "prepare":
        path = given.get("file_path") or given.get("notebook_path") or ""
        if tool not in EDITS or is_document(path):
            return None
        rest = "Until then read, research and write documents, but change no code."
    else:
        if tool not in (*EDITS, *HELPERS, "Bash") or tool == "Bash" and only_records(given.get("command") or ""):
            return None
        rest = ("Until then you can read, answer messages, use brain, and commit what you have; do not get round this."
                " Say that you are blocked and stop.")
    return (f"{task['title']} {brain_format.waits(task)}. {rest} Only the owner can let it go ahead"
            f" (brain --owner task go-ahead {brain_format.record_ref(task)} --why ...).")
