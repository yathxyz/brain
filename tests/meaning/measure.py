"""Search quality with the real model, on the labelled records and queries of
set.json: by words, by meaning and by both, through the service. Not part of
the suite, as it needs the model: nix build .#meaning-check -L, or with a
llama-server of nix/model.nix running,

    BRAIN_MODEL_SOCKET=PATH python -m pytest -s tests/meaning/measure.py
"""

import json
import os
import time
from pathlib import Path
from urllib.parse import urlencode

import brain_meaning
import brain_server
from conftest import client, serving

SET = json.loads((Path(__file__).parent / "set.json").read_text())


def place(found, target):
    return next((i for i, nid in enumerate(found, 1) if nid == target), None)


def quality(places):
    total = len(places)
    within = [sum(1 for p in places if p and p <= n) / total for n in (1, 3, 10)]
    return [*within, sum(1 / p for p in places if p) / total]


def test_search_by_meaning_finds_what_words_do_not(cluster, service_config):
    config = {**service_config, "meaning": {"socket": os.environ["BRAIN_MODEL_SOCKET"]}}
    with brain_server.make_server(config) as server, serving(server) as url:
        api = client(url)
        ids = {}
        for key, record in SET["records"].items():
            if record["kind"] == "flashcard":
                record = {**record, "props": {"front": record["title"], "back": record["body"]}}
            ids[key] = api.ok("POST", "/v1/nodes", body=record)["id"]
        names = {nid: key for key, nid in ids.items()}  # brain's own records of who writes have none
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
        print(f"\n{len(ids)} records embedded in {time.monotonic() - began:.1f} s, rests included")

        def found(query, by):
            answer = api.ok("GET", "/v1/search?" + urlencode({"q": query, "by": by, "limit": 10}))
            assert by == "words" or answer["meaning"] == "used"
            return [names.get(row["id"]) for row in answer["results"]]

        measured = {}
        print(f"{'queries':<16} {'search by':<10} first  in 3  in 10  mean reciprocal rank")
        for kind in ("meaning", "words"):
            for by in ("words", "meaning", "both"):
                places = [place(found(query, by), target) for query, target in SET[kind]]
                measured[kind, by] = result = quality(places)
                print(f"{kind:<16} {by:<10} " + "  ".join(f"{x:5.2f}" for x in result))
        nothing = [len(found(query, "meaning")) for query in SET["nothing"]]
        print(f"queries nothing answers: {sum(nothing) / len(nothing):.1f} hits of 10 on average")
        like = [place([names.get(row["id"]) for row in api.ok("GET", f"/v1/nodes/{ids[a]}/like")["results"]], b)
                for a, b in SET["like"]]
        print(f"like: {sum(map(bool, like))} of {len(like)} related records among the 10 it lists")

        assert measured["meaning", "both"][2] >= 0.9 and measured["meaning", "words"][2] <= 0.1
        # The words' own hits stay where they were, or better.
        assert measured["words", "both"][3] >= measured["words", "words"][3] - 0.02
        assert measured["words", "both"][2] >= measured["words", "words"][2]
        assert sum(map(bool, like)) >= 0.8 * len(like)
