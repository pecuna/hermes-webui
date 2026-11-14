"""Pending user-attention projection; real queues, no production state."""
import json
from unittest.mock import patch

import pytest
from api import clarify, route_approvals as approvals, routes
from tests.test_smith_sessions_active_api import _FakeHandler, _parsed


@pytest.mark.parametrize('approval_count,question_count,types', [
    (0, 0, []), (2, 0, ['approval']), (0, 1, ['clarification']),
    (2, 3, ['approval', 'clarification']),
])
def test_pending_prompt_projection(approval_count, question_count, types):
    sid = 'prompt-state-test'
    with patch.dict(approvals._pending, {}, clear=True), patch.dict(clarify._pending, {}, clear=True), patch.dict(clarify._gateway_queues, {}, clear=True), patch.dict(approvals._gateway_queues, {}, clear=True), patch.object(routes, 'SESSIONS', {}), patch.object(routes, '_active_run_index_for_sessions', return_value={}), patch.object(routes, '_active_stream_ids', return_value=[]), patch.object(routes, '_sessions_active_journal_open_turns', return_value={}, create=True), patch.object(routes, '_sessions_active_index_rows', return_value=[{'session_id': sid, 'profile': 'default'}]):
        if approval_count:
            approvals._pending[sid] = [{'command': 'DO_NOT_EXPOSE_SECRET'} for _ in range(approval_count)]
        entries = [clarify.submit_pending(sid, {'question': f'DO_NOT_EXPOSE_QUESTION_{i}'}) for i in range(question_count)]
        handler = _FakeHandler()
        handler.sessions_api_profile = 'default'
        assert routes._handle_sessions_active_api(handler, _parsed('/api/sessions/active', include='all'))
        row = handler.payload()['sessions'][0]
        assert row['waiting_for_user'] == bool(approval_count + question_count)
        assert row['pending_prompt_count'] == approval_count + question_count
        assert row['pending_prompt_types'] == types
        assert 'DO_NOT_EXPOSE' not in json.dumps(row)


def test_waiting_index_session_in_active_view_and_resolve_clears():
    sid = 'waiting-index-test'
    with patch.dict(approvals._pending, {}, clear=True), patch.dict(clarify._pending, {}, clear=True), patch.dict(clarify._gateway_queues, {}, clear=True), patch.dict(approvals._gateway_queues, {}, clear=True), patch.object(routes, 'SESSIONS', {}), patch.object(routes, '_active_run_index_for_sessions', return_value={}), patch.object(routes, '_active_stream_ids', return_value=[]), patch.object(routes, '_sessions_active_journal_open_turns', return_value={}, create=True), patch.object(routes, '_sessions_active_index_rows', return_value=[{'session_id': sid, 'profile': 'default'}, {'session_id': 'other', 'profile': 'other'}]):
        clarify.submit_pending(sid, {'question': 'Private question'})
        clarify.submit_pending('other', {'question': 'Other profile private question'})
        h = _FakeHandler()
        h.sessions_api_profile = 'default'
        assert routes._handle_sessions_active_api(h, _parsed('/api/sessions/active'))
        body = h.payload()
        assert body['total'] == 1
        assert body['responding_count'] == 0
        assert body['sessions'][0]['waiting_for_user'] is True
        clarify.resolve_clarify(sid, 'answer')
        h = _FakeHandler()
        h.sessions_api_profile = 'default'
        routes._handle_sessions_active_api(h, _parsed('/api/sessions/active'))
        assert h.payload()['sessions'] == []


def test_prompt_fields_over_authenticated_http(tmp_path):
    import threading
    from urllib.request import Request, urlopen
    from server import Handler, QuietHTTPServer
    from api import config
    from tests.test_smith_sessions_api_key import store, KEY
    from tests.test_smith_sessions_active_api import _make_session
    store(tmp_path)
    sid = 'http-prompt-test'
    session = _make_session(sid, profile='default', pending_user_message=None, active_stream_id=None)
    with patch.object(config, 'STATE_DIR', tmp_path), patch.dict(approvals._pending, {}, clear=True), patch.dict(approvals._gateway_queues, {}, clear=True), patch.dict(clarify._pending, {}, clear=True), patch.dict(clarify._gateway_queues, {}, clear=True), patch.object(routes, 'SESSIONS', {sid: session}), patch.object(routes, '_active_run_index_for_sessions', return_value={}), patch.object(routes, '_active_stream_ids', return_value=[]), patch.object(routes, '_sessions_active_journal_open_turns', return_value={}, create=True):
        approvals._pending[sid] = [{'command': 'SECRET_COMMAND'}, {'command': 'SECOND_SECRET'}]
        clarify.submit_pending(sid, {'question': 'SECRET_QUESTION'})
        server = QuietHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        def get(include='active'):
            req = Request(f'http://127.0.0.1:{server.server_port}/api/sessions/active?include={include}', headers={'Authorization': 'Bearer ' + KEY})
            with urlopen(req, timeout=10) as response:
                assert response.status == 200
                return json.load(response)
        try:
            row = get()['sessions'][0]
            assert row['waiting_for_user'] is True
            assert row['pending_prompt_count'] == 3
            assert row['pending_prompt_types'] == ['approval', 'clarification']
            assert row['is_responding'] is False
            assert 'SECRET' not in json.dumps(row)
            clarify.clear_pending(sid)
            approvals._pending.pop(sid)
            assert get()['sessions'] == []
            row = get('all')['sessions'][0]
            assert row['waiting_for_user'] is False
            assert row['pending_prompt_count'] == 0
            assert row['pending_prompt_types'] == []
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)
