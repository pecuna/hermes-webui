"""Smith overlay: GET /api/sessions/active — read-only active-session REST view.

Covers the projection contract:
  * one responding session is discovered through ACTIVE_RUNS + active_stream_id
  * context_used follows the ui.js context-ring rule (estimate > last_prompt,
    NEVER cumulative input_tokens) with explicit provenance
  * started_responding_at comes from pending_started_at / ACTIVE_RUNS start
  * include=recent window-filters non-responding rows
  * invalid include -> 400
  * a running session evicted from the SESSIONS memory cache is still returned
    through the sidebar index fallback
  * an OPEN turn-journal shard (writer pid alive, within cap) marks a session
    responding for callers that hold no in-process ACTIVE_RUNS/STREAMS state;
    terminal, dead-writer and over-cap open turns never do

Runs fully in-process against the isolated pytest state dir; no live server.
"""
import io
import json
import os
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode, urlparse


class _FakeHandler:
    def __init__(self):
        self.wfile = io.BytesIO()
        self.status = None
        self.sent_headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.sent_headers[key] = value

    def end_headers(self):
        pass

    def payload(self):
        raw = self.wfile.getvalue()
        return json.loads(raw.decode("utf-8")) if raw else {}


def _parsed(path, **query):
    qs = urlencode(query)
    return urlparse(f"http://testserver{path}?{qs}" if qs else f"http://testserver{path}")


def _make_session(sid, **overrides):
    from api.models import Session

    now = time.time()
    kwargs = dict(
        session_id=sid,
        title=f"session {sid}",
        workspace="/tmp",
        model="test-model",
        model_provider="test",
        created_at=now - 7200,
        updated_at=now - 60,
        messages=[{"role": "user", "content": "hi", "_ts": now - 3600}],
    )
    kwargs.update(overrides)
    return Session(**kwargs)


class SessionsActiveApiTests(unittest.TestCase):
    def setUp(self):
        from api.config import ACTIVE_RUNS, ACTIVE_RUNS_LOCK, SESSIONS, STREAMS, STREAMS_LOCK, LOCK

        with ACTIVE_RUNS_LOCK:
            self._saved_runs = dict(ACTIVE_RUNS)
            ACTIVE_RUNS.clear()
        with STREAMS_LOCK:
            self._saved_streams = dict(STREAMS)
            STREAMS.clear()
        with LOCK:
            self._saved_sessions = dict(SESSIONS)
            SESSIONS.clear()
        self._lock = LOCK

    def tearDown(self):
        from api.config import ACTIVE_RUNS, ACTIVE_RUNS_LOCK, SESSIONS, STREAMS, STREAMS_LOCK

        with ACTIVE_RUNS_LOCK:
            ACTIVE_RUNS.clear()
            ACTIVE_RUNS.update(self._saved_runs)
        with STREAMS_LOCK:
            STREAMS.clear()
            STREAMS.update(self._saved_streams)
        with self._lock:
            SESSIONS.clear()
            SESSIONS.update(self._saved_sessions)

    def _get(self, handler, **query):
        from api.routes import handle_get

        return handle_get(handler, _parsed("/api/sessions/active", **query))

    def test_responding_session_exposes_all_requested_attributes(self):
        from api.config import ACTIVE_RUNS, ACTIVE_RUNS_LOCK, SESSIONS

        now = time.time()
        session = _make_session(
            "activesess",
            active_stream_id="stream-1",
            pending_started_at=now - 90,
            context_length=200000,
            last_prompt_tokens=54321,
        )
        with self._lock:
            SESSIONS["activesess"] = session
        with ACTIVE_RUNS_LOCK:
            ACTIVE_RUNS["stream-1"] = {
                "stream_id": "stream-1",
                "session_id": "activesess",
                "started_at": now - 90,
                "phase": "running",
            }

        handler = _FakeHandler()
        self.assertTrue(self._get(handler))
        self.assertEqual(handler.status, 200)
        body = handler.payload()
        self.assertEqual(body["responding_count"], 1)
        self.assertEqual(body["total"], 1)
        row = body["sessions"][0]
        self.assertEqual(row["session_id"], "activesess")
        self.assertEqual(row["title"], "session activesess")
        self.assertEqual(row["model"], "test-model")
        self.assertTrue(row["is_responding"])
        self.assertEqual(row["run_phase"], "running")
        self.assertEqual(row["context_used_tokens"], 54321)
        self.assertEqual(row["context_used_source"], "last_prompt_tokens")
        self.assertEqual(row["context_total_tokens"], 200000)
        self.assertAlmostEqual(row["context_used_percent"], 27.2, places=1)
        self.assertIsNotNone(row["started_responding_at"])
        self.assertAlmostEqual(row["started_responding_at_ts"], now - 90, delta=2)
        self.assertIsNotNone(row["responding_duration_seconds"])
        self.assertNotIn("messages", json.dumps(row))

    def test_post_compression_estimate_wins_over_prompt_tokens(self):
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["estimatesess"] = _make_session(
                "estimatesess",
                context_length=100000,
                last_prompt_tokens=50000,
                post_compression_context_tokens_estimate=30000,
            )
        handler = _FakeHandler()
        self.assertTrue(self._get(handler, include="recent", recent_minutes="5"))
        row = handler.payload()["sessions"][0]
        self.assertEqual(row["context_used_tokens"], 30000)
        self.assertEqual(row["context_used_source"], "post_compression_context_tokens_estimate")

    def test_cumulative_input_tokens_never_reported_as_context(self):
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["cumulativesess"] = _make_session(
                "cumulativesess", input_tokens=900000, context_length=100000
            )
        handler = _FakeHandler()
        self.assertTrue(self._get(handler, include="all"))
        row = handler.payload()["sessions"][0]
        self.assertIsNone(row["context_used_tokens"])
        self.assertIsNone(row["context_used_percent"])

    def test_idle_sessions_excluded_from_default_active_view(self):
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["idlesess"] = _make_session("idlesess")
        handler = _FakeHandler()
        self.assertTrue(self._get(handler))
        body = handler.payload()
        self.assertEqual(body["total"], 0)
        self.assertEqual(body["responding_count"], 0)

    def test_recent_window_filters_stale_sessions(self):
        from api.config import SESSIONS

        now = time.time()
        with self._lock:
            SESSIONS["freshsess"] = _make_session("freshsess", updated_at=now - 120)
            SESSIONS["stalesess"] = _make_session("stalesess", updated_at=now - 90000)
        handler = _FakeHandler()
        self.assertTrue(self._get(handler, include="recent", recent_minutes="30"))
        sids = [row["session_id"] for row in handler.payload()["sessions"]]
        self.assertIn("freshsess", sids)
        self.assertNotIn("stalesess", sids)

    def test_invalid_include_returns_400(self):
        handler = _FakeHandler()
        self.assertTrue(self._get(handler, include="sideways"))
        self.assertEqual(handler.status, 400)

    def test_evicted_running_session_surfaces_via_index(self):
        from api.config import ACTIVE_RUNS, ACTIVE_RUNS_LOCK, SESSION_DIR

        now = time.time()
        index_path = Path(SESSION_DIR) / "_index.json"
        saved_index = index_path.read_text() if index_path.exists() else None
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_text(
            json.dumps(
                [
                    {
                        "session_id": "evicted-running",
                        "title": "evicted but live",
                        "model": "routed-model",
                        "model_provider": "test",
                        "profile": "default",
                        "updated_at": now - 30,
                        "context_length": 131072,
                        "last_prompt_tokens": 4096,
                        "active_stream_id": None,
                    },
                    {"session_id": "idle-index-row", "profile": "default", "updated_at": now},
                ]
            )
        )
        try:
            with ACTIVE_RUNS_LOCK:
                ACTIVE_RUNS["ghost-stream"] = {
                    "stream_id": "ghost-stream",
                    "session_id": "evicted-running",
                    "started_at": now - 15,
                    "phase": "running",
                }
            handler = _FakeHandler()
            self.assertTrue(self._get(handler))
            body = handler.payload()
            self.assertEqual(body["responding_count"], 1)
            self.assertEqual(body["total"], 1)
            self.assertEqual([r["session_id"] for r in body["sessions"]], ["evicted-running"])
            row = body["sessions"][0]
            self.assertEqual(row["session_id"], "evicted-running")
            self.assertTrue(row["is_responding"])
            self.assertEqual(row["context_used_tokens"], 4096)
            self.assertAlmostEqual(row["started_responding_at_ts"], now - 15, delta=2)
        finally:
            if saved_index is not None:
                index_path.write_text(saved_index)
            elif index_path.exists():
                index_path.unlink()


class JournalLivenessTests(unittest.TestCase):
    """Cross-process liveness: an OPEN turn journal marks a session responding
    even when the caller process has no ACTIVE_RUNS/STREAMS entry for it."""

    def setUp(self):
        from api.config import ACTIVE_RUNS, ACTIVE_RUNS_LOCK, SESSION_DIR, SESSIONS, LOCK

        self.journal_dir = Path(SESSION_DIR) / "_turn_journal"
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        with ACTIVE_RUNS_LOCK:
            self._saved_runs = dict(ACTIVE_RUNS)
            ACTIVE_RUNS.clear()
        with LOCK:
            self._saved_sessions = dict(SESSIONS)
            SESSIONS.clear()
        self._lock = LOCK
        index_path = Path(SESSION_DIR) / "_index.json"
        self._index_path = index_path
        self._saved_index = index_path.read_text() if index_path.exists() else None
        self._written: list[Path] = []

    def tearDown(self):
        from api.config import ACTIVE_RUNS, ACTIVE_RUNS_LOCK, SESSIONS

        for shard in self._written:
            shard.unlink(missing_ok=True)
        if self._saved_index is not None:
            self._index_path.write_text(self._saved_index)
        elif self._index_path.exists():
            self._index_path.unlink()
        with ACTIVE_RUNS_LOCK:
            ACTIVE_RUNS.clear()
            ACTIVE_RUNS.update(self._saved_runs)
        with self._lock:
            SESSIONS.clear()
            SESSIONS.update(self._saved_sessions)

    def _write_journal(self, sid: str, pid: int, events: list[dict]) -> Path:
        shard = self.journal_dir / f"{sid}~{pid}.jsonl"
        shard.write_text("".join(json.dumps(e) + "\n" for e in events))
        self._written.append(shard)
        return shard

    def _index_only_session(self, sid: str, now: float):
        self._index_path.write_text(
            json.dumps(
                [
                    {
                        "session_id": sid,
                        "title": "journal live",
                        "model": "journal-model",
                        "model_provider": "test",
                        "profile": "default",
                        "updated_at": now - 30,
                        "context_length": 200000,
                        "last_prompt_tokens": 777,
                        "active_stream_id": None,
                    }
                ]
            )
        )

    @staticmethod
    def _events(sid: str, turn_id: str, started: float, terminal: str | None = None):
        events = [
            {"event": "submitted", "turn_id": turn_id, "stream_id": "jstr-1", "created_at": started, "session_id": sid},
            {"event": "worker_started", "turn_id": turn_id, "stream_id": "jstr-1", "created_at": started + 0.1, "session_id": sid},
        ]
        if terminal:
            events.append(
                {"event": terminal, "turn_id": turn_id, "stream_id": "jstr-1",
                 "created_at": started + 5, "session_id": sid, "terminal": True}
            )
        return events

    def _get(self, handler, **query):
        from api.routes import handle_get

        return handle_get(handler, _parsed("/api/sessions/active", **query))

    def test_open_journal_turn_marks_index_session_responding(self):
        now = time.time()
        self._index_only_session("jturn-live", now)
        self._write_journal("jturn-live", os.getpid(), self._events("jturn-live", "t1", now - 120))
        handler = _FakeHandler()
        self.assertTrue(self._get(handler))
        body = handler.payload()
        self.assertEqual(body["responding_count"], 1)
        row = body["sessions"][0]
        self.assertEqual(row["session_id"], "jturn-live")
        self.assertTrue(row["is_responding"])
        self.assertEqual(row["run_phase"], "running")
        self.assertEqual(row["active_stream_id"], "jstr-1")
        self.assertAlmostEqual(row["started_responding_at_ts"], now - 120, delta=2)
        self.assertEqual(row["context_used_tokens"], 777)

    def test_terminal_journal_turn_is_not_responding(self):
        now = time.time()
        self._index_only_session("jturn-done", now)
        self._write_journal(
            "jturn-done", os.getpid(), self._events("jturn-done", "t1", now - 300, terminal="completed")
        )
        handler = _FakeHandler()
        self.assertTrue(self._get(handler))
        self.assertEqual(handler.payload()["responding_count"], 0)

    def test_dead_writer_pid_open_turn_is_not_responding(self):
        now = time.time()
        self._index_only_session("jturn-dead", now)
        self._write_journal("jturn-dead", 999_999, self._events("jturn-dead", "t1", now - 60))
        handler = _FakeHandler()
        self.assertTrue(self._get(handler))
        self.assertEqual(handler.payload()["responding_count"], 0)

    def test_stale_open_turn_beyond_cap_is_not_responding(self):
        from api import routes

        now = time.time()
        self._index_only_session("jturn-stale", now)
        self._write_journal("jturn-stale", os.getpid(), self._events("jturn-stale", "t1", now - 7 * 3600))
        saved_cap = routes._SESSIONS_ACTIVE_OPEN_TURN_CAP_SECONDS
        routes._SESSIONS_ACTIVE_OPEN_TURN_CAP_SECONDS = 6 * 3600
        try:
            handler = _FakeHandler()
            self.assertTrue(self._get(handler))
            self.assertEqual(handler.payload()["responding_count"], 0)
        finally:
            routes._SESSIONS_ACTIVE_OPEN_TURN_CAP_SECONDS = saved_cap


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------
# HTTP smoke against the isolated test_server subprocess (conftest autouse):
# proves the route is wired through real server.py dispatch, not just in-proc.
# --------------------------------------------------------------------------
def test_active_api_over_http():
    """The observability API stays private even on an auth-disabled server.

    Bearer-authenticated HTTP schema/rotation tests live in the API-key suite.
    """
    import urllib.error
    import urllib.request
    from tests._pytest_port import BASE

    req = urllib.request.Request(f"{BASE}/api/sessions/active", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raise AssertionError(f"expected 401, got {resp.status}")
    except urllib.error.HTTPError as exc:
        assert exc.code == 401, exc.code
