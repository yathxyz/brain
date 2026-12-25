"""Tasks that wait for other tasks (019-task-waits.sql): when one is free, who
may end a wait, what a reader is told, and what holds an agent."""

import json
import re

import brain_gate
import pytest
from test_cli import brain  # noqa: F401

SESSION = {"X-Brain-Session": "the-session-that-set-it"}


@pytest.fixture
def task(api):
    def make(title, token="agents", **fields):
        return api.ok("POST", "/v1/tasks", token=token, body={"title": title, **fields})
    return make


@pytest.fixture
def wait(api):
    def make(src, dst, token="agents", headers=None, **props):
        return api.ok("POST", "/v1/edges", token=token, headers=headers or {},
                      body={"src": src["id"], "type": "waits_for", "dst": dst["id"], "props": props})
    return make


def ask(api, method, path, **kwargs):
    response = api(method, path, **kwargs)
    return response.status, response.json()


def untriggered(cluster, sql):
    """Change what the triggers would not let a client change."""
    cluster["psql"](f"SET session_replication_role = replica; {sql}", db="brain")


def look(api, record, token="agents"):
    return api.ok("GET", f"/v1/nodes/{record['id']}", token=token)


def change(api, record, token="agents", **fields):
    return api.ok("PATCH", f"/v1/tasks/{record['id']}", token=token, body=fields)


def test_a_task_is_free_when_all_it_waits_for_is_done(api, task, wait):
    engine, art, game = task("Engine"), task("Art"), task("Game")
    wait(game, engine, why="the game is drawn by it")
    wait(game, art)
    held = look(api, game)
    assert held["may"] == "wait"
    assert [(w["title"], w["why"], w["finished"]) for w in held["waits_for"]] == [
        ("Engine", "the game is drawn by it", False), ("Art", None, False)]
    assert "freed" not in change(api, engine, state="done")
    assert look(api, game)["may"] == "wait"
    assert [t["title"] for t in change(api, art, state="done")["freed"]] == ["Game"]
    assert look(api, game)["may"] == "go"
    # Computed when asked: what is reopened blocks again.
    change(api, engine, state="todo")
    assert look(api, game)["may"] == "wait"


@pytest.mark.parametrize("gone", [{"state": "cancelled"}, {"deleted": True}])
def test_what_will_never_be_done_keeps_blocking(api, task, wait, gone):
    engine, game = task("Engine"), task("Game")
    wait(game, engine)
    change(api, engine, **gone)
    assert look(api, game)["may"] == "wait"
    answer = api.ok("POST", "/mcp", token="agents", body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "brain_show", "arguments": {"id": game["id"]}}})
    assert "waits for Engine (" in answer["result"]["content"][0]["text"]


def test_a_repeating_task_counts_from_when_the_wait_was_set(api, cluster, task, wait):
    backup, move = task("Backup", due="2026-12-01", recur="+1w"), task("Move house")
    change(api, backup, state="done")
    # Stamps have whole seconds: make the first clearly older than the second.
    untriggered(cluster, "UPDATE node SET props = props || '{\"last_done\": \"2026-12-01T10:00:00Z\"}'"
                f" WHERE id = '{backup['id']}'")
    wait(move, backup)
    assert look(api, move)["may"] == "wait"
    assert [t["title"] for t in change(api, backup, state="done")["freed"]] == ["Move house"]
    assert look(api, move)["may"] == "go"


def test_a_completion_before_the_wait_does_not_count(api, task):
    """Not even in the same transaction."""
    backup = task("Backup first", due="2026-12-01", recur="+1w", client_id="backup-first")
    move = task("Move after")
    change(api, backup, state="done")
    edge = {"src": move["id"], "type": "waits_for", "dst": backup["id"]}
    api.ok("POST", "/v1/edges", token="agents", body=edge)
    assert look(api, move)["may"] == "wait"
    # The end of a series that was cancelled frees nobody.
    last = task("Last lesson", scheduled="2026-12-01", recur="dates:2026-12-01")
    api.ok("POST", "/v1/edges", token="agents", body={**edge, "dst": last["id"]})
    change(api, last, state="cancelled")
    assert [w["finished"] for w in look(api, move)["waits_for"]] == [False, False]


def test_many_ways_to_the_same_task_are_checked_quickly(api, task, wait):
    layers = [[task(f"L{i}{side}") for side in "ab"] for i in range(16)]
    for upper, lower in zip(layers, layers[1:]):
        for src in upper:
            for dst in lower:
                wait(src, dst)
    wait(task("Above all"), layers[0][0])
    assert ask(api, "POST", "/v1/edges", token="agents", body={
        "src": layers[-1][0]["id"], "type": "waits_for", "dst": layers[0][0]["id"]})[0] == 409


def test_a_circle_is_refused_and_named(api, task, wait):
    a, b, c = task("A"), task("B"), task("C")
    wait(a, b)
    wait(b, c)
    for src, dst, path in ((c, a, "C waits for A waits for B waits for C"), (a, a, "A waits for A")):
        status, answer = ask(api, "POST", "/v1/edges", token="agents",
                             body={"src": src["id"], "type": "waits_for", "dst": dst["id"]})
        assert status == 409 and answer["error"].endswith(path)
    wait(a, c)  # two ways to the same task are no circle


@pytest.mark.parametrize("body, said", [
    ({"props": {"until": "x"}}, "unknown waits_for props"), ({"props": {"last_done": "x"}}, "unknown waits_for props"), ({"props": {"prepare": "yes"}}, "true or false"),
    ({"key": "k"}, "takes no key"), ({"props": {"why": "a\nb"}}, "one line")])
def test_a_wait_is_well_formed(api, task, body, said):
    a, b = task("A"), task("B")
    status, answer = ask(api, "POST", "/v1/edges", token="agents",
                         body={"src": a["id"], "type": "waits_for", "dst": b["id"], **body})
    assert status == 400 and said in answer["error"]


def test_only_tasks_wait(api, task):
    note = api.ok("POST", "/v1/nodes", token="agents", body={"kind": "note", "title": "N"})
    status, answer = ask(api, "POST", "/v1/edges", token="agents",
                         body={"src": task("A")["id"], "type": "waits_for", "dst": note["id"]})
    assert status == 400 and "a task to a task" in answer["error"]


def test_a_blocked_task_is_not_next(api, task, wait):
    engine, game = task("Engine"), task("Game", state="next")
    wait(game, engine)
    change(api, game, priority="A")  # it was next already: other changes go through
    change(api, game, state="todo")
    status, answer = ask(api, "PATCH", f"/v1/tasks/{game['id']}", token="agents", body={"state": "next"})
    assert status == 409 and "Game waits for Engine" in answer["error"]
    assert answer["waits_for"][0]["title"] == "Engine"
    status, _ = ask(api, "POST", "/v1/tasks", token="agents", body={
        "title": "Level", "state": "next", "links": [{"type": "waits_for", "to": engine["id"]}]})
    assert status == 409
    change(api, engine, state="done")
    assert change(api, game, state="next")["props"]["state"] == "next"


def test_the_agenda_keeps_what_waits_apart(api, task, wait):
    engine, game = task("Engine of the agenda"), task("Game of the agenda", state="next")
    wait(game, engine)
    agenda = api.ok("GET", "/v1/agenda", token="agents")
    assert game["id"] in [t["id"] for t in agenda["waiting"]]
    assert game["id"] not in [t["id"] for t in agenda["next"]]
    change(api, game, due="2999-01-01")  # a date that far off does not show it either
    assert game["id"] in [t["id"] for t in api.ok("GET", "/v1/agenda", token="agents")["waiting"]]
    change(api, game, due=None)
    change(api, engine, state="done")
    assert game["id"] in [t["id"] for t in api.ok("GET", "/v1/agenda", token="agents")["next"]]


def test_ending_a_wait_takes_the_owner(api, task, wait):
    engine, game = task("Engine"), task("Game")
    edge = wait(game, engine, headers=SESSION)["id"]
    status, answer = ask(api, "POST", f"/v1/edges/{edge}/retract", token="agents", headers={"X-Brain-Session": "another"})
    assert status == 403 and "only the owner ends a wait" in answer["error"]
    api.ok("POST", f"/v1/edges/{edge}/retract", token="owner")
    assert look(api, game)["may"] == "go"


def test_the_session_that_set_a_wait_may_take_it_back_for_ten_minutes(api, cluster, task, wait):
    engine, game = task("Engine"), task("Game")
    api.ok("POST", f"/v1/edges/{wait(game, engine, headers=SESSION)['id']}/retract", token="agents", headers=SESSION)
    late = wait(game, engine, headers=SESSION)["id"]
    untriggered(cluster, f"UPDATE edge SET created_at = now() - interval '11 minutes' WHERE id = '{late}'")
    assert ask(api, "POST", f"/v1/edges/{late}/retract", token="agents", headers=SESSION)[0] == 403
    # No session given is no session shared.
    nameless = wait(task("Other game"), engine)["id"]
    assert ask(api, "POST", f"/v1/edges/{nameless}/retract", token="agents")[0] == 403


def test_the_owner_lets_a_task_go_ahead_and_the_wait_stays(api, task, wait):
    engine, game = task("Engine"), task("Game")
    first = wait(game, engine)["id"]
    leave = {"src": game["id"], "type": "goes_ahead_of", "dst": engine["id"], "props": {"why": "the first scene"}}
    status, answer = ask(api, "POST", "/v1/edges", token="agents", body=leave)
    assert status == 403 and "only the owner" in answer["error"]
    assert ask(api, "POST", "/v1/edges", token="owner", body={**leave, "trust": "agent"})[0] == 403
    assert ask(api, "POST", "/v1/edges", token="owner", body={**leave, "props": {}})[0] == 400
    edge = api.ok("POST", "/v1/edges", token="owner", body=leave)["id"]
    free = look(api, game)
    assert free["may"] == "go" and free["waits_for"][0]["ahead"] == "the first scene"
    api.ok("POST", f"/v1/edges/{edge}/retract", token="owner")
    assert look(api, game)["may"] == "wait"
    # Leave is for the wait it was given for, not for one set later.
    api.ok("POST", "/v1/edges", token="owner", body=leave)
    api.ok("POST", f"/v1/edges/{first}/retract", token="owner")
    assert ask(api, "POST", "/v1/edges", token="owner", body=leave)[0] == 400
    wait(game, engine)
    assert look(api, game)["may"] == "wait"
    api.ok("POST", "/v1/edges", token="owner", body=leave)
    assert look(api, game)["may"] == "go"


def test_no_reader_is_told_of_a_wait_for_a_task_hidden_from_them(api, task, wait):
    """Whoever sees the waiting task sees what it waits for: a wait that would
    break this is refused, and so is a change of tags that would."""
    hidden, shown = task("Hidden engine", tags=["prv"]), task("Shown game")
    status, answer = ask(api, "POST", "/v1/edges", token="agents",
                         body={"src": shown["id"], "type": "waits_for", "dst": hidden["id"]})
    assert status == 400 and "Hidden engine" not in answer["error"]
    # A reader without the clearance learns nothing from trying.
    status, answer = ask(api, "POST", "/v1/edges", token="chatbots",
                         body={"src": shown["id"], "type": "waits_for", "dst": hidden["id"]})
    nowhere = ask(api, "POST", "/v1/edges", token="chatbots", body={
        "src": shown["id"], "type": "waits_for", "dst": "01890000-0000-7000-8000-000000000000"})
    assert (status, answer) == nowhere
    # Both hidden: the wait holds, and one who sees neither is told of neither.
    game = task("Hidden game", tags=["prv"])
    wait(game, hidden)
    assert look(api, game)["may"] == "wait"
    everything = json.dumps([api.ok("GET", path, token="chatbots") for path in (
        "/v1/tasks/waits", "/v1/agenda", "/v1/tasks?limit=200")])
    assert "Hidden" not in everything and hidden["number"] not in everything
    assert ask(api, "PATCH", f"/v1/nodes/{game['id']}", token="owner", body={"remove_tags": ["prv"]})[0] == 400
    # A public one that others wait for is hidden after them, not before.
    engine, level = task("Engine"), task("Level")
    wait(level, engine)
    assert ask(api, "PATCH", f"/v1/tasks/{engine['id']}", token="agents", body={"add_tags": ["prv"]})[0] == 400
    change(api, level, add_tags=["prv"])
    change(api, engine, add_tags=["prv"])
    assert look(api, level)["may"] == "wait"


def test_the_command_line_sets_shows_and_ends_waits(api, brain, task):  # noqa: F811
    engine, game, level = (f"task:{task(title, tags=['cli'])['number']}" for title in
                           ("CLI engine", "CLI game", "CLI level"))
    assert "waits for CLI engine: version 3" in brain(
        "task", "wait", game, "--for", engine, "--until", "version 3", "--why", "it draws", token="agents").stdout
    brain("task", "wait", level, "--for", game, "--may-prepare", token="agents")
    ready = brain("task", "ready", game, token="agents", check=False)
    assert (ready.returncode, ready.stdout) == (3, "CLI game waits for CLI engine: version 3\n")
    assert brain("task", "ready", level, token="agents", check=False).returncode == 3
    assert brain("task", "ready", level, "--prepare", token="agents").returncode == 0
    assert brain("task", "ready", "task:20200101-000000", token="agents", check=False).returncode == 1
    tree = brain("task", "tree", game, token="agents").stdout.splitlines()
    assert [re.split(r"task:\S+  ", line)[1] for line in tree] == [
        "CLI engine: version 3  todo", "CLI game  waits", "CLI level  may prepare, not build"]
    assert tree[1].startswith("└─ task:") and tree[2].startswith("   └─ task:")
    assert "waits for nothing" in brain("task", "tree", engine, token="agents").stdout

    refused = brain("task", "go-ahead", game, "--why", "now", token="agents", check=False)
    assert refused.returncode == 1 and "only the owner" in refused.stderr
    brain("task", "go-ahead", game, "--why", "the first scene")
    assert brain("task", "ready", game, token="agents").stdout == "CLI game may start\n"
    assert "CLI game  goes ahead: the first scene" in brain("task", "tree", game).stdout
    brain("task", "unwait", level, "--for", game)
    assert brain("task", "ready", level, token="agents").returncode == 0
    milestone = json.loads(brain("--json", "task", "ready", game).stdout)["waits_for"][0]
    assert (milestone["title"], milestone["part_of"]) == ("version 3", "CLI engine")

    batch = brain("task", "batch", input=f"wait {level} --for {game}\n", check=False)
    assert batch.returncode == 1 and "a batch takes add, set and done, not wait" in batch.stderr


def test_done_says_what_is_now_free(api, brain, task, wait):  # noqa: F811
    engine, game = task("Engine to finish"), task("Game to free")
    wait(game, engine)
    assert f"now free: task:{game['number']}  Game to free" in brain("task", "done", engine["number"]).stdout


def test_the_gate_answers_claude_code(api, brain, task, wait, monkeypatch):  # noqa: F811
    engine, game = task("Engine"), task("Game", identifiers=[{"scheme": "project", "value": "game"}])
    call = json.dumps({"tool_name": "Write", "tool_input": {"file_path": "/x/a.py"}})
    monkeypatch.delenv("BRAIN_TASK", raising=False)
    assert brain("task", "gate", input=call, token="agents").stdout == ""  # no task named
    monkeypatch.setenv("BRAIN_TASK", "project:game")
    assert brain("task", "gate", input=call, token="agents").stdout == ""
    wait(game, engine)
    answer = json.loads(brain("task", "gate", input=call, token="agents").stdout)["hookSpecificOutput"]
    assert answer["permissionDecision"] == "deny" and "Game waits for Engine." in answer["permissionDecisionReason"]
    monkeypatch.setenv("BRAIN_TASK", "project:unknown")
    assert brain("task", "gate", input=call, token="agents").stdout == ""
    monkeypatch.setenv("BRAIN_TASK", "not a reference")
    assert "nothing is held" in json.loads(brain("task", "gate", input=call, token="agents").stdout)["systemMessage"]


HELD = {"may": "wait", "title": "Game", "number": "20260101-000000", "id": "x", "waits_for": [
    {"title": "Engine", "part_of": None, "deleted_at": None, "state": "todo", "finished": False, "ahead": None,
     "prepare": False}]}
PREPARING = {**HELD, "may": "prepare", "waits_for": [{**HELD["waits_for"][0], "prepare": True}]}


@pytest.mark.parametrize("task, tool, given, free", [
    (HELD, "Read", {"file_path": "/x/a.py"}, True),
    (HELD, "Edit", {"file_path": "/x/docs/a.md"}, False),
    (HELD, "Agent", {"prompt": "x"}, False),
    (HELD, "Bash", {"command": "make"}, False),
    (HELD, "Bash", {"command": "brain task ready project:game"}, True),
    (HELD, "Bash", {"command": "git commit -m 'Save it; then stop\n\nSigned'"}, True),
    (HELD, "Bash", {"command": "git push"}, False),
    (HELD, "Bash", {"command": "git"}, False),
    (HELD, "Bash", {"command": "brain show x; make"}, False),
    (HELD, "Bash", {"command": "brain show x\nmake"}, False),
    (HELD, "Bash", {"command": "brain show x # y\nmake"}, False),
    (HELD, "Bash", {"command": "brain show \"$(make)\""}, False),
    (HELD, "Bash", {"command": "brain show x > a.py"}, False),
    (HELD, "Bash", {"command": "brain show 'x"}, False),
    (PREPARING, "Bash", {"command": "make"}, True),
    (PREPARING, "Agent", {"prompt": "x"}, True),
    (PREPARING, "Write", {"file_path": "/x/design.md"}, True),
    (PREPARING, "Write", {"file_path": "/x/docs/drawing.html"}, True),
    (PREPARING, "Write", {"file_path": "/x/docs/../a.html"}, False),
    (PREPARING, "Write", {"file_path": "/x/docs/a.py"}, False),
    (PREPARING, "NotebookEdit", {"notebook_path": "/x/a.ipynb"}, False),
    ({**HELD, "may": "go"}, "Write", {"file_path": "/x/a.py"}, True),
])
def test_what_a_waiting_agent_may_do(task, tool, given, free):
    assert (brain_gate.refusal(task, tool, given) is None) == free


@pytest.mark.parametrize("first_waits", [True, False])
def test_both_ends_of_a_wait_are_retagged_at_once(api, task, wait, first_waits):
    """One end is written before the other, and the rule on hidden blockers counts only when both are."""
    word = f"gherkin{first_waits}"
    ends = [task(f"{word} {n}", token="owner") for n in (1, 2)]
    wait(*(ends if first_waits else ends[::-1]), token="owner")
    for change in ({"add": ["own"]}, {"remove": ["own"]}):
        for dry in (True, False):
            out = api.ok("POST", "/v1/tag", body={"query": word, "dry_run": dry, **change})
            assert out["changed"] == 2
    blocker = ends[1] if first_waits else ends[0]
    for dry in (True, False):
        refused = api("POST", "/v1/tag", body={"query": f"task:{blocker['number']}", "add": ["own"], "dry_run": dry})
        assert refused.status == 400 and "hidden from some" in refused.json()["error"]
