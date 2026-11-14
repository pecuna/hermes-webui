"""Content-free timing from serving queues; isolated HTTP/auth lifecycle."""
import json
import threading
from contextlib import ExitStack
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from api import clarify, config, route_approvals as approvals, routes
from api.session_prompt_state import prompt_fields, snapshot_pending_prompts
from tools.approval import _ApprovalEntry


@pytest.fixture
def empty_queues():
    with ExitStack() as stack:
        for module in (approvals, clarify):
            for name in ('_pending', '_gateway_queues'):
                stack.enter_context(patch.dict(getattr(module, name), {}, clear=True))
        stack.enter_context(patch.dict(clarify._gateway_notify_cbs, {}, clear=True))
        yield


@pytest.mark.parametrize('value', [True, False, 10**10000, -(10**10000), float('nan'),
                                   float('inf'), -float('inf'), -1, 253402300800,
                                   '1000', None, {}, []], ids=lambda value: type(value).__name__)
def test_invalid_epochs_are_omitted_without_conversion(value, empty_queues):
    clarify._pending['invalid'] = {'requested_at': value, 'expires_at': value}
    assert snapshot_pending_prompts()['invalid']['prompt_timing'] == {
        'status': 'ok', 'requests': [{'kind': 'clarification'}],
    }


@pytest.mark.parametrize('requested,expires,expected', [
    (0, 0, {'requested_at': 0, 'expires_at': 0}),
    (1000, 0, {'requested_at': 1000, 'expires_at': 0}),
    (1000.5, 1120.5, {'requested_at': 1000.5, 'expires_at': 1120.5}),
    (253402300799, 253402300799, {'requested_at': 253402300799, 'expires_at': 253402300799}),
    (1120, 1000, {'requested_at': 1120}),
])
def test_supplied_epochs_unlimited_and_reversed_expiry(requested, expires, expected, empty_queues):
    clarify._pending['bounds'] = {'requested_at': requested, 'expires_at': expires}
    assert snapshot_pending_prompts()['bounds']['prompt_timing']['requests'] == [
        {'kind': 'clarification', **expected},
    ]


def test_no_default_deadline_or_id_from_private_payload(empty_queues):
    clarify._pending['missing'] = {'question': 'PRIVATE_BODY', 'timeout_seconds': 120}
    assert snapshot_pending_prompts()['missing']['prompt_timing']['requests'] == [{'kind': 'clarification'}]


@pytest.mark.parametrize('identifier', ['private question?', 'PRIVATE\nBODY', '☃', '', 'a' * 129,
                                       123, True, {'question': 'PRIVATE_BODY'}, ['PRIVATE_BODY']])
def test_only_safe_bounded_string_ids_are_projected(identifier, empty_queues):
    clarify._pending['unsafe-id'] = {'clarify_id': identifier}
    assert snapshot_pending_prompts()['unsafe-id']['prompt_timing']['requests'] == [{'kind': 'clarification'}]


def test_mixed_heads_use_reconciled_approval_order_and_authoritative_data(empty_queues):
    sid = 'mixed-heads'
    local = {'approval_id': 'local-head', 'requested_at': 100, 'expires_at': 200,
             'command': 'PRIVATE_COMMAND'}
    producers = [_ApprovalEntry({'approval_id': 'producer-head', 'run_id': 'run1',
                                'requested_at': 300, 'expires_at': 400,
                                'command': 'PRIVATE_PRODUCER'}),
                 _ApprovalEntry({'approval_id': 'producer-tail', 'requested_at': 500, 'expires_at': 600})]
    approvals._pending[sid] = [local]
    approvals._gateway_queues[sid] = producers
    first = clarify._ClarifyEntry({'clarify_id': 'clarify-head', 'requested_at': 700, 'expires_at': 0})
    second = clarify._ClarifyEntry({'clarify_id': 'clarify-tail', 'requested_at': 800, 'expires_at': 900})
    clarify._gateway_queues[sid] = [first, second]
    clarify._pending[sid] = {'clarify_id': 'stale-mirror', 'expires_at': 999}

    state = snapshot_pending_prompts()[sid]
    assert state['pending_prompt_count'] == 5
    assert state['pending_prompt_types'] == ['approval', 'clarification']
    assert state['prompt_timing']['requests'] == [
        {'kind': 'approval', 'prompt_id': 'local-head', 'requested_at': 100, 'expires_at': 200},
        {'kind': 'clarification', 'prompt_id': 'clarify-head', 'requested_at': 700, 'expires_at': 0},
    ]
    assert 'PRIVATE_' not in json.dumps(state)
    with approvals._lock:
        approvals._pending[sid].remove(local)
        # Reconciliation keeps this bound mirror, but its timing is stale.
        approvals._pending[sid][0]['expires_at'] = 999
    state = snapshot_pending_prompts()[sid]
    assert state['pending_prompt_count'] == 4
    assert state['prompt_timing']['requests'][0] == {
        'kind': 'approval', 'prompt_id': 'producer-head', 'requested_at': 300, 'expires_at': 400,
    }
    assert len(state['prompt_timing']['requests']) == 2


def test_producer_only_and_orphan_mirror_heads(empty_queues):
    approvals._gateway_queues['producer-only'] = [_ApprovalEntry({
        'approval_id': 'producer-only-head', 'requested_at': 1000, 'expires_at': 1100,
    })]
    approvals._pending['orphan'] = [{approvals._GATEWAY_MIRROR_FLAG: True,
                                     'approval_id': 'orphan-head', 'run_id': 'orphan-run',
                                     'requested_at': 1200, 'expires_at': 1300}]
    states = snapshot_pending_prompts()
    for sid, identifier, requested in [('producer-only', 'producer-only-head', 1000),
                                        ('orphan', 'orphan-head', 1200)]:
        assert states[sid]['pending_prompt_count'] == 1
        assert states[sid]['prompt_timing']['requests'] == [{
            'kind': 'approval', 'prompt_id': identifier, 'requested_at': requested,
            'expires_at': requested + 100,
        }]


def test_unmirrored_producer_head_fallback(empty_queues):
    approvals._gateway_queues['unmirrored'] = [_ApprovalEntry({
        'approval_id': 'producer-head', 'requested_at': 1000, 'expires_at': 1120,
    })]
    with patch.object(approvals, 'reconcile_gateway_pending_mirror_locked', return_value=(None, 0, False)):
        assert snapshot_pending_prompts()['unmirrored']['prompt_timing']['requests'] == [{
            'kind': 'approval', 'prompt_id': 'producer-head', 'requested_at': 1000, 'expires_at': 1120,
        }]


def test_projection_reads_each_head_under_separate_locks(empty_queues):
    class LockedMetadata(dict):
        def __init__(self, own, other, **data):
            super().__init__(data)
            self.own, self.other = own, other

        def get(self, key, default=None):
            assert self.own.locked()
            assert not self.other.locked()
            return super().get(key, default)

    approvals._pending['locked'] = [LockedMetadata(
        approvals._lock, clarify._lock, approval_id='locked-approval', requested_at=1000)]
    clarify._pending['locked'] = LockedMetadata(
        clarify._lock, approvals._lock, clarify_id='locked-clarify', expires_at=0)
    assert len(snapshot_pending_prompts()['locked']['prompt_timing']['requests']) == 2


def test_defaults_are_fresh_and_existing_state_is_preserved():
    first = prompt_fields()
    first['prompt_timing']['requests'].append({'kind': 'approval'})
    assert prompt_fields()['prompt_timing'] == {'status': 'ok', 'requests': []}
    supplied = {'waiting_for_user': True}
    assert prompt_fields(supplied) is supplied


def test_authenticated_http_timing_private_scope_and_resolution(tmp_path, empty_queues):
    from server import Handler, QuietHTTPServer
    from tests.test_smith_sessions_api_key import store, KEY
    from tests.test_smith_sessions_active_api import _make_session

    store(tmp_path)
    sid = 'isolated-timing-http'
    entry = clarify.submit_pending(sid, {
        'question': 'PRIVATE_QUESTION', 'choices_offered': ['PRIVATE_CHOICE'],
        'clarify_id': 'clarify-head', 'requested_at': 1000, 'expires_at': 1120,
    })
    session = _make_session(sid, profile='default', pending_user_message=None, active_stream_id=None)
    with ExitStack() as stack:
        stack.enter_context(patch.object(config, 'STATE_DIR', tmp_path))
        stack.enter_context(patch.object(routes, 'SESSIONS', {sid: session}))
        for name, value in (('_active_run_index_for_sessions', {}), ('_active_stream_ids', []),
                            ('_sessions_active_journal_open_turns', {}), ('_sessions_active_index_rows', [])):
            stack.enter_context(patch.object(routes, name, return_value=value))
        server = QuietHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def call(path='/api/sessions/active'):
            request = Request(f'http://127.0.0.1:{server.server_port}' + path,
                              headers={'Authorization': 'Bearer ' + KEY})
            try:
                with urlopen(request, timeout=10) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                return exc.code, json.loads(exc.read())

        try:
            status, body = call()
            assert status == 200
            assert body['total'] == 1
            row = body['sessions'][0]
            assert row['prompt_timing'] == {'status': 'ok', 'requests': [{
                'kind': 'clarification', 'prompt_id': 'clarify-head',
                'requested_at': 1000, 'expires_at': 1120,
            }]}
            assert row['pending_prompt_count'] == 1
            assert row['is_responding'] is False
            assert 'PRIVATE_' not in json.dumps(body)
            # Only this isolated loopback server and disposable test key.
            assert call('/api/clarify/pending?session_id=' + sid)[0] == 403
            assert call('/api/approval/pending?session_id=' + sid)[0] == 403
            producer = _ApprovalEntry({'approval_id': 'http-approval', 'requested_at': 900,
                                       'expires_at': 0, 'command': 'PRIVATE_COMMAND'})
            with approvals._lock:
                approvals._gateway_queues[sid] = [producer]
            mixed = call()[1]['sessions'][0]
            assert mixed['pending_prompt_count'] == 2
            assert mixed['prompt_timing']['requests'] == [
                {'kind': 'approval', 'prompt_id': 'http-approval', 'requested_at': 900, 'expires_at': 0},
                {'kind': 'clarification', 'prompt_id': 'clarify-head', 'requested_at': 1000, 'expires_at': 1120},
            ]
            with clarify._lock:
                entry.data.update(requested_at=True, expires_at=10**10000, clarify_id={'question': 'PRIVATE_BODY'})
            invalid = call()[1]
            assert invalid['sessions'][0]['prompt_timing']['requests'][1] == {'kind': 'clarification'}
            assert 'PRIVATE_' not in json.dumps(invalid)
            from tools.approval import resolve_gateway_approval
            assert resolve_gateway_approval(sid, 'deny') == 1
            assert producer.event.is_set()
            assert clarify.resolve_clarify_by_id(sid, entry.clarify_id, 'test response')
            assert call()[1]['sessions'] == []
            cleared = call('/api/sessions/active?include=all')[1]['sessions'][0]
            assert cleared['prompt_timing'] == {'status': 'ok', 'requests': []}
            assert cleared['pending_prompt_count'] == 0
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)
