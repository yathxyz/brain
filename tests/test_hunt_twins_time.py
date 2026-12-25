"""How much longer brain takes to answer an uncleared client when it also holds
hidden records. No pass or fail by time: TWINS_TIME=ROUNDS prints a table,
without it the test is skipped. That time grows with all records is known
(docs/API.md); this says by how much, and how many requests show it.

Two databases get the same visible records, one of them hidden ones too, half
of them before and half after. Each round asks every question of both in a
random order, and of the one without hidden records twice: the difference
between those two is what the machine's noise alone gives.
"""

import base64
import http.client
import json
import os
import random
import statistics
import time

import psycopg
import pytest

import brain_meaning
import brain_server
from conftest import secret, serving
from test_meaning import FakeModel, serving_socket

ROUNDS = int(os.environ.get("TWINS_TIME", "0"))
VISIBLE = 1000
# Records of five kinds; every one says "axon", every tenth "lantern".
FILL = """
INSERT INTO node (kind, title, body, props, tags, trust, occurred_at)
SELECT k.kind, 'Axon ' || md5(%(mark)s || i), CASE WHEN i %% 10 = 0 THEN 'lantern ' ELSE '' END
       || 'axon growth ' || repeat(md5(i || %(mark)s) || ' ', 20),
       CASE k.kind WHEN 'task' THEN jsonb_build_object('state', 'todo', 'due', (now() + i %% 30 * interval '1 day')::date::text)
                   WHEN 'flashcard' THEN '{"front": "f", "back": "b"}' ELSE '{}' END,
       %(tags)s, 'owner', now() - i * interval '1 minute'
FROM generate_series(1, %(count)s) i,
     LATERAL (SELECT (ARRAY['note', 'task', 'memory', 'flashcard', 'reference'])[1 + i %% 5] AS kind) k
RETURNING id::text, kind
"""


def fill(cur, mark, count, tags):
    cur.execute(FILL, {"mark": mark, "count": count, "tags": tags})
    made = {}
    for row in cur.fetchall():
        made.setdefault(row[1], []).append(row[0])
    # Each kind's records hang on its first note: a deck of cards, and a note with many links.
    for kind, rel in (("flashcard", "contains"), ("reference", "links_to")):
        cur.execute("INSERT INTO edge (src, dst, type, method) SELECT %s, id, %s, 'manual' FROM unnest(%s::uuid[]) id",
                    (made["note"][0], rel, made.get(kind, [])))
    return made


def questions(seen, hidden):
    get, note = (lambda path: ("GET", path, None)), seen["note"][0]
    dav = ('<d:propfind xmlns:d="DAV:"><d:prop><d:getetag/></d:prop></d:propfind>')
    return {
        "a hidden record's id": get("/v1/nodes/" + hidden["note"][0]),
        "a hidden record's short id": get("/v1/nodes/" + hidden["note"][0][-8:]),
        "an id nobody has": get("/v1/nodes/00000000-0000-7000-8000-000000000000"),
        "a hidden record's name": get("/v1/resolve?scheme=time&value=hidden"),
        "a visible record": get(f"/v1/nodes/{note}"),
        "a visible record hidden ones link to": get(f"/v1/nodes/{seen['note'][1]}"),
        "search, a word in all": get("/v1/search?by=words&q=axon"),
        "search, a word in a tenth": get("/v1/search?by=words&q=lantern"),
        "search, a word in none": get("/v1/search?by=words&q=quokka"),
        "search by meaning": get("/v1/search?by=meaning&q=lantern"),
        "titles": get("/v1/titles?q=axon"),
        "recent": get("/v1/recent"),
        "wake": get("/v1/wake"),
        "tasks": get("/v1/tasks?limit=20"),
        "agenda": get("/v1/agenda"),
        "changes from 0": get("/v1/changes?after=0&limit=20"),
        "catching up": get("/v1/catchup?limit=20"),
        "decks": get("/v1/decks"),
        "due": get("/v1/due"),
        "calendar": ("PROPFIND", "/dav/tasks/", dav),
    }


def ask(port, question):
    method, path, body = question
    token = secret("chatbots")
    if path.startswith("/dav"):
        token = "Basic " + base64.b64encode(f"x:{token}".encode()).decode()
    else:
        token = "Bearer " + token
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    connection.connect()
    began = time.perf_counter()
    connection.request(method, path, body=body, headers={"Authorization": token})
    response = connection.getresponse()
    response.read()
    took = time.perf_counter() - began
    connection.close()
    return took * 1000, response.status


def spread(values):
    middle = statistics.median(values)
    return 1.4826 * statistics.median(abs(v - middle) for v in values)


def fast(values):
    """The tenth part's end: what the answer takes when the machine lets it."""
    return sorted(values)[len(values) // 10]


def interval(one, two, rng):
    """The 95% interval of the difference of the medians, by resampling."""
    found = sorted(statistics.median(rng.choices(one, k=len(one))) - statistics.median(rng.choices(two, k=len(two)))
                   for _ in range(400))
    return found[10], found[-11]


@pytest.mark.skipif(not ROUNDS, reason="TWINS_TIME=ROUNDS measures")
@pytest.mark.parametrize("count", (50, 1000, 10000))
def test_how_long_answers_take(cluster, service_config, count, capsys):
    socket = str(cluster["root"] / f"time-{count}.sock")
    kept, floor = dict(brain_server.LISTEN_DATABASE), brain_meaning.FLOOR
    configs, seen, hidden, rng = {}, {}, None, random.Random(count)
    for twin, extra in (("a", count), ("b", 0)):
        name = f"time_{twin}_{count}"
        cluster["psql"](f"CREATE DATABASE {name} OWNER brain")
        cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=name)
        configs[twin] = config = {**service_config, "meaning": {"socket": socket},
                                  "database": f"host={cluster['sockets']} dbname={name} user=brain"}
        brain_server.migrate(config)
        with brain_server.make_server(config):
            pass
        with psycopg.connect(f"host={cluster['sockets']} dbname={name} user=postgres") as conn, conn.cursor() as cur:
            brain_server.set_context(cur, config, brain_server.SYSTEM_ACTOR, [*config["hiding"]], "owner", "")
            cur.execute("SELECT set_config('statement_timeout', '0', true)")
            if extra:
                hidden = fill(cur, "h1", extra // 2, ["own"])
                cur.execute("INSERT INTO identifier (scheme, value, node_id) VALUES ('time', 'hidden', %s)",
                            (hidden["note"][0],))
            seen[twin] = fill(cur, "v", VISIBLE, [])
            if extra:
                more = fill(cur, "h2", extra - extra // 2, ["own"])
                cur.execute("INSERT INTO edge (src, dst, type, method)"
                            " SELECT id, %s, 'about', 'manual' FROM unnest(%s::uuid[]) id",
                            (seen[twin]["note"][1], [*more["note"], *hidden["note"]]))
            # The series starts at 1, but by way of the record's id: so each record gets numbers of its own.
            cur.execute("INSERT INTO embedding (node_id, model, part, vec) SELECT n.id, %s, 0,"
                        " (SELECT array_agg(random() - .5 + i * 0) FROM generate_series(length(n.id::text) - 35, %s) i)::vector"
                        " FROM node n WHERE n.kind IN ('note', 'task', 'memory', 'flashcard', 'reference')",
                        (brain_meaning.MODEL, brain_meaning.DIMENSIONS))
        cluster["psql"]("VACUUM ANALYZE", db=name)
    brain_meaning.FLOOR = 0.0
    took = {}
    try:
        with FakeModel(socket) as fake, serving_socket(fake), \
                brain_server.make_server(configs["a"]) as one, serving(one), \
                brain_server.make_server(configs["b"]) as two, serving(two):
            sides = {"a": (one.server_address[1], questions(seen["a"], hidden)),
                     "b": (two.server_address[1], questions(seen["b"], hidden))}
            sides["b again"] = sides["b"]
            for turn in range(ROUNDS + 3):
                turns = [(side, question) for side in sides for question in sides["a"][1]]
                rng.shuffle(turns)
                for side, question in turns:
                    port, asked = sides[side]
                    ms, status = ask(port, asked[question])
                    if turn >= 3:  # The first are for warming up.
                        took.setdefault(question, {}).setdefault(side, []).append((ms, status))
    finally:
        brain_meaning.FLOOR = floor
        brain_server.MEANING.clear()
        brain_server.LISTEN_DATABASE.clear()
        brain_server.LISTEN_DATABASE.update(kept)
    columns = "with", "without", "more", "from", "to", "noise", "spread", "asks", "fast", "more", "noise"
    lines = [f"{count} hidden records beside {VISIBLE} visible, {ROUNDS} rounds, milliseconds;"
             " medians, and after `asks` the fastest tenth",
             f"{'question':<38}" + "".join(f"{column:>9}" for column in columns)]
    out = {}
    for question, by in took.items():
        assert len({status for rows in by.values() for _, status in rows}) == 1, question
        a, b, again = ([ms for ms, _ in by[side]] for side in ("a", "b", "b again"))
        without = b + again
        more = statistics.median(a) - statistics.median(without)
        low, high = interval(a, without, rng)
        noise, wide = statistics.median(b) - statistics.median(again), max(spread(a), spread(without))
        # Requests of each kind that tell the two apart, 5% wrong either way; a median needs pi/2 as many as a mean.
        asks = max(1, round(3.14 / 2 * 2 * (2 * 1.645 * wide / more) ** 2)) if low > 0 or high < 0 else "unseen"
        out[question] = [statistics.median(a), statistics.median(without), more, low, high, noise, wide, asks,
                         fast(without), fast(a) - fast(without), fast(b) - fast(again)]
        lines.append(f"{question:<38}" + "".join(f"{x:>9.2f}" if isinstance(x, float) else f"{x:>9}" for x in out[question]))
    with capsys.disabled():
        print("\n" + "\n".join(lines))
    if keep := os.environ.get("TWINS_OUT"):
        os.makedirs(keep, exist_ok=True)
        with open(f"{keep}/time-{count}.json", "w") as file:
            json.dump(out, file, indent=1)
