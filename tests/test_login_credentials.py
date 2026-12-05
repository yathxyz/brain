"""Rotation and filesystem failures, with a deterministic provider clock."""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

import brain_login
from conftest import SRC


@pytest.fixture
def local(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    base = "https://example.invalid"
    config = {"publicBaseUrl": base, "clientId": "terminal", "scopes": ["brain"],
              "authorizationUrl": base + "/authorize", "tokenUrl": base + "/token", "revocationUrl": base + "/revoke"}
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps(config))
    monkeypatch.setenv("BRAIN_LOGIN_CONFIG", str(settings))
    path = tmp_path / "brain" / "login.json"
    path.parent.mkdir(mode=0o700)
    path.touch(mode=0o600)
    # First-commit format: no lifetime recorded. At t=1000 this enters its 60s margin.
    path.write_text(json.dumps({"binding": config, "access_token": "old.access", "refresh_token": "old-refresh",
                                "expires_at": 1060}))
    state = SimpleNamespace(path=path, config=config, now=1000, replies=[], refreshes=[], revoked=[])
    monkeypatch.setattr(brain_login, "time", SimpleNamespace(time=lambda: state.now))

    def post(url, fields, *, want_json=True):
        if url == config["revocationUrl"]:
            assert not want_json
            state.revoked.append(fields["token"])
            return
        assert url == config["tokenUrl"] and fields["grant_type"] == "refresh_token"
        state.refreshes.append(fields["refresh_token"])
        delay, reply = state.replies.pop(0)
        state.now += delay
        return reply

    monkeypatch.setattr(brain_login, "_post", post)
    return state


@pytest.mark.parametrize(("access", "delay"), [
    ({}, 0), ({"access_token": "bad\ntoken"}, 0), ({"access_token": "a", "token_type": "id_token"}, 0),
    ({"access_token": "a", "expires_in": "900"}, 0), ({"access_token": "a", "expires_in": False}, 0),
    ({"access_token": "a", "expires_in": 4}, 3), ({"access_token": "a", "expires_in": 4}, 5),
])
def test_rotated_refresh_survives_unusable_access(local, access, delay):
    local.replies = [(delay, {**access, "refresh_token": "rotated"}),
                     (0, {"access_token": "recovered", "refresh_token": "next"})]
    with pytest.raises(brain_login.LoginError, match="usable access token"):
        brain_login.access_token(local.config)
    assert local.refreshes == ["old-refresh"]  # No immediate retry or stale bearer.
    assert brain_login.access_token(local.config) == "recovered"
    assert local.refreshes == ["old-refresh", "rotated"]


def test_logout_revokes_rotated_token_even_without_access(local):
    local.replies = [(0, {"refresh_token": "rotated"})]
    with pytest.raises(brain_login.LoginError):
        brain_login.access_token(local.config)
    brain_login.logout()
    assert not local.path.exists() and local.revoked == ["rotated"]


@pytest.mark.parametrize(("lifetime", "refresh_after"), [({}, 840), ({"expires_in": 40}, 30)])
def test_refresh_margin_and_default_lifetime(local, lifetime, refresh_after):
    local.now = 999
    assert brain_login.access_token(local.config) == "old.access"
    local.now = 1000
    local.replies = [(0, {"access_token": "first", "refresh_token": "r1", **lifetime}),
                     (0, {"access_token": "second", "refresh_token": "r2"})]
    assert brain_login.access_token(local.config) == "first"
    local.now += refresh_after - 0.1
    assert brain_login.access_token(local.config) == "first"
    local.now = 1000 + refresh_after
    assert brain_login.access_token(local.config) == "second"
    assert local.refreshes == ["old-refresh", "r1"]


@pytest.mark.parametrize("kind", ["group-readable", "other-executable", "foreign-owner", "symlink"])
def test_refuses_unsafe_credentials(local, monkeypatch, kind):
    path = local.path
    if kind == "group-readable":
        path.chmod(0o640)
    elif kind == "other-executable":
        path.chmod(0o601)
    elif kind == "foreign-owner":
        # Only the credential descriptor's owner differs, not the state directory's.
        info = path.stat()
        monkeypatch.setattr(os, "fstat", lambda fd: SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1))
    else:
        path.symlink_to(path.rename(path.with_name("target")))
    with pytest.raises(brain_login.LoginError) as refused:
        brain_login.access_token(local.config)
    assert str(path) in str(refused.value) and not local.refreshes


def test_refuses_fifo_without_waiting_for_a_writer(local):
    local.path.unlink()
    os.mkfifo(local.path, 0o600)
    script = ("import brain_login as b\ntry: b.access_token(b.settings())\n"
              "except b.LoginError as error: print(error)")
    result = subprocess.run([sys.executable, "-c", script], cwd=SRC, text=True, capture_output=True, check=True, timeout=5)
    assert str(local.path) in result.stdout and "regular file" in result.stdout


@pytest.mark.parametrize("saved_kind", ["missing", "symlink", "directory"])
def test_logout_unlinks_leftovers_without_following_symlinks(local, saved_kind):
    directory = local.path.parent
    target = local.path.rename(directory.parent / "keep")
    original = target.read_bytes()
    (directory / ".login-orphan").write_bytes(b"orphan")
    (directory / ".login-link").symlink_to(target)
    if saved_kind != "missing":
        if saved_kind == "symlink":
            local.path.symlink_to(target)
        else:
            local.path.mkdir()
        with pytest.raises(brain_login.LoginError) as refused:
            brain_login.logout()
        assert str(local.path) in str(refused.value)
    else:
        brain_login.logout()
    assert not list(directory.glob(".login-*")) and not local.path.is_symlink()
    assert target.read_bytes() == original and not local.revoked
