"""A throwaway PostgreSQL cluster and a brain service on a free port, for
tests that need the real database: row-level security, triggers and the
change feed only exist there.

Needs initdb and pg_ctl on PATH, with pgvector (brain/flake.nix's dev shell,
or the check in brain/nix/tests.nix).
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import brain_cli  # noqa: E402
import brain_server  # noqa: E402

# The tests may themselves run under an agent harness: each says for itself who acts.
for name in ("BRAIN_AGENT", *brain_cli.HARNESS_MARKS):
    os.environ.pop(name, None)

# The tags that hide a record here, as a deployment would configure them.
# Every other tag in the tests is free: brain's code names only log, the
# memory log's (brain_server.LOG_TAG).
HIDING = {"prv": "the owner and the agents", "own": "the owner", "roam": "the owner and the note reader",
          "log": "the owner and the agents"}
TOKENS = {
    "owner": {"actor": {"kind": "person", "name": "Yanni"}, "clearance": ["prv", "own", "roam", "log"],
              "trust": "owner"},
    "agents": {"actor": {"kind": "agent", "name": "agents@test"}, "clearance": ["prv", "log"], "trust": "agent"},
    "laptop": {"actor": {"kind": "person", "name": "Yanni"}, "clearance": [], "trust": "owner"},
    "chatbots": {"actor": {"kind": "agent", "name": "chatbots@test"}, "clearance": [], "trust": "agent"},
    "projector": {"actor": {"kind": "agent", "name": "edwind@test"},
                  "clearance": ["prv", "own", "roam", "log"], "trust": "owner", "projector": True},
    "reader": {"actor": {"kind": "agent", "name": "edwind@test"},
               "clearance": ["prv", "own", "roam", "log"], "trust": "external", "readOnly": True},
    "notes-reader": {"actor": {"kind": "agent", "name": "edwind@test"},
                     "clearance": ["roam"], "trust": "external", "readOnly": True},
    "tasks": {"actor": {"kind": "person", "name": "Yanni"}, "clearance": ["prv"], "trust": "owner", "tasks": True},
    "notes": {"actor": {"kind": "person", "name": "Yanni"}, "clearance": ["prv"], "trust": "owner", "notes": True},
    "agent-notes": {"actor": {"kind": "agent", "name": "agents@test"},
                    "clearance": ["prv"], "trust": "agent", "notes": True},
    "reviews": {"actor": {"kind": "agent", "name": "reviewer@test"}, "clearance": ["prv"], "trust": "agent",
                "reviews": True},
    "acknowledge": {"actor": {"kind": "person", "name": "Yanni"}, "clearance": ["prv"], "trust": "owner",
                    "acknowledge": True},
    "wiki": {"actor": {"kind": "agent", "name": "wiki@test"}, "clearance": [], "trust": "external", "readOnly": True},
}


def secret(label):
    return f"{label}-token-for-the-tests-only-0123456789"


@pytest.fixture(scope="session")
def cluster():
    if not shutil.which("initdb"):
        pytest.skip("initdb is not on PATH")
    root = Path(tempfile.mkdtemp(prefix="brain-test-"))
    data, sockets = root / "data", root / "run"
    sockets.mkdir()
    # C.UTF-8 knows letters and capitals beyond ASCII, as a deployment's locale should; plain C does not.
    subprocess.run(["initdb", "-D", data, "-U", "postgres", "--auth=trust", "-E", "UTF8",
                    "--locale=C.UTF-8"], check=True, capture_output=True)
    subprocess.run(["pg_ctl", "-D", data, "-l", root / "log", "-w", "start", "-o",
                    f"-c listen_addresses='' -c unix_socket_directories={sockets} -c fsync=off"],
                   check=True, capture_output=True)

    def psql(sql, db="postgres"):
        subprocess.run(["psql", "-h", sockets, "-U", "postgres", "-d", db, "-X", "-v", "ON_ERROR_STOP=1",
                        "-qc", sql], check=True, capture_output=True)

    psql("CREATE ROLE brain LOGIN")
    psql("CREATE DATABASE brain OWNER brain")
    psql("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db="brain")
    try:
        yield {"root": root, "sockets": sockets, "psql": psql}
    finally:
        subprocess.run(["pg_ctl", "-D", data, "-m", "immediate", "stop"], capture_output=True)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="session")
def service_config(cluster):
    tokens = {}
    for label, token in TOKENS.items():
        path = cluster["root"] / f"{label}.token"
        path.write_text(secret(label))
        tokens[label] = {**token, "file": str(path)}
    config = {
        "listen": {"address": "127.0.0.1", "port": 0},
        "database": f"host={cluster['sockets']} dbname=brain user=brain",
        "migrations": str(SRC / "migrations"),
        "hiding": HIDING,
        "tokens": tokens,
    }
    brain_server.migrate(config)
    return config


@contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join()


@pytest.fixture(scope="session")
def service(service_config):
    with brain_server.make_server(service_config) as server, serving(server) as url:
        yield url


@pytest.fixture(scope="module")
def module_api(cluster, service_config, request):
    """As api, on a database and service of the test module's own: for tests
    that need to know what the memory log holds, which the session's shared
    database does not tell them."""
    db = "brain_" + request.module.__name__.rpartition(".")[2]
    cluster["psql"](f"CREATE DATABASE {db} OWNER brain")
    cluster["psql"]("CREATE EXTENSION ltree; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm", db=db)
    config = {**service_config, "database": f"host={cluster['sockets']} dbname={db} user=brain"}
    brain_server.migrate(config)
    with brain_server.make_server(config) as server, serving(server) as url:
        yield client(url, config)


def client(url, config=None):
    class Api:
        def __call__(self, method, path, **kwargs):
            return request(url, method, path, **kwargs)

        def ok(self, method, path, **kwargs):
            response = request(url, method, path, **kwargs)
            assert 200 <= response.status < 300, (response.status, response.body)
            return response.json() if response.body else None

    api = Api()
    api.url, api.config = url, config
    return api


class Response:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        return json.loads(self.body)


def request(url, method, path, *, token="owner", body=None, headers=None, basic=False, raw=None):
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    req = urllib.request.Request(url + path, data=data, method=method)
    if token:
        if basic:
            pair = base64.b64encode(f"yanni:{secret(token)}".encode()).decode()
            req.add_header("Authorization", f"Basic {pair}")
        else:
            req.add_header("Authorization", f"Bearer {secret(token)}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=60) as response:  # the service gives up after 30
            return Response(response.status, response.headers, response.read())
    except urllib.error.HTTPError as error:
        return Response(error.code, error.headers, error.read())


@pytest.fixture
def api(service):
    """api(method, path, ...) -> Response; .ok(...) asserts a 2xx and returns the JSON."""
    return client(service)

