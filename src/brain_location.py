"""File location metadata and file names. These checks are lexical: no lookup, stat or open."""

import re

import brain_query


_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")
# An empty, . or .. component, including at the end of the name.
_BAD_COMPONENT = re.compile(r"/\.{0,2}(?:/|$)")


_WEB = re.compile(r"(https?)://([^/?#]*@)?([^/?#@]*)(.*)", re.IGNORECASE | re.DOTALL)


def one_spelling(address):
    """A web address with its scheme and host in small letters, without the port that goes without saying and with /
    for no path, the form in which it names a record (also in migrations/025-artifacts.sql). Any other text as it is."""
    if not (parts := _WEB.fullmatch(address)):
        return address
    scheme, user, host, rest = parts.groups()
    usual = "443" if scheme.lower() == "https" else "80"
    return f"{scheme.lower()}://{user or ''}{re.sub(rf':({usual})?\Z', '', host.lower())}{'' if rest.startswith('/') else '/'}{rest}"


# Where a file is that brain keeps itself. Only an upload says so of a record (POST /v1/files).
HELD = {"kind": "object"}


class Invalid(ValueError):
    pass


def bare_name(name, otherwise="file"):
    """NAME as the name of a file in one folder: without the folders before
    it, what does not show, and the dots and dashes it starts with, which would hide
    the file or make an option of it."""
    name = "".join(c for c in re.split(r"[/\\]", name or "")[-1] if c.isprintable()).lstrip(".- ").rstrip()
    while len(name.encode()) > 200:
        stem, dot, ending = name.rpartition(".")
        name = stem[:-1] + dot + ending if stem and len(ending) < 20 else name[:-1]
    return name or otherwise


def valid_host(value):
    return isinstance(value, str) and len(value) <= 253 and _HOST.fullmatch(value) is not None


def valid_path(value):
    return (isinstance(value, str) and len(value) <= 4096 and value.startswith("/")
            and value.isprintable() and not _BAD_COMPONENT.search(value))


def valid_size(value):
    return type(value) is int and 0 <= value < 2**63


def valid_sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def check(props, body):
    """Check a declared location against the file as it will be after this write."""
    location = props.get("location")
    kind = location.get("kind") if isinstance(location, dict) else None
    if kind in ("body", "unknown"):
        if location.keys() != {"kind"}:
            raise Invalid("body and unknown locations take only kind")
        if kind == "body" and not isinstance(body, str):
            raise Invalid("a body location needs a non-null text body")
        return
    if kind != "path":
        raise Invalid("location must be an object with kind unknown, body or path")
    if location.keys() - {"kind", "host", "path", "observed"}:
        raise Invalid("a path location takes only kind, host, path and optional observed")
    if not valid_host(location.get("host")):
        raise Invalid("location.host must be a lowercase DNS-style machine name (up to 253 characters)")
    if not valid_path(location.get("path")):
        raise Invalid("location.path must be a canonical absolute POSIX filename (up to 4096 printable characters)")
    if "observed" not in location:
        return
    observed = location["observed"]
    if not isinstance(observed, dict) or observed.keys() != {"at", "mtime_ns", "size", "sha256"}:
        raise Invalid("location.observed takes exactly at, mtime_ns, size and sha256")
    try:
        brain_query.instant(observed["at"])
    except brain_query.Invalid as error:
        raise Invalid(f"observed.at: {error}") from None
    stamp = observed["mtime_ns"]
    if type(stamp) is not int or not -(2**63) <= stamp < 2**63:
        raise Invalid("observed.mtime_ns must be a signed 64-bit integer")
    if not valid_size(observed["size"]):
        raise Invalid("observed.size must be a nonnegative signed 64-bit integer (bytes)")
    if not valid_sha256(observed["sha256"]):
        raise Invalid("observed.sha256 must be 64 lowercase hex digits")
    for key in ("size", "sha256"):
        if key in props and (type(props[key]) is not type(observed[key]) or props[key] != observed[key]):
            raise Invalid(f"{key} must agree with the path observation")
