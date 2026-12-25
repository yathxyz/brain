"""Terminal sign-in: the relay sees only state and code; PKCE and tokens stay here."""

import base64
from contextlib import contextmanager, suppress
import fcntl
import hashlib
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request

from brain_signin import CODE_RE, TTL, confirmation_code, direct_opener


class LoginError(Exception):
    """Safe to show the caller; never include a provider response or request."""


class _ProtocolError(Exception):
    pass


class _NotDecided(_ProtocolError):
    """The provider was not reached, or answered without saying yes or no: the refresh token may still be good."""


_HTTP = direct_opener()
_HINT = "run brain login again"
_DEFAULT_LIFETIME = 900  # seconds
_AUTH_FIELDS = {"client_id", "redirect_uri", "response_type", "scope", "state", "code_challenge",
                "code_challenge_method", "client_secret"}
_TOKEN_FIELDS = {"client_id", "grant_type", "code", "redirect_uri", "code_verifier", "refresh_token", "client_secret"}
_REVOKE_FIELDS = {"client_id", "token", "token_type_hint", "client_secret"}


def _json_object(stream, limit=128 * 1024):
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError
    return value


def _url(value, form_fields=None):
    # urllib strips some control characters and browsers interpret backslashes
    # differently. Validate the original spelling, including the authority.
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value) or "\\" in value or "#" in value:
        raise ValueError
    parts = urlsplit(value)
    host = parts.hostname
    if not host or parts.username is not None or not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[A-Za-z0-9._-]+)(?::[0-9]+)?", parts.netloc):
        raise ValueError
    if parts.port == 0:  # also checks the port's range
        raise ValueError
    if parts.scheme != "https":
        if parts.scheme != "http" or not (host == "localhost" or ipaddress.ip_address(host).is_loopback):
            raise ValueError
    if form_fields is None:
        if "?" in value:
            raise ValueError
        return value.rstrip("/")
    if any(key in form_fields for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise ValueError
    return value


def settings():
    """Read public client configuration. The returned dict also binds a session to its destinations."""
    path = os.environ.get("BRAIN_LOGIN_CONFIG")
    if not path:
        return None
    try:
        with open(path, "rb") as stream:
            config = _json_object(stream)
        client, scopes = config["clientId"], config["scopes"]
        if not isinstance(client, str) or not re.fullmatch(r"[ -~]+", client):
            raise ValueError
        if not isinstance(scopes, list) or not scopes or not all(
            isinstance(scope, str) and re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]+", scope) for scope in scopes
        ):
            raise ValueError
        return {"clientId": client, "scopes": scopes, "publicBaseUrl": _url(config["publicBaseUrl"]),
                "authorizationUrl": _url(config["authorizationUrl"], _AUTH_FIELDS),
                "tokenUrl": _url(config["tokenUrl"], _TOKEN_FIELDS),
                "revocationUrl": _url(config["revocationUrl"], _REVOKE_FIELDS) if config.get("revocationUrl") is not None else None}
    except (OSError, ValueError, KeyError, RecursionError):
        raise LoginError("Cannot read valid public client settings from BRAIN_LOGIN_CONFIG (use HTTPS, or HTTP on loopback).") from None


@contextmanager
def _locked():
    directory = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "brain"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise LoginError("The brain state directory must be owned by you and not writable by group or others.")
        # Never rename or unlink the lock: even across credential replacements
        # all CLI processes must queue on the same inode.
        fd = os.open(directory / "login.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield directory / "login.json"
        finally:
            os.close(fd)
    except OSError as error:
        raise LoginError(f"Cannot access {error.filename or 'the local sign-in file'}; {_HINT}.") from None


def _read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise LoginError(f"Cannot safely open {path}: {error.strerror}.") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise LoginError(f"Refusing to read {path}: it must be a regular file owned by you "
                             "with no group or other permissions.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return _json_object(stream, 512 * 1024)
    finally:
        os.close(fd)


def _sync_directory(path):
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _forget(path):
    path.unlink(missing_ok=True)
    _sync_directory(path)


def _save(path, session):
    # mkstemp opens with 0600; no chmod-after-creation window. Replace only
    # after all bytes are on disk. Readers never see a partially rotated pair.
    fd, name = tempfile.mkstemp(prefix=".login-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(session, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync_directory(path)
    finally:
        Path(name).unlink(missing_ok=True)


def _post(url, fields, *, timeout=10, want_json=True):
    request = Request(url, data=urlencode(fields).encode("ascii"),
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with _HTTP.open(request, timeout=timeout) as response:
            if want_json:
                return _json_object(response)
    except HTTPError as error:
        error.close()
        raise (_ProtocolError if error.code in (400, 401, 403) else _NotDecided) from None
    except URLError:  # urllib's word for a request it could not hand over whole; a lost answer is another error
        raise _NotDecided from None
    except (OSError, HTTPException, ValueError, RecursionError):
        raise _ProtocolError from None


def _poll(url, state, deadline):
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            reply = _post(url, {"state": state}, timeout=min(remaining, 10))
        except _ProtocolError:
            if time.monotonic() >= deadline:
                break
            raise LoginError(f"Cannot poll the sign-in relay; {_HINT}.") from None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        code = reply.get("code")
        if len(reply) == 1 and isinstance(code, str) and CODE_RE.fullmatch(code):
            return code
        if reply != {"status": "pending"}:
            raise LoginError(f"Invalid reply from the sign-in relay; {_HINT}.")
        time.sleep(min(1, remaining))
    raise LoginError(f"Sign-in timed out after five minutes; {_HINT}.")


def _valid_refresh(token):
    return isinstance(token, str) and re.fullmatch(r"[ -~]+", token) is not None


def _finite_number(value):
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def _usable_access(session):
    access = session.get("access_token")
    # Older files only recorded expires_at and used a fixed 60-second margin.
    lifetime = session.get("expires_in", _DEFAULT_LIFETIME)
    return (isinstance(access, str) and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", access) is not None
            and _finite_number(session.get("expires_at")) and _finite_number(lifetime) and lifetime > 0
            and time.time() + min(60, lifetime / 4) < session["expires_at"])


def _exchange(config, fields):
    started = time.time()
    reply = _post(config["tokenUrl"], {"client_id": config["clientId"], **fields})
    if not _valid_refresh(reply.get("refresh_token")):
        raise _ProtocolError
    session = {"refresh_token": reply["refresh_token"], "binding": config}
    kind, lifetime = reply.get("token_type", "Bearer"), reply.get("expires_in", _DEFAULT_LIFETIME)
    if isinstance(kind, str) and kind.lower() == "bearer" and _finite_number(lifetime):
        pair = {**session, "access_token": reply.get("access_token"), "expires_at": started + lifetime,
                "expires_in": lifetime}
        if _usable_access(pair):
            return pair
    # The provider may already have consumed the old refresh token.
    return session


def _verify_account(config, token):
    request = Request(config["publicBaseUrl"] + "/v1/whoami", headers={"Authorization": "Bearer " + token})
    try:
        with _HTTP.open(request, timeout=10) as response:
            _json_object(response)
        return
    except HTTPError as error:
        error.close()
        if error.code in (401, 403):
            raise LoginError("The provider signed you in, but brain did not accept that account for this client.") from None
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    raise LoginError("The provider signed you in, but the sign-in could not be verified with brain.")


def login(config):
    if config is None:
        raise LoginError("Sign-in is not configured; set BRAIN_LOGIN_CONFIG.")
    verifier = secrets.token_urlsafe(32)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    redirect = config["publicBaseUrl"] + "/signin/callback"
    query = urlencode({"client_id": config["clientId"], "redirect_uri": redirect, "response_type": "code",
                       "scope": " ".join(config["scopes"]), "state": state,
                       "code_challenge": challenge, "code_challenge_method": "S256"})
    endpoint = urlsplit(config["authorizationUrl"])
    link = endpoint._replace(query=(endpoint.query + "&" if endpoint.query else "") + query).geturl()
    print("Open this link to sign in:")
    print(link)
    print("Confirm in your browser only if it shows this code:")
    print(confirmation_code(state), flush=True)
    code = _poll(config["publicBaseUrl"] + "/signin/poll", state, time.monotonic() + TTL)
    # Keep an existing session usable while the user is away at the browser.
    with _locked() as path:
        try:
            session = _exchange(config, {"grant_type": "authorization_code", "code": code,
                                         "redirect_uri": redirect, "code_verifier": verifier})
            if "access_token" not in session:
                raise _ProtocolError
        except _ProtocolError:
            raise LoginError(f"Provider did not issue usable tokens; {_HINT}.") from None
        _verify_account(config, session["access_token"])
        _save(path, session)
    print("Signed in.")


def signed_in():
    """Whether a sign-in is stored here, one that has ended included: only `brain logout`
    lets the static token, another author, take its place."""
    with _locked() as path:
        try:
            return _read(path) is not None
        except (ValueError, RecursionError):
            raise LoginError(f"Cannot read the stored sign-in; {_HINT}.") from None


def access_token(config):
    """Obtain a bearer for one API call, refreshing a rotating pair at most once."""
    if config is None:
        raise LoginError("Sign-in is not configured; set BRAIN_LOGIN_CONFIG and run brain login.")
    with _locked() as path:
        try:
            saved = _read(path)
        except (ValueError, RecursionError):
            raise LoginError(f"Cannot read the stored sign-in; {_HINT}.") from None
        if saved is None:
            raise LoginError("Not signed in; run brain login.")
        if saved.get("binding") != config:
            raise LoginError(f"Sign-in configuration has changed; {_HINT}.")
        if not _valid_refresh(saved.get("refresh_token")):
            raise LoginError(f"The stored sign-in has ended; {_HINT}, or brain logout to go on without it.")
        if _usable_access(saved):
            return saved["access_token"]
        # The old token stays until the provider has given a new one or refused:
        # sent twice after all, it ends the session that forgetting it loses too.
        try:
            session = _exchange(config, {"grant_type": "refresh_token", "refresh_token": saved["refresh_token"]})
            _save(path, session)
        except _NotDecided:
            raise LoginError("Cannot reach the sign-in provider; you are still signed in, so try again.") from None
        except (_ProtocolError, OSError):
            with suppress(OSError):  # a full disk: the provider then refuses the old token next time
                _save(path, {"binding": config})
            raise LoginError(f"Could not refresh the sign-in; {_HINT}, or brain logout to go on without it.") from None
        if not _usable_access(session):
            raise LoginError(f"Provider returned no usable access token; try the command again or {_HINT}.")
        return session["access_token"]


def logout():
    with _locked() as path:
        for leftover in path.parent.glob(".login-*"):
            try:
                _forget(leftover)  # unlink the entry itself, even if it's a symlink
            except IsADirectoryError:
                continue
        try:
            saved = _read(path)
        except LoginError as refused:
            try:
                _forget(path)
            except OSError as error:
                raise LoginError(f"{refused} Could not remove it: {error.strerror}.") from None
            raise
        except (OSError, ValueError, RecursionError):
            _forget(path)
            raise LoginError("Signed out locally; could not read the token for provider revocation.") from None
        if saved is None:
            print("Not signed in.")
            return
        # Local deletion is unconditional, even when configuration or the
        # provider has gone away, and even if revocation is interrupted.
        _forget(path)
        try:
            config = settings()
        except LoginError:
            config = None
        if config is None or config != saved.get("binding"):
            print("Signed out locally; provider revocation was not attempted (configuration missing or changed).")
            return
        if "refresh_token" not in saved:
            print("Signed out; the sign-in had ended.")
            return
        if config["revocationUrl"] is None:
            print("Signed out locally; no revocation endpoint is configured.")
            return
        if not _valid_refresh(saved.get("refresh_token")):
            raise LoginError("Signed out locally; no usable token for provider revocation.")
        try:
            _post(config["revocationUrl"], {"client_id": config["clientId"], "token": saved["refresh_token"],
                                           "token_type_hint": "refresh_token"}, want_json=False)
        except _ProtocolError:
            raise LoginError("Signed out locally, but provider revocation failed.") from None
    print("Signed out and revoked the provider token.")
