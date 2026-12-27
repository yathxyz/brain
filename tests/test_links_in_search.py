"""`link:` in a query, and `links` with a search's results (docs/API.md §4)."""

import brain_query
import pytest


@pytest.fixture(scope="module")
def pool(service):
    from conftest import client
    api = client(service)
    ids = {}
    for name, tags in (("loop one", ["t-loop"]), ("loop two", ["t-loop"]), ("trial", ["t-trial", "again-yes"]), ("lesson", ["t-lesson"])):
        ids[name] = api.ok("POST", "/v1/nodes", body={"kind": "note", "title": f"linksearch {name}", "tags": tags})["id"]
    for src, rel, dst in (("trial", "about", "loop one"), ("lesson", "cites", "trial")):
        api.ok("POST", "/v1/edges", body={"src": ids[src], "type": rel, "dst": ids[dst]})
    api.ids = ids
    return api


def titles(api, q, **more):
    query = "&".join(f"{k}={v}" for k, v in {"q": q.replace(" ", "%20"), "limit": 50, **more}.items())
    return api.ok("GET", f"/v1/search?{query}")["results"]


def test_a_link_reads_from_both_ends(pool):
    assert [r["title"] for r in titles(pool, "tag:t-loop link:subject_of")] == ["linksearch loop one"]
    assert [r["title"] for r in titles(pool, "tag:t-loop -link:subject_of")] == ["linksearch loop two"]
    assert [r["title"] for r in titles(pool, "link:cited_by tag:t-trial")] == ["linksearch trial"]
    assert not titles(pool, "tag:t-loop link:about")


def test_a_kind_of_link_that_is_none_is_refused_everywhere(pool):
    assert pool("GET", "/v1/search?q=tag:t-loop%20-link:tryed_in").status == 400
    assert pool("GET", "/v1/search?q=tag:t-loop&links=tryed_in").status == 400
    assert pool("GET", "/v1/tasks?q=-link:tryed_in").status == 400
    assert pool("POST", "/v1/tag", body={"query": "-link:tryed_in", "add": ["x"], "dry_run": True}).status == 400


def test_a_link_without_a_name_is_refused_and_not_searched_as_a_word(pool):
    for q in ("link:", "-link:", "a or -link:", 'link:"subject of"'):
        with pytest.raises(brain_query.Invalid):
            brain_query.parse(q)
    for name in brain_query.PREFIXES:
        assert pool("POST", "/v1/tag", body={"query": f"-{name}:", "add": ["t-all"]}).status == 400
        assert pool("GET", f"/v1/search?q=not%20{name}:").status == pool("GET", f"/v1/tasks?q=not%20{name}:").status == 400
    assert not titles(pool, "tag:t-all")


def test_a_token_for_tasks_does_not_learn_of_links(pool):
    task = pool.ok("POST", "/v1/nodes", body={"kind": "task", "title": "linksearch task"})["id"]
    pool.ok("POST", "/v1/edges", body={"src": task, "type": "similar_to", "dst": pool.ids["loop one"]})
    assert [t["id"] for t in pool.ok("GET", "/v1/tasks?q=link:similar_to")["tasks"]] == [task]
    for q in ("link:similar_to", "not%20link:similar_to"):
        assert pool("GET", f"/v1/tasks?q={q}", token="tasks").status == 403
    assert pool("GET", "/v1/tasks?q=linksearch", token="tasks").status == 200


def test_results_say_where_the_asked_links_lead(pool):
    one, two = sorted(titles(pool, "tag:t-loop", links="subject_of"), key=lambda r: r["title"])
    assert [(l["rel"], l["title"], l["tags"]) for l in one["links"]] == [("subject of", "linksearch trial", ["again-yes", "t-trial"])]
    assert two["links"] == [] and "links" not in titles(pool, "tag:t-loop")[0]


def test_a_hidden_end_is_no_link(pool):
    hidden = pool.ok("POST", "/v1/nodes", body={"kind": "note", "title": "linksearch hidden", "tags": ["own"]})["id"]
    pool.ok("POST", "/v1/edges", body={"src": hidden, "type": "about", "dst": pool.ids["loop two"]})
    assert len(titles(pool, "tag:t-loop link:subject_of")) == 2
    found = pool("GET", "/v1/search?q=tag:t-loop&links=subject_of&limit=50", token="agents").json()["results"]
    assert {r["title"]: len(r["links"]) for r in found} == {"linksearch loop one": 1, "linksearch loop two": 0}
    assert len(pool("GET", "/v1/search?q=tag:t-loop%20link:subject_of", token="agents").json()["results"]) == 1


def test_a_link_word_ranks_nothing_and_is_exact_by_meaning_too():
    clause, params, words, kinds = brain_query.parse("stop link:subject_of")
    assert params[-1] == "subject_of" and words == "stop" and not kinds
    assert brain_query.parse_meaning("stop link:subject_of")[2] == "stop"
    assert brain_query.links("a or not link:Subject-Of") == {"subject_of"}
