"""What an artifact's record says of the thing, and the state that follows from it (docs/API.md §15).
TOLD is what is under `artifact` in the record's props, where it meets no name a writer chose. No database here."""

import re
from urllib.parse import urlsplit

import brain_location

# In the order of a list: what waits for the owner first, what is out of use last.
STATES = ("waits", "current", "outdated", "unjudged", "replaced", "parked")
SECTION = {"waits": 0, "current": 1, "outdated": 1, "unjudged": 1, "replaced": 2, "parked": 3}
TOLD = ("waits", "current", "outdated", "parked")  # The others follow from facts, or from nobody's word.
ANSWERS = ("answered", "not needed")
PATHS = 20
TYPES = {"film": "mp4 m4v mov webm mkv", "picture": "png jpg jpeg gif webp avif svg", "page": "html htm",
         "sound": "mp3 ogg flac wav m4a opus", "report": "md pdf org txt docx"}
FIELDS = {"id", "url", "host", "path", "title", "about", "type", "provider", "version", "project", "source", "moved",
          "state", "question", "why", "changed_at", "replaces", "tags", "add_tags", "remove_tags"}


class Invalid(ValueError):
    pass


class Stale(Invalid):
    """What a caller found is of an earlier state of the record."""


def line(body, name, limit=1000):
    """The one line of text BODY has under NAME; None when it is null or empty."""
    value = body.get(name)
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > limit or len(value.splitlines()) != 1 or not value.strip():
        raise Invalid(f"{name} is one line of at most {limit} characters")
    return value.strip()


def web_address(value, name="url"):
    value = brain_location.one_spelling(value) if isinstance(value, str) else value
    try:
        good = (isinstance(value, str) and len(value.encode()) <= 2048 and value.isprintable()
                and re.fullmatch(r"https?://[^\s#]+", value) and urlsplit(value).hostname)
    except ValueError:
        good = False
    if not good:
        raise Invalid(f"{name} is a web address (http or https) of at most 2048 bytes, without a #fragment")
    return value


def place(body):
    """(location, identifier) of the address a request gives, or (None, None)."""
    if "url" in body:
        if "path" in body or "host" in body:
            raise Invalid("give url, or host and path")
        url = web_address(body["url"])
        return {"kind": "url", "url": url}, ("url", url)
    if "path" not in body and "host" not in body:
        return None, None
    host, path = machine(body), body.get("path")
    if not brain_location.valid_path(path):
        raise Invalid("path is a whole path from /, without . or .. in it")
    if len(f"{host}:{path}".encode()) > 2048:
        raise Invalid("host and path take 2048 bytes at most")
    return {"kind": "path", "host": host, "path": path}, ("path", f"{host}:{path}")


def machine(body):
    if not brain_location.valid_host(body.get("host")):
        raise Invalid("host is the lowercase name of the machine the path is on")
    return body["host"]


def commit_id(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{7,64}", value):
        raise Invalid(f"{name} is a commit's id, 7 to 64 lowercase hex digits")
    return value


def made_from(value):
    """What the thing is made of: files or folders of one machine, at a commit. WHOLE says that the
    paths are a whole repository, where a commit need not touch what was made of it."""
    if not isinstance(value, dict) or value.keys() - {"host", "paths", "commit", "whole"}:
        raise Invalid("source takes host, paths, commit and whole")
    paths = value.get("paths")
    if (not isinstance(paths, list) or not 1 <= len(paths) <= PATHS
            or not all(brain_location.valid_path(path) for path in paths) or len("".join(paths).encode()) > 8192):
        raise Invalid(f"source.paths is a list of 1 to {PATHS} whole paths from /, of 8192 bytes at most together")
    if not isinstance(value.get("whole", False), bool):
        raise Invalid("source.whole is true or false")
    source = {"host": machine(value), "paths": paths}
    if value.get("commit") is not None:
        source["commit"] = commit_id(value["commit"], "source.commit")
    return {**source, **({"whole": True} if value.get("whole") else {})}


def moved_on(value, props, now, revision):
    """What was found to have moved on, beside what the record notes: `commit`, the first that touched
    the source since the noted one, with its time, and `version`, the one now at the address. null for nothing. REVISION is the record's now."""
    if not isinstance(value, dict) or not value or value.keys() - {"commit", "at", "version", "revision"}:
        raise Invalid("moved takes commit with at, and version, and the revision of the entry you compared with")
    if type(value.get("revision")) is not int:
        raise Invalid("moved needs revision, that of the entry you compared with")
    if value["revision"] != revision:
        raise Stale(f"the record is at revision {revision}, not {value['revision']}: compare again with what it notes now")
    moved = dict(props.get("moved") or {})
    if "commit" in value:
        if "commit" not in (props.get("source") or {}):
            raise Invalid("no commit is noted that the source could have moved on from")
        moved.pop("commit", None)
        if value["commit"] is not None:
            if not isinstance(value.get("at"), str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", value["at"]):
                raise Invalid("moved.at is the day of that commit, YYYY-MM-DD")
            moved["commit"] = {"id": commit_id(value["commit"], "moved.commit"), "at": value["at"]}
    elif "at" in value:
        raise Invalid("moved.at goes with moved.commit")
    if "version" in value:
        found, before = line(value, "version", 200), moved.pop("version", None)
        if found and "version" not in props:
            raise Invalid("no version is noted that another could be told from")
        if found and found != props["version"]:
            moved["version"] = before if before and before["id"] == found else {"id": found, "at": now}
    return moved


def judgement(body, revision):
    """What a caller says of the state, and in which revision of the record: who and when stand there."""
    state, why, question = body["state"], line(body, "why"), line(body, "question")
    if state is None or state == "unjudged":
        if why or question:
            raise Invalid("a state that nobody has judged takes neither why nor question")
        return None
    if state not in TOLD:
        raise Invalid("state is waits, current, outdated, parked or null (not judged);"
                      " what replaces another names it with replaces")
    if (state == "waits") != bool(question):
        raise Invalid("waits needs question, the one thing the owner is asked, and no other state takes it")
    if state == "outdated" and not why:
        raise Invalid("outdated needs why")
    return {"state": state, **({"why": why} if why else {}), **({"question": question} if question else {}),
            "revision": revision}


def told(props, body, revision, today, apart=False, fresh=False):
    """What is told of an artifact after BODY, a request, is written over PROPS, what was told before. APART: the
    record's text is its page's or that of the note it was, so the line on what it is stands here. FRESH: the record is
    an artifact only with this request."""
    new = dict(props)
    location, _ = place(body)
    if location:
        new["location"] = location
    for name, limit in (("type", 40), ("provider", 64), ("version", 200), ("project", 64)):
        if name in body:
            new[name] = line(body, name, limit)
    if new.get("project") and not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", new["project"]):
        raise Invalid("project is the project's short name in lower case, without project:")
    if "source" in body:
        new["source"] = body["source"] and made_from(body["source"])
    if apart and "about" in body:
        new["about"] = line(body, "about") or ""  # Also when empty it says that the text is not this line.
    if not new.get("type"):
        new["type"] = usual_type(new.get("location"))
    if not new.get("provider") and (new.get("location") or {}).get("kind") == "url":
        new["provider"] = urlsplit(new["location"]["url"]).hostname[:64]
    # What was found of an earlier version or commit says nothing of a new one.
    moved = dict(new.get("moved") or {})
    if new.get("version") != props.get("version") or new.get("location") != props.get("location"):
        moved.pop("version", None)
    if new.get("source") != props.get("source"):
        moved.pop("commit", None)
    new = {key: value for key, value in new.items() if value is not None}
    new["moved"] = moved_on(body["moved"], {**new, "moved": moved}, today, revision - 1) if "moved" in body else moved
    if "state" in body:
        judged, before = judgement(body, revision), props.get("judged") or {}
        now, asked = judged or {"state": "unjudged"}, before.get("question") if before.get("state") == "waits" else None
        if now | {"revision": 0} == {key: before[key] for key in before if key != "withdrew"} | {"revision": 0}:
            judged = before
        elif asked and now.get("question") != asked:
            # Withdrawn or reworded, which is not answered. Its words stay in that revision, for who may see it.
            judged = {**now, "revision": revision, "withdrew": before["revision"]}
        new["judged"] = judged
    elif "why" in body or "question" in body:
        raise Invalid("why and question go with state")
    elif fresh:
        new["judged"] = {"state": "current", "revision": revision}  # Who has just made it tells of it.
    elif made_anew(props, new) and (props.get("judged") or {}).get("state") == "outdated":
        new["judged"] = {"state": "current", "revision": revision}
    return {key: value for key, value in new.items() if value not in (None, {})}


def made_anew(before, after):
    """Whether the thing itself is another than it was, by what is noted of it."""
    def noted(props):
        return props.get("version"), (props.get("source") or {}).get("commit"), props.get("location")
    return any(old is not None and old != new for old, new in zip(noted(before), noted(after)))


def usual_type(location):
    if not location or location["kind"] == "url":
        return "page"
    ending = location["path"].rpartition(".")[2].lower()
    return next((kind for kind, endings in TYPES.items() if ending in endings.split()), "file")


def short_paths(paths):
    return ", ".join(path.rsplit("/", 1)[-1] for path in paths[:3]) + (", ..." if len(paths) > 3 else "")


def findings(props):
    """([(fact, since)] that make it out of date, a remark on what does not)."""
    moved, source, facts, remark = props.get("moved") or {}, props.get("source") or {}, [], None
    if "version" in moved:
        facts.append((f"it is at version {moved['version']['id']} now, and this record tells of"
                      f" version {props.get('version')}", moved["version"]["at"]))
    if "commit" in moved:
        day = moved["commit"]["at"]
        if source.get("whole"):
            remark = f"its source has changed since {day}"
        else:
            facts.append((f"commits to {short_paths(source.get('paths', []))} since {day}", day))
    return facts, remark


def state(props, project_state, successor):
    """{state, why, question, remark, at, told}: the first of the states that holds. AT is a day or None, and
    TOLD whether the state is a caller's word, whose name and time are then those of that write."""
    judged = props.get("judged") or {}
    word, why = judged.get("state"), judged.get("why")
    facts, remark = findings(props)
    found = "; ".join(fact for fact, _ in facts) or None
    beside = "; ".join(filter(None, (found, remark))) or None
    out = {"question": None, "remark": beside, "at": None, "told": False}
    if successor:
        return {**out, "state": "replaced", "why": f"replaced by {successor}"}
    if word == "parked":
        return {**out, "state": "parked", "why": why, "told": True}
    if project_state in ("hold", "cancelled"):
        return {**out, "state": "parked",
                "why": "its project is on hold" if project_state == "hold" else "its project was cancelled"}
    if word == "waits":
        return {**out, "state": "waits", "why": why, "question": judged["question"], "told": True}
    if word == "outdated":
        return {**out, "state": "outdated", "why": why, "told": True}
    if facts:
        return {**out, "state": "outdated", "why": found, "remark": "; ".join(filter(None, (remark, answer(judged)))) or None,
                "at": min(at for _, at in facts)}
    if word == "current":
        return {**out, "state": "current", "why": answer(judged) or why, "told": True}
    return {**out, "state": "unjudged", "why": None}


def answer(judged):
    """How the owner dealt with the last question, when that is the last word on the state."""
    return f"{judged['answer']}: {judged['question']}" if "answer" in judged else None


def answered(props, how, revision):
    """PROPS once the owner has dealt with the question, which stays beside HOW."""
    return {**props, "judged": {"state": "current", "question": props["judged"]["question"], "answer": how,
                                "revision": revision}}


def without_circles(edges):
    """EDGES, oldest first, without each that closes a circle, so that of any circle one is not replaced. A caller
    may see one that nobody could refuse: whoever closed it did not see all of it."""
    kept, newer = [], {}
    for edge in edges:
        ahead, seen = [edge["src"]], set()
        while ahead and edge["dst"] not in seen:
            if (nid := ahead.pop()) not in seen:
                seen.add(nid)
                ahead += newer.get(nid, ())
        if edge["dst"] not in seen:
            kept.append(edge)
            newer.setdefault(edge["dst"], []).append(edge["src"])
    return kept


def successors(replaced_by, live):
    """{id: (the newest live record that stands in its place, the edge by which it was first replaced)}.
    REPLACED_BY has for each id the edges that name a replacement, newest first. One that is not in LIVE
    replaces nothing itself, but what replaced it does."""
    def nearest(start, seen):
        # Through one that is gone before the next older edge: what replaced it is newer than that.
        edges = list(reversed(replaced_by.get(start, ())))
        while edges:
            edge = edges.pop()
            if edge["src"] not in seen:
                seen.add(edge["src"])
                if edge["src"] in live:
                    return edge
                edges += reversed(replaced_by.get(edge["src"], ()))
        return None

    out = {}
    for start in replaced_by:
        seen, first, last = {start}, None, None
        while edge := nearest(last["src"] if last else start, seen):
            first, last = first or edge, edge
        if last:
            out[start] = (last["src"], first)
    return out
