"""Producer/mirror regressions: one request is not two UI records."""
from unittest.mock import patch

from api import clarify, route_approvals as approvals
from api.session_prompt_state import snapshot_pending_prompts
from tools.approval import _ApprovalEntry


def test_unmirrored_producer_is_waiting():
    sid = 'producer-only'
    producer = _ApprovalEntry({'command': 'never executed'})
    with patch.dict(approvals._pending, {}, clear=True), patch.dict(approvals._gateway_queues, {sid: [producer]}, clear=True), patch.dict(clarify._pending, {}, clear=True), patch.dict(clarify._gateway_queues, {}, clear=True):
        state = snapshot_pending_prompts()
        assert state[sid]['waiting_for_user'] is True
        assert state[sid]['pending_prompt_count'] == 1


def test_two_producers_one_head_mirror_count_two():
    sid = 'two-producers'
    entries = [_ApprovalEntry({'command': 'probe A'}), _ApprovalEntry({'command': 'probe B'})]
    with patch.dict(approvals._pending, {}, clear=True), patch.dict(approvals._gateway_queues, {sid: entries}, clear=True), patch.dict(clarify._pending, {}, clear=True), patch.dict(clarify._gateway_queues, {}, clear=True):
        with approvals._lock:
            approvals.reconcile_gateway_pending_mirror_locked(sid)
        assert len(approvals._pending[sid]) == 1
        assert snapshot_pending_prompts()[sid]['pending_prompt_count'] == 2


def test_producer_counts_over_http_and_denial_clears(tmp_path):
    import json
    import threading
    from urllib.request import Request, urlopen
    from api import config, routes
    from server import Handler, QuietHTTPServer
    from tests.test_smith_sessions_api_key import store, KEY
    from tests.test_smith_sessions_active_api import _make_session
    from tools.approval import resolve_gateway_approval
    sid = 'http-real-producer'
    store(tmp_path)
    session = _make_session(sid, profile='default', pending_user_message=None, active_stream_id=None)
    entries = [_ApprovalEntry({'command': 'never-execute-A'}), _ApprovalEntry({'command': 'never-execute-B'})]
    with patch.object(config, 'STATE_DIR', tmp_path), patch.dict(approvals._pending, {}, clear=True), patch.dict(approvals._gateway_queues, {sid: entries}, clear=True), patch.dict(clarify._pending, {}, clear=True), patch.dict(clarify._gateway_queues, {}, clear=True), patch.object(routes, 'SESSIONS', {sid: session}), patch.object(routes, '_active_run_index_for_sessions', return_value={}), patch.object(routes, '_active_stream_ids', return_value=[]), patch.object(routes, '_sessions_active_journal_open_turns', return_value={}, create=True):
        server = QuietHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def read():
            req = Request(f'http://127.0.0.1:{server.server_port}/api/sessions/active', headers={'Authorization': 'Bearer ' + KEY})
            with urlopen(req, timeout=10) as r:
                assert r.status == 200
                return json.load(r)
        try:
            first = read()['sessions'][0]
            assert first['waiting_for_user'] is True
            assert first['pending_prompt_count'] == 2
            assert first['pending_prompt_types'] == ['approval']
            assert first['is_responding'] is False
            assert 'never-execute' not in json.dumps(first)
            assert resolve_gateway_approval(sid, 'deny') == 1
            assert read()['sessions'][0]['pending_prompt_count'] == 1
            assert resolve_gateway_approval(sid, 'deny') == 1
            assert read()['sessions'] == []
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
