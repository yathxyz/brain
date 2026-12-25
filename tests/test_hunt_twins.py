"""A client that is not cleared for hidden records cannot tell a brain that
holds some from one that holds none (docs/API.md §2): two databases with the
same visible records, one with hidden ones among them, answer every request
of such a client alike. twins.py says how the two are kept comparable, what
is left out, and why.

TWINS_SEEDS=1000:1200 runs those seeds, each longer, instead of the few of the suite;
TWINS_OUT=DIR keeps a file for each difference and the count of requests.
"""

import json
import os
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest

import brain_meaning
import brain_server
import brain_tasks
from conftest import serving
from test_meaning import FakeModel, serving_socket
from twins import START, Run, Step, Twins, Unfair

SEEDS = os.environ.get("TWINS_SEEDS")
OUT = os.environ.get("TWINS_OUT")


@pytest.fixture(scope="module")
def twins(cluster, service_config):
    socket = str(cluster["root"] / "twins-model.sock")
    kept = dict(brain_server.LISTEN_DATABASE), brain_meaning.FLOOR, brain_server.PAGE_KEY, brain_tasks.utcnow
    brain_meaning.FLOOR, brain_server.PAGE_KEY = 0.3, b"the twins' key.."
    pair = Twins(cluster, service_config, socket)
    brain_tasks.utcnow = lambda: pair.clock
    try:
        with FakeModel(socket) as fake, serving_socket(fake), \
                brain_server.make_server(pair.configs["a"]) as one, serving(one), \
                brain_server.make_server(pair.configs["b"]) as two, serving(two):
            pair.served = {"a": one.server_address[1], "b": two.server_address[1]}
            yield pair
    finally:
        for admin in pair.admins.values():
            admin.close()
        brain_server.MEANING.clear()
        brain_server.LISTEN_DATABASE.clear()
        listening, brain_meaning.FLOOR, brain_server.PAGE_KEY, brain_tasks.utcnow = kept
        brain_server.LISTEN_DATABASE.update(listening)


def test_hidden_records_change_no_answer(twins):
    asked, statuses, found, unfair = Counter(), Counter(), {}, []
    seeds, size = range(3), (40, 60)
    if SEEDS:
        seeds, size = range(*map(int, SEEDS.split(":"))), (70, 220)
    for seed in seeds:
        run = Run(twins, seed)
        try:
            run.run(*size)
        except Unfair as error:
            unfair.append((seed, str(error)))
        asked.update(run.asked)
        statuses.update(run.statuses)
        for difference in run.found:
            if difference.what not in found:
                print(f"seed {seed}, hidden by {run.veil}, not yet shrunk: {difference.script()}", flush=True)
                found[difference.what] = (f"seed {seed}, hidden by {run.veil}: "
                                          + twins.shrink(difference, run.veil).script())
        if OUT:
            keep = Path(OUT)
            keep.mkdir(parents=True, exist_ok=True)
            (keep / "found.txt").write_text("\n\n".join(found.values()))
            (keep / "asked.json").write_text(json.dumps({
                "seeds": seed + 1 - seeds[0], "requests": sum(asked.values()), "by route": asked, "unfair": unfair,
                "answers": sorted([*key, n] for key, n in statuses.items())}, indent=1))
    assert not found, "\n\n" + "\n\n".join(found.values())
    assert len(unfair) <= len(seeds) // 5, unfair  # The generator's own fault, not brain's.


def play(twins, *asked):
    """Play (side, token, method, path, body) one after another, "own" hiding; the last difference."""
    twins.fresh()
    for n, (side, token, method, path, body) in enumerate(asked, 1):
        step = Step(n, (START + timedelta(hours=n)).isoformat(), side, token, method, path, body)
        answer, difference = twins.play(step, ["own"])
        if n < len(asked):
            assert answer[0] == 200 and difference is None, (step.script(), answer, difference)
    return difference


# Found by the random runs: with nothing said about equal times, records
# written at one moment come in the order they lie on the disk, and that
# follows from what lies between them. Six records, hidden ones before each
# but the first, and one retag that gives the six the same time.
def written_together(kind, hidden):
    asked = []
    for word in ("axon", "bread", "tunnel", "lantern", "bicycle", "harbour"):
        if word != "axon":
            asked += [("a", "owner", "POST", "/v1/nodes",
                       {"kind": "note", "title": "Zebra", "body": "zebra " * 166, "tags": ["own"]})] * hidden
        asked.append(("both", "laptop", "POST", "/v1/nodes", {"kind": "memory", "title": f"axon {word}", "force": True})
                     if kind == "memory" else
                     ("both", "laptop", "POST", "/v1/tasks", {"title": "axon", "body": word, "due": "2026-12-03"}))
    return [*asked, ("both", "laptop", "POST", "/v1/tag", {"query": "axon", "add": ["home"]})]


@pytest.mark.parametrize("kind, hidden, path", (
    ("memory", 2, "/v1/recent"), ("memory", 2, "/v1/wake"), ("memory", 2, "/v1/wake?lines=3"), ("task", 3, "/v1/agenda")))
def test_records_written_together_come_in_one_order(twins, kind, hidden, path):
    assert play(twins, *written_together(kind, hidden), ("both", "chatbots", "GET", path, None)) is None


def test_changes_made_together_come_in_one_order(twins):
    again = "both", "laptop", "POST", "/v1/tag", {"query": "axon", "remove": ["home"]}
    assert play(twins, *written_together("memory", 2), again) is None


@pytest.mark.xfail(strict=True, reason="known, and the owner's to decide: an identifier in use is refused,"
                                       " whoever may see its record")
def test_an_identifier_of_a_hidden_record(twins):
    note = {"kind": "note", "title": "Axon", "identifiers": ["doi:10.1/zebra"]}
    assert play(twins, ("a", "owner", "POST", "/v1/nodes", {**note, "tags": ["own"]}),
                ("both", "chatbots", "POST", "/v1/nodes", note)) is None
