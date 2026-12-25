"""References as BibLaTeX, for citar and LaTeX: `brain export bib`.

A reference node's props are its CSL-JSON item; this renders each item as one
entry keyed by its citation-key, with the fields nodes-bib-export wrote, so the
file it replaces reads the same."""

import re
import sys

ENTRY_TYPES = {
    "article-journal": "article", "article": "article", "article-newspaper": "article",
    "article-magazine": "article", "book": "book", "chapter": "incollection",
    "paper-conference": "inproceedings", "report": "techreport", "thesis": "phdthesis",
    "motion_picture": "online", "webpage": "online", "post": "online", "post-weblog": "online",
    "song": "online", "broadcast": "online",
}


TEX = {"\\": "\\textbackslash{}", "~": "\\textasciitilde{}", "^": "\\textasciicircum{}",
       **{c: "\\" + c for c in "{}&%$#_"}}
VERBATIM = {"url": "{}\\", "doi": "{}\\"}  # BibLaTeX reads these as they are; only the braces must match


def escape(value, only=None):
    text = re.sub(r"[\\~^{}&%$#_]", lambda m: TEX[m[0]] if only is None or m[0] in only else m[0], str(value))
    return re.sub(r"\s+", " ", text).strip()


class Odd(ValueError):
    """A field in a form that is none of CSL's."""


def names(people):
    """BibTeX splits names at `and` and at commas, so one that is a single text, as an institution's is, is braced."""
    out = []
    for p in [people] if isinstance(people, (str, dict)) else people or []:
        p = {"literal": p} if isinstance(p, str) else p
        if not isinstance(p, dict):
            raise Odd
        if p.get("family") and p.get("given"):
            out.append(escape(f"{p['family']}, {p['given']}"))
        elif one := p.get("literal") or p.get("family") or p.get("given"):
            one = escape(one)
            out.append(f"{{{one}}}" if re.search(r",|\sand\s", one) else one)
    return " and ".join(out) or None


def date(issued):
    """The parts of a CSL date as numbers: year, month, day, or as many as there are."""
    if not issued:
        return []
    try:
        if isinstance(issued, dict) and issued.get("date-parts"):
            return [int(p) for p in issued["date-parts"][0] if p not in (None, "")]
        text = issued if isinstance(issued, (str, int)) else issued.get("raw") or issued["literal"]
        return [int(p) for p in re.match(r"\s*(\d{4})(?:-(\d\d?)(?:-(\d\d?))?)?", str(text)).groups() if p]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise Odd from None


def key(node):
    item = node["props"]
    cleaned = re.sub(r"_+", "_", re.sub(r"[\s{},=\"'#%]+", "_", str(item.get("citation-key") or ""))).strip("_")
    return cleaned or "brain" + node["id"].replace("-", "")[:12]


def entry(node, name):
    item = node["props"]

    def read(field, how):
        try:
            return how(item.get(field))
        except Odd:
            print(f"brain export bib: {name} ({node['id']}): left out {field}, which is not as CSL writes it",
                  file=sys.stderr)

    parts = read("issued", date) or []
    fields = {
        "title": item.get("title") or node.get("title"),
        "author": " and ".join(filter(None, (read(f, names) for f in ("author", "contributor", "director")))),
        "editor": read("editor", names),
        "url": item.get("URL"),
        "abstract": item.get("abstract"),
        "date": "-".join(f"{p:02d}" if i else f"{p:04d}" for i, p in enumerate(parts)) if len(parts) == 3 else None,
        "year": parts[0] if parts else None,
        "doi": item.get("DOI"),
        "isbn": item.get("ISBN"),
        "issn": item.get("ISSN"),
        "journaltitle": item.get("container-title"),
        "journal": item.get("container-title"),
        "shortjournal": item.get("container-title-short"),
        "volume": item.get("volume"),
        "number": item.get("issue"),
        "pages": item.get("page"),
        "publisher": item.get("publisher"),
        "edition": item.get("edition"),
        "pagetotal": item.get("number-of-pages"),
        "series": item.get("collection-title"),
        "duration": item.get("dimensions"),
        "type": item.get("medium"),
        "keywords": item.get("keyword"),
    }
    lines = [f"@{ENTRY_TYPES.get(item.get('type'), 'misc')}{{{name},"]
    lines += [f"  {field} = {{{value if field in ('author', 'editor') else escape(value, VERBATIM.get(field))}}},"
              for field, value in fields.items() if value not in (None, "")]
    lines[-1] = lines[-1].rstrip(",")
    return "\n".join(lines + ["}"])


def export(nodes):
    """NODES, reference nodes with props, as one BibLaTeX file, ordered by title."""
    nodes = sorted(nodes, key=lambda n: (str(n["props"].get("title") or n.get("title") or "").lower(), n["id"]))
    # The oldest reference (ids are in order of time) keeps a key that several have: texts cite it already.
    keys, taken = {}, {key(n) for n in nodes}
    used = set()
    for node in sorted(nodes, key=lambda n: n["id"]):
        name, number = key(node), 2
        while name in used:
            name, number = f"{key(node)}-{number}", number + 1
            if name in taken:
                name = key(node)
        if name != key(node):
            print(f"brain export bib: {key(node)} names two references: {node['id']} is written as {name}",
                  file=sys.stderr)
        used.add(name)
        keys[node["id"]] = name
    header = ["% Generated by `brain export bib` from brain's reference nodes.",
              "% Do not edit this file by hand; it is rewritten from brain."]
    return "\n\n".join(["\n".join(header), *(entry(n, keys[n["id"]]) for n in nodes)]) + "\n"
