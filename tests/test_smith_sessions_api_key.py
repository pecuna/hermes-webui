"""Scoped machine authentication, independent from browser sessions."""
import hashlib
import io
import json
from email.message import Message
from types import SimpleNamespace
from unittest.mock import patch

from api import auth, config

KEY = "test-only-" + "a" * 43


def handler(path="/api/sessions/active", method="GET", key=KEY):
    headers = Message()
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    h = SimpleNamespace(headers=headers, command=method, wfile=io.BytesIO(), client_address=("127.0.0.1", 1))
    h.send_response = lambda status: setattr(h, "status", status)
    h.send_header = lambda *args: None
    h.end_headers = lambda: None
    return h, SimpleNamespace(path=path, query="")


def store(tmp_path, key=KEY):
    p = tmp_path / "sessions-api-key.json"
    p.write_text(json.dumps({"version": 1, "key_sha256": hashlib.sha256(key.encode()).hexdigest(), "profile": "default"}))
    p.chmod(0o600)
    return p


def test_bearer_key_authorizes_sessions_without_cookie(tmp_path):
    store(tmp_path)
    h, p = handler()
    with patch.object(config, "STATE_DIR", tmp_path), patch.object(auth, "is_auth_enabled", return_value=True), patch.object(auth, "ensure_trusted_auth_session", return_value=None):
        assert auth.check_auth(h, p) is True
        assert getattr(h, "sessions_api_profile", None) == "default"


def test_missing_verifier_never_makes_endpoint_public(tmp_path):
    h, parsed = handler(key=None)
    with patch.object(config, "STATE_DIR", tmp_path), patch.object(auth, "is_auth_enabled", return_value=False):
        assert auth.check_auth(h, parsed) is False
        assert h.status == 401


def test_configured_key_cannot_be_bypassed_by_disabled_browser_auth(tmp_path):
    store(tmp_path)
    h, p = handler(key=None)
    with patch.object(config, "STATE_DIR", tmp_path), patch.object(auth, "is_auth_enabled", return_value=False):
        assert auth.check_auth(h, p) is False
        assert h.status == 401


import os
from pathlib import Path
import pytest


@pytest.mark.parametrize("path,method", [
    ("/api/settings", "GET"), ("/api/session/new", "POST"),
    ("/api/sessions/active", "POST"), ("/api/sessions/active", "DELETE"),
    ("/api/auth/status", "GET"), ("/api/sessions/active/", "GET"),
])
def test_key_cannot_authorize_other_routes_or_methods(tmp_path, path, method):
    store(tmp_path)
    h, p = handler(path=path, method=method)
    with patch.object(config, "STATE_DIR", tmp_path):
        assert auth.check_auth(h, p) is False
        assert h.status == 403


@pytest.mark.parametrize("query", ["all_profiles=1", "all_profiles=0", "profile=other", "all_profiles=&all_profiles=1"])
def test_key_cannot_expand_profile_scope(tmp_path, query):
    store(tmp_path)
    h, p = handler()
    p.query = query
    with patch.object(config, "STATE_DIR", tmp_path):
        assert auth.check_auth(h, p) is False
        assert h.status == 403


@pytest.mark.parametrize("key", ["wrong-" + "x" * 43, "", "x" * 1000, "with space", "☃" * 32])
def test_bad_key_is_rejected_even_when_browser_auth_disabled(tmp_path, key):
    store(tmp_path)
    h, p = handler(key=key)
    with patch.object(config, "STATE_DIR", tmp_path), patch.object(auth, "is_auth_enabled", return_value=False):
        assert auth.check_auth(h, p) is False
        assert h.status == 401


@pytest.mark.parametrize("damage", ["missing", "corrupt", "public", "symlink", "revoked"])
def test_unusable_verifier_rejects_key(tmp_path, damage):
    p = store(tmp_path)
    if damage == "missing":
        p.unlink()
    elif damage == "corrupt":
        p.write_text("{no")
    elif damage == "public":
        p.chmod(0o644)
    elif damage == "symlink":
        saved = tmp_path / "saved.json"
        p.rename(saved)
        p.symlink_to(saved)
    elif damage == "revoked":
        p.write_text('{"version":1,"revoked":true}')
    h, parsed = handler()
    with patch.object(config, "STATE_DIR", tmp_path), patch.object(auth, "is_auth_enabled", return_value=False):
        assert auth.check_auth(h, parsed) is False
        assert h.status == 401


def test_duplicate_authorization_rejected(tmp_path):
    store(tmp_path)
    h, p = handler()
    h.headers["Authorization"] = "Bearer " + KEY
    with patch.object(config, "STATE_DIR", tmp_path):
        assert auth.check_auth(h, p) is False
        assert h.status == 401


def test_keepalive_request_does_not_inherit_key_profile(tmp_path):
    from api.observability_auth import check_api_key
    store(tmp_path)
    h, parsed = handler()
    with patch.object(config, "STATE_DIR", tmp_path):
        assert check_api_key(h, parsed) is True
        del h.headers["Authorization"]
        check_api_key(h, parsed)
        assert getattr(h, "sessions_api_profile", None) is None


def test_key_rotation_and_revocation_are_immediate(tmp_path):
    from api.observability_auth import configure, main
    p = store(tmp_path)
    new_key = "new-test-" + "z" * 43
    with patch.object(config, "STATE_DIR", tmp_path):
        configure(p, new_key, "default")
        old, parsed = handler()
        assert auth.check_auth(old, parsed) is False
        new, parsed = handler(key=new_key)
        assert auth.check_auth(new, parsed) is True
        main(["--state-dir", str(tmp_path), "revoke"])
        new, parsed = handler(key=new_key)
        assert auth.check_auth(new, parsed) is False


def test_cli_generate_set_status_and_no_plaintext_storage(tmp_path, capsys):
    from api.observability_auth import main
    secret = tmp_path / "client.key"
    args = ["--state-dir", str(tmp_path)]
    assert main(args + ["generate", "--output", str(secret)]) == 0
    token = secret.read_text().strip()
    verifier = tmp_path / "sessions-api-key.json"
    assert token not in verifier.read_text()
    assert len(token) >= 40
    assert secret.stat().st_mode & 0o777 == 0o600
    assert verifier.stat().st_mode & 0o777 == 0o600
    assert token not in capsys.readouterr().out
    main(args + ["status"])
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    main(args + ["set", "--key-file", str(secret), "--profile", "client"])
    assert json.loads(verifier.read_text())["profile"] == "client"
    # Accidental overwrite must fail without rotating the installed verifier.
    saved = verifier.read_bytes()
    with pytest.raises(SystemExit):
        main(args + ["generate", "--output", str(secret)])
    assert verifier.read_bytes() == saved
    assert token not in capsys.readouterr().err


def test_key_profile_ignores_browser_profile_cookie(tmp_path):
    from api import routes
    from tests.test_smith_sessions_active_api import _FakeHandler, _parsed
    store(tmp_path)
    h, parsed = handler()
    h.headers["Cookie"] = "hermes_profile=other"
    with patch.object(config, "STATE_DIR", tmp_path):
        assert auth.check_auth(h, parsed) is True
    out = _FakeHandler()
    out.sessions_api_profile = h.sessions_api_profile
    with patch.object(routes, "_sessions_active_index_rows", return_value=[
        {"session_id": "ours", "profile": "default"},
        {"session_id": "theirs", "profile": "other"},
    ]), patch.object(routes, "SESSIONS", {}), patch.object(routes, "_sessions_active_journal_open_turns", return_value={}):
        assert routes._handle_sessions_active_api(out, _parsed("/api/sessions/active", include="all"))
    assert [r["session_id"] for r in out.payload()["sessions"]] == ["ours"]


def test_real_http_bearer_rotation_revocation_scope(test_server):
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    from tests._pytest_port import BASE
    from api.observability_auth import configure, main
    root = Path(os.environ["HERMES_WEBUI_TEST_STATE_DIR"])
    p = root / "sessions-api-key.json"
    saved = p.read_bytes() if p.exists() else None

    def call(path="/api/sessions/active", method="GET", key=KEY):
        headers = {"Authorization": "Bearer " + key} if key else {}
        req = Request(BASE + path, headers=headers, method=method)
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        configure(p, KEY)
        status, body = call()
        assert status == 200
        assert body["active_profile"] == "default"
        assert "sessions" in body
        assert call("/api/sessions/active?include=sideways")[0] == 400
        assert call(key=None)[0] == 401
        assert call(key="wrong" + "x" * 40)[0] == 401
        assert call("/api/settings")[0] == 403
        assert call(method="POST")[0] == 403
        assert call("/api/sessions/active?all_profiles=1")[0] == 403
        new = "rotated-" + "y" * 43
        configure(p, new)
        assert call()[0] == 401
        assert call(key=new)[0] == 200
        main(["--state-dir", str(root), "revoke"])
        assert call(key=new)[0] == 401
        assert call(key=None)[0] == 401
    finally:
        if saved is None:
            p.unlink(missing_ok=True)
        else:
            p.write_bytes(saved)
            p.chmod(0o600)


def test_http_reads_serving_worker_registry_not_reader_process(tmp_path):
    """Real HTTP through production Handler; an explicitly seeded test worker."""
    import threading
    import time
    from urllib.request import Request, urlopen
    from server import Handler, QuietHTTPServer
    from api import routes
    from tests.test_smith_sessions_active_api import _make_session
    store(tmp_path)
    started = time.time() - 30
    session = _make_session("worker-live", active_stream_id="worker-stream", pending_started_at=started, profile="default")
    runs = {"worker-stream": {"session_id": "worker-live", "stream_id": "worker-stream", "started_at": started, "phase": "running"}}
    with patch.object(config, "STATE_DIR", tmp_path), patch.object(routes, "SESSIONS", {"worker-live": session}), patch.object(routes, "ACTIVE_RUNS", runs), patch.object(routes, "_sessions_active_journal_open_turns", return_value={}):
        srv = QuietHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=srv.serve_forever, daemon=True)
        worker.start()
        try:
            req = Request(f"http://127.0.0.1:{srv.server_port}/api/sessions/active", headers={"Authorization": "Bearer " + KEY})
            with urlopen(req, timeout=10) as response:
                assert response.status == 200
                body = json.load(response)
            assert body["total"] == body["responding_count"] == 1
            row = body["sessions"][0]
            assert row["session_id"] == "worker-live"
            assert row["is_responding"] is True
            assert row["run_phase"] == "running"
            assert row["started_responding_at_ts"] == started
            assert row["started_responding_at"] is not None
        finally:
            srv.shutdown()
            srv.server_close()
            worker.join(timeout=5)
