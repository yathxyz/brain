"""Search quality with the real model, through the service: by words, by
meaning and by both. Not part of the suite, as it needs the model:
nix build .#meaning-check -L, or with a llama-server of nix/model.nix running,

    BRAIN_MODEL_SOCKET=PATH python -m pytest -s tests/meaning/measure.py

store.json is what search is judged by: a store of some size and questions as
people and agents type them. Choose settings by its part `tune`, which is what
is printed; BRAIN_MEASURE=kept prints the part kept back, to judge a final
choice by and nothing else. set.json is smaller and older: queries that share
no word with their record, and pairs of records for `like`.
"""

import json
import os
import random
import statistics
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest

import brain_meaning
import brain_server
from conftest import client, serving

HERE = Path(__file__).parent
SET = json.loads((HERE / "set.json").read_text())
STORE = json.loads((HERE / "store.json").read_text())
WAYS = ("words", "meaning", "both")


class Filled:
    """A service on a database of its own that holds RECORDS, all of them embedded."""

    def __init__(self, api, config, records):
        self.api, self.ids = api, {}
        for key, record in records.items():
            self.ids[key] = self.add(record)
        self.names = {nid: key for key, nid in self.ids.items()}  # brain's own records of who writes have none
        worker = brain_server.meaning_worker(config)
        until = time.monotonic() + 120
        while True:
            try:
                began = time.monotonic()
                while worker.step():
                    pass
                break
            except brain_meaning.Unavailable:
                assert time.monotonic() < until, "the model does not come up"
                time.sleep(1)
        print(f"\n{len(self.ids)} records embedded in {time.monotonic() - began:.1f} s, rests included")

    def add(self, record):
        if record["kind"] == "journal":
            return self.api.ok("POST", "/v1/journal",
                               body={"date": record["title"], "body": record["body"], "tags": []})["id"]
        if record["kind"] == "flashcard":
            record = {**record, "props": record.get("props", {"front": record["title"], "back": record["body"]})}
        if record["kind"] == "memory":
            record = {**record, "force": True}  # an old state of a fact stands beside the new one
        return self.api.ok("POST", "/v1/nodes", body=record)["id"]

    def found(self, query, by):
        """The keys of the first ten records found, and the seconds it took."""
        began = time.monotonic()
        answer = self.api("GET", "/v1/search?" + urlencode({"q": query, "by": by, "limit": 10}))
        took = time.monotonic() - began
        if answer.status == 400:
            return [], took  # words that cannot be read as a query, or nothing in them to look for by meaning
        answer = answer.json()
        assert by == "words" or answer["meaning"] in ("used", "none")
        return [self.names.get(row["id"]) for row in answer["results"]], took


@pytest.fixture
def filled(cluster, service_config):
    def fill(name, records):
        cluster["psql"](f"CREATE DATABASE {name} OWNER brain")
        cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=name)
        config = {**service_config, "database": f"host={cluster['sockets']} dbname={name} user=brain",
                  "meaning": {"socket": os.environ["BRAIN_MODEL_SOCKET"]}}
        brain_server.migrate(config)
        server = brain_server.make_server(config)
        serve = serving(server)
        running.append((server, serve))
        return Filled(client(serve.__enter__()), config, records)

    running = []
    yield fill
    for server, serve in running:
        serve.__exit__(None, None, None)
        server.server_close()


def place(found, *targets):
    return next((i for i, key in enumerate(found, 1) if key in targets), None)


def quality(places):
    total = len(places)
    within = [sum(1 for p in places if p and p <= n) / total for n in (1, 3, 10)]
    return [*within, sum(1 / p for p in places if p) / total]


def interval(values):
    """The 95 % interval of the mean of VALUES, by drawing them again and again."""
    rng = random.Random(1)
    means = sorted(statistics.fmean(rng.choices(values, k=len(values))) for _ in range(5000))
    return means[125], means[-126]


def test_the_store(filled):
    part = os.environ.get("BRAIN_MEASURE", "tune")
    asked = [q for q in STORE["questions"] if q["part"] == part]
    assert asked, "BRAIN_MEASURE is tune or kept"
    # What is out of date was written first.
    store = filled("brain_store", dict(sorted(STORE["records"].items(), key=lambda item: not item[0].endswith("-old"))))
    store.found("warm up", "both")
    runs = {by: [(q, *store.found(q["q"], by)) for q in asked] for by in WAYS}
    if os.environ.get("BRAIN_MEASURE_OUT"):
        Path(os.environ["BRAIN_MEASURE_OUT"]).write_text(json.dumps(
            {by: [{**q, "found": found} for q, found, _ in run] for by, run in runs.items()}, ensure_ascii=False))
    kinds = list(dict.fromkeys(q["type"] for q in asked if q["answers"]))
    measured = {}
    print(f"part '{part}': {sum(bool(q['answers']) for q in asked)} questions with an answer,"
          f" {sum(not q['answers'] for q in asked)} without")
    print(f"{'questions':<16} {'search by':<9} first  in 3  in 10  mean reciprocal rank   all answers in 10")
    for kind in ["all", *kinds]:
        for by, run in runs.items():
            hits = [(place(found, *q["answers"]), len({*q["answers"]} & {*found}) / len(q["answers"]))
                    for q, found, _ in run if q["answers"] and kind in ("all", q["type"])]
            result = quality([p for p, _ in hits])
            low, high = interval([1 / p if p else 0 for p, _ in hits])
            measured[kind, by] = result
            print(f"{f'{kind} ({len(hits)})':<16} {by:<9} {result[0]:5.2f} {result[1]:5.2f}  {result[2]:5.2f}"
                  f"  {result[3]:5.2f} ({low:.2f} to {high:.2f})     {statistics.fmean(r for _, r in hits):5.2f}")
    for by, run in runs.items():
        nothing = [len(found) for q, found, _ in run if not q["answers"]]
        times = sorted(took for *_, took in run)
        print(f"by {by}: {statistics.fmean(nothing):.1f} hits of 10 for a question nothing answers, none for"
              f" {nothing.count(0)} of {len(nothing)}; a query takes {statistics.median(times) * 1000:.0f} ms,"
              f" one in twenty over {times[len(times) * 19 // 20] * 1000:.0f} ms")
    # Together they must be better than either alone.
    assert measured["all", "both"][3] >= max(measured["all", "words"][3], measured["all", "meaning"][3])


def test_search_by_meaning_finds_what_words_do_not(filled):
    small = filled("brain_small", SET["records"])
    measured = {}
    print(f"{'queries':<16} {'search by':<10} first  in 3  in 10  mean reciprocal rank")
    for kind in ("meaning", "words"):
        for by in WAYS:
            places = [place(small.found(query, by)[0], target) for query, target in SET[kind]]
            measured[kind, by] = result = quality(places)
            print(f"{kind:<16} {by:<10} " + "  ".join(f"{x:5.2f}" for x in result))
    nothing = [len(small.found(query, "meaning")[0]) for query in SET["nothing"]]
    print(f"queries nothing answers: {sum(nothing) / len(nothing):.1f} hits of 10 on average")
    like = [place([small.names.get(row["id"])
                   for row in small.api.ok("GET", f"/v1/nodes/{small.ids[a]}/like")["results"]], b)
            for a, b in SET["like"]]
    print(f"like: {sum(map(bool, like))} of {len(like)} related records among the 10 it lists")

    assert measured["meaning", "both"][2] >= 0.9 and measured["meaning", "words"][2] <= 0.1
    # The words' own hits stay where they were, or better.
    assert measured["words", "both"][3] >= measured["words", "words"][3] - 0.02
    assert measured["words", "both"][2] >= measured["words", "words"][2]
    assert sum(map(bool, like)) >= 0.8 * len(like)
