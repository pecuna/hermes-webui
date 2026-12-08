"""Smith overlay: GET /api/session/context_breakdown — context overview route.

Covers the projection contract (api/context_overview.py):
  * missing session_id -> 400; unknown or other-profile session -> 404
  * a native webui session never opens a Gateway socket and projects the
    composer-ring occupancy rule (estimate > last_prompt, NEVER cumulative
    input_tokens) with explicit provenance and NO categories
  * a Gateway-owned session issues exactly the canonical
    session.context_breakdown RPC and passes categories/context_files through
    verbatim, normalizing occupancy from the Gateway's own numbers
  * a display-id that is not live resolves the continuation owner via
    session.resume(display_projection) exactly once, then retries
  * Gateway unavailable/refused degrades to the persisted projection with a
    data-quality note naming the reason — never a fabricated breakdown

Runs fully in-process against the isolated pytest state dir; no live server,
no live Gateway.
"""
import io
import json
import time
import unittest
from contextlib import asynccontextmanager
from urllib.parse import urlencode, urlparse


class _FakeHandler:
    def __init__(self):
        self.wfile = io.BytesIO()
        self.status = None

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def payload(self):
        raw = self.wfile.getvalue()
        return json.loads(raw.decode("utf-8")) if raw else {}


def _parsed(**query):
    qs = urlencode(query)
    return urlparse(f"http://testserver/api/session/context_breakdown?{qs}" if qs
                    else "http://testserver/api/session/context_breakdown")


def _session(sid, **overrides):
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
        context_length=131072,
        last_prompt_tokens=9000,
        post_compression_context_tokens_estimate=4000,
        input_tokens=500000,
        messages=[{"role": "user", "content": "hi", "_ts": now - 3600}],
    )
    kwargs.update(overrides)
    return Session(**kwargs)


_GATEWAY_PAYLOAD = {
    "categories": [
        {"id": "system", "label": "System prompt", "tokens": 1200},
        {"id": "history", "label": "Conversation", "tokens": 3100},
    ],
    "estimated_total": 5000,
    "context_used": 5000,
    "context_max": 131072,
    "context_percent": 4,
    "context_estimated": False,
    "context_source": "provider_usage",
    "model": "gw-model",
    "context_files": [
        {"label": "AGENTS.md", "path": "/srv/AGENTS.md", "chars": 1000,
         "tokens": 250, "loaded": True, "status": "active"},
    ],
}


class _FakeGateway:
    """Patch of api.gateway_sessions.connect_local recording the RPC calls."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.homes = []

    def install(self, monkeypatched_module):
        outer = self

        class _Client:
            async def rpc(self, method, **params):
                outer.calls.append((method, params))
                return outer.handler(method, params)

        @asynccontextmanager
        async def _connect(home):
            outer.homes.append(home)
            yield _Client()

        monkeypatched_module.connect_local = _connect


class ContextBreakdownApiTests(unittest.TestCase):
    def setUp(self):
        from api.config import LOCK, SESSIONS

        with LOCK:
            self._saved = dict(SESSIONS)
            SESSIONS.clear()
        self._lock = LOCK

        import api.gateway_sessions as gw

        self._gw = gw
        self._saved_connect = gw.connect_local

    def tearDown(self):
        from api.config import LOCK, SESSIONS

        with LOCK:
            SESSIONS.clear()
            SESSIONS.update(self._saved)
        self._gw.connect_local = self._saved_connect

    def _call(self, handler, **query):
        from api.context_overview import handle_session_context_breakdown

        return handle_session_context_breakdown(handler, _parsed(**query))

    # ── validation & scoping ─────────────────────────────────────────────
    def test_missing_session_id_is_400(self):
        h = _FakeHandler()
        self.assertTrue(self._call(h))
        self.assertEqual(h.status, 400)

    def test_unknown_session_is_404(self):
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="nope"))
        self.assertEqual(h.status, 404)

    def test_foreign_profile_session_is_404(self):
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["foreign"] = _session("foreign", profile="someone-else")
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="foreign"))
        self.assertEqual(h.status, 404)

    # ── gateway-first behaviour (2026-12-08) ─────────────────────────────
    def test_webui_session_asks_gateway_and_gets_categories(self):
        """WebUI-relayed chats (raw_source null) must NOT skip the RPC.

        Regression for the owner report "nothing new is shown": the old
        external-source-only gate treated these sessions as native and
        returned only the ring numbers.
        """
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["web1"] = _session("web1", session_source="web")
        fake = _FakeGateway(lambda method, params: _GATEWAY_PAYLOAD)
        fake.install(self._gw)
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="web1"))
        self.assertEqual(h.status, 200)
        body = h.payload()
        self.assertEqual(body["gateway_status"], "ok")
        self.assertEqual(body["data_origin"], "gateway_rpc")
        self.assertEqual(body["categories"], _GATEWAY_PAYLOAD["categories"])

    def test_gateway_unavailable_degrades_to_ring_rule(self):
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["web2"] = _session("web2", session_source="web")

        def _boom(home):
            raise ConnectionError("no gateway socket in this environment")

        self._gw.connect_local = _boom
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="web2"))
        self.assertEqual(h.status, 200)
        body = h.payload()
        self.assertEqual(body["gateway_status"], "unavailable")
        self.assertEqual(body["data_origin"], "webui_persisted")
        occ = body["occupancy"]
        # #1436: the estimate wins over last_prompt_tokens; the 500k cumulative
        # input_tokens must never appear.
        self.assertEqual(occ["used"], 4000)
        self.assertEqual(occ["max"], 131072)
        self.assertEqual(occ["source"], "post_compression_context_tokens_estimate")
        self.assertEqual(occ["free"], 131072 - 4000)
        self.assertEqual(body["categories"], [])
        self.assertTrue(any("RPC was unavailable" in note for note in body["data_quality"]))

    def test_gateway_answer_without_categories_degrades_with_note(self):
        """Agentless + no frozen prompt = empty categories is a measurement gap."""
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["web3"] = _session("web3", session_source="web")
        empty = dict(_GATEWAY_PAYLOAD, categories=[], estimated_total=0)
        fake = _FakeGateway(lambda method, params: empty)
        fake.install(self._gw)
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="web3"))
        body = h.payload()
        self.assertEqual(body["gateway_status"], "no_categories")
        self.assertEqual(body["data_origin"], "webui_persisted")
        self.assertTrue(any("without category data" in note for note in body["data_quality"]))

    def test_gateway_categories_without_window_merge_ring_occupancy(self):
        """Live-agent path with context_max=0 must still show the ring numbers."""
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["web4"] = _session("web4", session_source="web")
        nowindow = dict(_GATEWAY_PAYLOAD, context_used=0, context_max=0,
                        context_percent=0)
        fake = _FakeGateway(lambda method, params: nowindow)
        fake.install(self._gw)
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="web4"))
        body = h.payload()
        self.assertEqual(body["gateway_status"], "ok")
        self.assertEqual(body["data_origin"], "gateway_rpc")
        # Categories survive from the Gateway; occupancy comes from the ring.
        self.assertEqual(body["categories"], _GATEWAY_PAYLOAD["categories"])
        self.assertEqual(body["occupancy"]["used"], 4000)
        self.assertEqual(body["occupancy"]["max"], 131072)
        self.assertTrue(any("no occupancy window" in note
                            for note in body["data_quality"]))

    def test_fork_never_opens_gateway_socket(self):
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["fk"] = _session("fk", session_source="fork")

        def _boom(home):
            raise AssertionError("native fork must not open a Gateway socket")

        self._gw.connect_local = _boom
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="fk"))
        body = h.payload()
        self.assertEqual(body["gateway_status"], "not_attempted")
        self.assertEqual(body["data_origin"], "webui_persisted")

    # ── gateway path ─────────────────────────────────────────────────────
    def test_gateway_session_uses_rpc_and_passes_bodies_through(self):
        from api.config import SESSIONS

        with self._lock:
            SESSIONS["gw1"] = _session("gw1", raw_source="telegram")
        fake = _FakeGateway(lambda method, params: _GATEWAY_PAYLOAD)
        fake.install(self._gw)
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="gw1"))
        self.assertEqual(h.status, 200)
        body = h.payload()
        self.assertEqual(fake.calls, [("session.context_breakdown", {"session_id": "gw1"})])
        self.assertEqual(body["gateway_status"], "ok")
        self.assertEqual(body["data_origin"], "gateway_rpc")
        self.assertEqual(body["model"], "gw-model")
        # Occupancy derives from the Gateway's own numbers, not the ring rule.
        self.assertEqual(body["occupancy"]["used"], 5000)
        self.assertEqual(body["occupancy"]["source"], "provider_usage")
        self.assertAlmostEqual(body["occupancy"]["percent"], round(5000 / 131072 * 100, 1))
        # Verbatim pass-through (labels/counts/order are Gateway-owned).
        self.assertEqual(body["categories"], _GATEWAY_PAYLOAD["categories"])
        self.assertEqual(body["context_files"], _GATEWAY_PAYLOAD["context_files"])

    def test_display_id_resolves_continuation_owner_once(self):
        from api.config import SESSIONS
        from hermes_cli.gateway_client import GatewayRPCError

        with self._lock:
            SESSIONS["disp"] = _session("disp", raw_source="telegram")

        def handler(method, params):
            if method == "session.resume":
                return {"session_id": "owner-9"}
            if method == "session.context_breakdown":
                if params.get("session_id") == "disp":
                    raise GatewayRPCError("not_found")
                return _GATEWAY_PAYLOAD
            raise AssertionError(f"unexpected method {method}")

        fake = _FakeGateway(handler)
        fake.install(self._gw)
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="disp"))
        body = h.payload()
        self.assertEqual(body["gateway_status"], "ok")
        self.assertEqual([m for m, _ in fake.calls],
                         ["session.context_breakdown", "session.resume", "session.context_breakdown"])
        self.assertEqual(fake.calls[-1][1]["session_id"], "owner-9")

    def test_gateway_unavailable_degrades_with_note(self):
        from api.config import SESSIONS
        from api.gateway_sessions import SessionTransportError

        with self._lock:
            SESSIONS["gw2"] = _session("gw2", raw_source="telegram")

        def _down(home):
            raise SessionTransportError("The profile's local Gateway is not available.")

        self._gw.connect_local = _down
        h = _FakeHandler()
        self.assertTrue(self._call(h, session_id="gw2"))
        body = h.payload()
        self.assertEqual(body["gateway_status"], "unavailable")
        self.assertEqual(body["data_origin"], "webui_persisted")
        self.assertTrue(any("RPC was unavailable" in note for note in body["data_quality"]))

    # ── wiring ───────────────────────────────────────────────────────────
    def test_route_is_dispatched_from_handle_get(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parent.parent / "api" / "routes.py").read_text(
            encoding="utf-8")
        self.assertIn('parsed.path == "/api/session/context_breakdown"', source)


if __name__ == "__main__":
    unittest.main()
