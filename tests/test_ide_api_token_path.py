"""IDE API session token: it must not be obtainable through an unauthenticated request.

Finding 4 of the research-archive audit (security/audits/osiris-research-archive---flagged-vulnerabilities.json):
GET / substituted the live session token into the console's index.html. Static files are served without
a token, and on Android every app shares the loopback interface, so any app could read the page, take the
token and call every /api/ route -- including the WorkspaceStore routes, which run with the Supabase
service key.

The token now lives only in $OSIRIS_HOME/ide_session.token (0600), and the console asks the operator to
paste it. These tests need neither dnalang nor osiris-governance, so they run on every substrate and every
supported Python version (tests/test_ide_api.py is skipped without those packages).
"""

import http.client
import json
import os
import stat
import threading
from pathlib import Path

import pytest

from osiris_cli import ide_api
from osiris_cli.workspace_store import PROJECT_REF, WorkspaceStore

# Consoles from before this change carry this placeholder and expected the server to fill it in.
LEGACY_PLACEHOLDER = "__OSIRIS_SESSION_TOKEN__"
LEGACY_INDEX = f'<!doctype html><meta name="osiris-api-token" content="{LEGACY_PLACEHOLDER}"><script src="app.js"></script>'

# Every route, plus one concrete path for each of the two pattern routes the handler matches by regex.
ALL_ROUTES = sorted(ide_api.ROUTES) + [("GET", "/api/v1/tasks/graph/graph-0123456789ab"),
                                       ("POST", "/api/v1/tasks/node/n1/approve")]
STORE_ROUTES = [("GET", "/api/v1/store/projects", None),
                ("POST", "/api/v1/store/projects", {"name": "stolen", "description": ""}),
                ("POST", "/api/v1/store/project", {"project_id": "00000000-0000-4000-8000-000000000001"}),
                ("POST", "/api/v1/store/tasks", {"project_id": "00000000-0000-4000-8000-000000000001", "title": "x"}),
                ("POST", "/api/v1/agents/task", {"objective": "x", "project_id": "00000000-0000-4000-8000-000000000001"})]


class Tripwire:
    """Stands in for Backend. Touching any attribute means a request got past the token check."""

    def __init__(self):
        self.touched = []

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError(f"backend.{name} was reached without a valid token")


class RecordingSupabase:
    """PostgREST stand-in that records every call it receives."""

    def __init__(self):
        self.calls = []
        self.rows = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url))
        if method == "POST" and url.endswith("/osiris_projects"):
            row = {"id": f"00000000-0000-4000-8000-{len(self.rows) + 1:012d}", **json.loads(body),
                   "archived": False, "created_at": "2026-11-30T00:00:00Z"}
            self.rows.append(row)
            return [row]
        if method == "GET" and "/osiris_projects?select=" in url:
            return list(self.rows)
        return []


def write_console(directory):
    directory.mkdir()
    (directory / "index.html").write_text(LEGACY_INDEX, encoding="utf-8")
    (directory / "app.js").write_text("// console script", encoding="utf-8")
    return str(directory)


def start(backend, console_dir, token_file):
    httpd, token = ide_api.serve(backend, port=0, console_dir=console_dir, token_file=token_file)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1], token


def stop(httpd):
    httpd.shutdown()
    httpd.server_close()


def request(port, method, path, *, headers=None, body=None, host=None):
    """One request as any local process could send it: the Host header passes the DNS-rebinding check."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    h = {"Host": host or f"127.0.0.1:{port}"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    payload = r.read()
    head = f"{r.status} {r.reason}\n" + "\n".join(f"{k}: {v}" for k, v in r.getheaders())
    conn.close()
    return r.status, payload, head


@pytest.fixture(scope="module")
def tripwire_server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ide_token_path")
    backend = Tripwire()
    httpd, port, token = start(backend, write_console(tmp / "console"), str(tmp / "home" / "ide_session.token"))
    yield {"port": port, "token": token, "backend": backend}
    stop(httpd)


@pytest.fixture
def console_server(tmp_path, monkeypatch):
    """The real Backend with a WorkspaceStore, its token file at the default location under $OSIRIS_HOME."""
    home = tmp_path / "osiris_home"
    monkeypatch.setenv("OSIRIS_HOME", str(home))
    supabase = RecordingSupabase()
    store = WorkspaceStore(f"https://{PROJECT_REF}.supabase.co", "test-service-key", http=supabase)
    backend = ide_api.Backend(gateway_factory=lambda: None, slice_receipts=str(tmp_path / "slice.jsonl"),
                              examples_dir=str(tmp_path), store_factory=lambda: store)
    httpd, port, token = start(backend, write_console(tmp_path / "console"), ide_api.default_token_file())
    yield {"port": port, "token": token, "home": home, "supabase": supabase}
    stop(httpd)


# ── (1) unauthenticated responses never carry the token ──
@pytest.mark.parametrize("path", ["/", "/index.html", "/app.js", "/missing.html", "/../index.html",
                                  "/api/v1/meta", "/api/v1/store/projects"])
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_unauthenticated_get_never_returns_the_token(tripwire_server, path, host):
    port, token = tripwire_server["port"], tripwire_server["token"]
    status, payload, head = request(port, "GET", path, host=f"{host}:{port}")
    assert status in (200, 401, 404), (status, payload)
    assert token.encode() not in payload
    assert token not in head
    assert tripwire_server["backend"].touched == []


def test_console_page_is_served_verbatim(tripwire_server):
    """The legacy placeholder comes back untouched: nothing is substituted into static files any more."""
    status, page, _ = request(tripwire_server["port"], "GET", "/")
    assert status == 200 and page == LEGACY_INDEX.encode()


# ── (2) /api/ requests without the token are refused before any backend code runs ──
@pytest.mark.parametrize("method,path", ALL_ROUTES, ids=[f"{m} {p}" for m, p in ALL_ROUTES])
def test_api_route_refuses_requests_without_the_token(tripwire_server, method, path):
    port, token = tripwire_server["port"], tripwire_server["token"]
    wrong = ("x" if token[0] != "x" else "y") + token[1:]
    for creds in ({}, {"X-OSIRIS-Token": ""}, {"X-OSIRIS-Token": wrong}, {"X-OSIRIS-Token": token[:-1]},
                  {"X-Session-Token": wrong}, {"Authorization": f"Bearer {wrong}"}, {"Authorization": token}):
        status, payload, _ = request(port, method, path, headers=creds, body={} if method == "POST" else None)
        assert status == 401, (creds.keys(), status, payload)
        assert json.loads(payload)["error"]["kind"] == "TOKEN_REQUIRED"
        assert token.encode() not in payload
    assert tripwire_server["backend"].touched == []


def test_store_routes_refuse_requests_without_the_token(console_server):
    """The audit's impact path: no unauthenticated request reaches the service-key WorkspaceStore."""
    port = console_server["port"]
    for method, path, body in STORE_ROUTES:
        status, payload, _ = request(port, method, path, body=body)
        assert status == 401 and json.loads(payload)["error"]["kind"] == "TOKEN_REQUIRED", (path, payload)
    assert console_server["supabase"].calls == []


# ── (3) the console works through the new token path ──
def test_console_works_with_the_token_from_the_token_file(console_server):
    port, token, home = console_server["port"], console_server["token"], console_server["home"]

    # The console's page and script load without a token, and neither carries one.
    for path in ("/", "/app.js"):
        status, payload, _ = request(port, "GET", path)
        assert status == 200 and token.encode() not in payload

    # The operator reads the token from $OSIRIS_HOME/ide_session.token, which only this user can read.
    token_file = home / "ide_session.token"
    assert ide_api.default_token_file() == str(token_file.resolve())
    if os.name == "posix":
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    pasted = token_file.read_text(encoding="utf-8")
    assert pasted == token

    # With the pasted token the console's requests succeed, as a same-origin fetch sends them.
    auth = {"X-OSIRIS-Token": pasted, "Origin": f"http://127.0.0.1:{port}"}
    status, meta, _ = request(port, "GET", "/api/v1/meta", headers=auth)
    assert status == 200 and json.loads(meta)["api_version"] == ide_api.API_VERSION
    status, created, _ = request(port, "POST", "/api/v1/store/projects", headers=auth,
                                 body={"name": "Token path", "description": "console flow"})
    assert status == 200 and json.loads(created)["project"]["name"] == "Token path"
    status, listed, _ = request(port, "GET", "/api/v1/store/projects", headers=auth)
    assert status == 200 and [p["name"] for p in json.loads(listed)["projects"]] == ["Token path"]
    assert len(console_server["supabase"].calls) == 2
    assert not any(token.encode() in body for body in (meta, created, listed))


# ── where the token file goes, and refusing to start when it would not be private ──
def test_default_token_file_follows_osiris_home(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "state"))
    assert ide_api.default_token_file() == str((tmp_path / "state").resolve() / "ide_session.token")
    monkeypatch.delenv("OSIRIS_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert ide_api.default_token_file() == str((Path.home() / ".osiris").resolve() / "ide_session.token")


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_refuses_to_start_when_the_token_file_would_not_be_private(tmp_path, monkeypatch):
    real_open = os.open

    def open_like_shared_storage(path, flags, mode=0o777, *args, **kwargs):
        fd = real_open(path, flags, mode, *args, **kwargs)
        os.fchmod(fd, 0o660)  # Android shared storage reports group access whatever mode was requested
        return fd

    token_dir = tmp_path / "shared"
    monkeypatch.setattr(ide_api.os, "open", open_like_shared_storage)
    with pytest.raises(PermissionError, match="readable by other users or apps"):
        ide_api.serve(Tripwire(), port=0, token="t" * 43, token_file=str(token_dir / "ide_session.token"))
    monkeypatch.undo()
    assert list(token_dir.iterdir()) == []  # neither the token file nor its temporary file is left behind


def test_main_refuses_an_empty_token_file():
    with pytest.raises(SystemExit) as exc:
        ide_api.main(["--token-file", ""])
    assert exc.value.code == 2
