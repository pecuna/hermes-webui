"""Manual compaction must operate on the active request, never revive the UI archive."""
import copy
import time
import pytest

import api.models as models
from api.models import Session
from api.routes import _handle_session_compress
from tests.test_issue4836_manual_compression_recovery import (
    _FakeHandler, _install_fake_compression_runtime, _msg,
)


def setup_session(monkeypatch, tmp_path, cleanup_test_sessions):
    monkeypatch.setattr(models, 'SESSION_DIR', tmp_path)
    monkeypatch.setattr(models, 'SESSION_INDEX_FILE', tmp_path / '_index.json')
    models.SESSIONS.clear()
    display = [_msg('user' if i % 2 == 0 else 'assistant', 'ARCHIVE-' + str(i), i + 1) for i in range(40)]
    active = [_msg('user' if i % 2 == 0 else 'assistant', 'ACTIVE-' + str(i), i + 50) for i in range(16)]
    session = Session(session_id='smith_context_' + str(time.time_ns()), workspace=str(tmp_path),
                      model='openai/gpt-5.4-mini', messages=display, context_messages=active)
    session.save(touch_updated_at=False)
    cleanup_test_sessions.append(session.session_id)
    return session, copy.deepcopy(display), copy.deepcopy(active)


def test_repeated_manual_compression_uses_latest_active_context(monkeypatch, tmp_path, cleanup_test_sessions):
    session, display, active = setup_session(monkeypatch, tmp_path, cleanup_test_sessions)
    seen = []
    class Compressor:
        def compress(self, messages, **kwargs):
            seen.append(copy.deepcopy(messages))
            return copy.deepcopy(messages[len(messages)//2:])
    class Agent:
        def __init__(self, **kwargs):
            self.context_compressor = Compressor()
    _install_fake_compression_runtime(monkeypatch, Agent)
    for _ in range(2):
        handler = _FakeHandler()
        _handle_session_compress(handler, {'session_id': session.session_id})
        assert handler.status == 200, handler.payload()
    assert [m['content'] for m in seen[0]] == [m['content'] for m in active]
    assert [m['content'] for m in seen[1]] == [m['content'] for m in active[8:]]
    loaded = Session.load(session.session_id)
    assert len(loaded.context_messages) == 4
    assert loaded.messages == display


def test_manual_compression_replaces_stale_estimate_not_provider_usage(monkeypatch, tmp_path, cleanup_test_sessions):
    session, _, _ = setup_session(monkeypatch, tmp_path, cleanup_test_sessions)
    session.last_prompt_tokens = 54321
    session.post_compression_context_tokens_estimate = 999999
    session.save(touch_updated_at=False)
    class Compressor:
        def compress(self, messages, **kwargs):
            return copy.deepcopy(messages[-4:])
    class Agent:
        def __init__(self, **kwargs):
            self.context_compressor = Compressor()
    _install_fake_compression_runtime(monkeypatch, Agent)
    handler = _FakeHandler()
    _handle_session_compress(handler, {'session_id': session.session_id})
    assert handler.status == 200, handler.payload()
    loaded = Session.load(session.session_id)
    assert loaded.last_prompt_tokens == 54321
    assert 0 < loaded.post_compression_context_tokens_estimate < 999999


@pytest.mark.parametrize('field', ['messages', 'context_messages', 'active_stream_id'])
def test_concurrent_write_refuses_stale_compression(monkeypatch, tmp_path, cleanup_test_sessions, field):
    session, _, active = setup_session(monkeypatch, tmp_path, cleanup_test_sessions)
    class Compressor:
        def compress(self, messages, **kwargs):
            live = models.get_session(session.session_id)
            if field == 'active_stream_id':
                live.active_stream_id = 'new-stream'
            else:
                getattr(live, field).append(_msg('user', 'concurrent-edit', 999))
            return copy.deepcopy(messages[-4:])
    class Agent:
        def __init__(self, **kwargs):
            self.context_compressor = Compressor()
    _install_fake_compression_runtime(monkeypatch, Agent)
    handler = _FakeHandler()
    _handle_session_compress(handler, {'session_id': session.session_id})
    assert handler.status == 409, handler.payload()
    live = models.get_session(session.session_id)
    assert len(live.context_messages) >= len(active)


@pytest.mark.parametrize('context', [None, []])
def test_missing_context_falls_back_to_display(monkeypatch, tmp_path, cleanup_test_sessions, context):
    session, display, _ = setup_session(monkeypatch, tmp_path, cleanup_test_sessions)
    session.context_messages = context
    session.save(touch_updated_at=False)
    seen = []
    class Compressor:
        def compress(self, messages, **kwargs):
            seen.extend(m['content'] for m in messages)
            return messages[-4:]
    class Agent:
        def __init__(self, **kwargs):
            self.context_compressor = Compressor()
    _install_fake_compression_runtime(monkeypatch, Agent)
    handler = _FakeHandler()
    _handle_session_compress(handler, {'session_id': session.session_id})
    assert handler.status == 200, handler.payload()
    assert seen == [m['content'] for m in display]
