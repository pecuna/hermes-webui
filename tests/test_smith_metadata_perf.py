"""Metadata polls must not reconstruct mutation-authoritative full history."""

from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from api import models, routes, session_ops
from api.models import Session


@pytest.fixture
def session_get(monkeypatch, tmp_path):
    # All filesystem and DB access stays in disposable test state. Keep the
    # real Session, response projection/redaction and regeneration machinery.
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", tmp_path / "_index.json")
    session = Session(
        session_id="smith-metadata-perf",
        workspace=str(tmp_path),
        context_length=8192,
        updated_at=10.0,
        messages=[
            {"role": "user", "content": "prompt", "timestamp": 10.0,
             "_source": "webui", "_active_turn_token": "private-turn"},
            {"role": "assistant", "content": "answer", "timestamp": 11.0},
        ],
        context_messages=[
            {"role": "user", "content": "prompt"},
            {"role": "assistant", "content": "answer"},
        ],
    )
    captured = {}
    loads = []

    def load(_sid, **kwargs):
        loads.append(kwargs)
        return session

    def respond(_handler, data, status=200, **_kwargs):
        captured.update(data=data, status=status)
        return True

    monkeypatch.setattr(routes, "get_session", load)
    monkeypatch.setattr(routes, "_session_visible_to_active_profile", lambda *_args: True)
    monkeypatch.setattr(routes, "_clear_stale_stream_state", lambda *_args: None)
    monkeypatch.setattr(routes, "_session_requires_cli_metadata_lookup", lambda *_args: False)
    monkeypatch.setattr(routes, "get_state_db_session_messages", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(models, "get_state_db_session_messages", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(routes, "_metadata_only_message_summary", lambda *_args, **_kwargs: {
        "message_count": 2, "last_message_at": 11.0,
    })
    monkeypatch.setattr(routes, "j", respond)

    def request(query):
        captured.clear()
        routes._handle_session_get(
            SimpleNamespace(_safe_webui_print=lambda *_args: None),
            urlparse(f"/api/session?session_id={session.session_id}&resolve_model=0&{query}"),
        )
        assert captured["status"] == 200
        return captured["data"]["session"]

    return session, request, loads


def test_metadata_omits_regeneration_history_work(session_get, monkeypatch):
    session, request, loads = session_get
    state_reads = []
    original = session_ops.regeneration_state

    def read_state(*args, **kwargs):
        state_reads.append(args[0].session_id)
        return original(*args, **kwargs)

    monkeypatch.setattr(session_ops, "regeneration_state", read_state)
    payload = request("messages=0")

    assert state_reads == [], "metadata-only GET reconstructed full regeneration history"
    assert "regeneration_revision" not in payload
    assert loads == [{"metadata_only": True}]
    assert payload["messages"] == []
    assert payload["tool_calls"] == []
    assert payload["message_count"] == 2
    assert payload["last_message_at"] == 11.0
    assert session.updated_at == 10.0


@pytest.mark.parametrize("query", ["", "messages=1", "messages=1&msg_limit=all"])
def test_full_load_after_metadata_retains_authority_and_redaction(session_get, query):
    session, request, _loads = session_get
    # Metadata adoption clears the frontend revision; a subsequent complete
    # load must still supply the current canonical capability.
    assert "regeneration_revision" not in request("messages=0")
    payload = request(query)
    revision = payload["regeneration_revision"]
    assert revision == session_ops.regeneration_authority(session)
    turn = session_ops.resolve_regeneration_turn(session, expected_revision=revision)
    assert turn.message["content"] == "prompt"
    assert len(payload["messages"]) == 2
    assert "_active_turn_token" not in str(payload)
    assert "private-turn" not in str(payload)
    assert session.messages[0]["_active_turn_token"] == "private-turn"
    assert session.updated_at == 10.0


def test_full_load_revision_rejects_changed_context(session_get):
    session, request, _loads = session_get
    revision = request("messages=1&msg_limit=all")["regeneration_revision"]
    session.context_messages[0]["content"] = "new canonical context"
    with pytest.raises(session_ops.RegenerationUnavailable) as exc:
        session_ops.resolve_regeneration_turn(session, expected_revision=revision)
    assert exc.value.code == "stale_regeneration_revision"


@pytest.mark.parametrize("field,value", [
    ("active_stream_id", "running-stream"),
    ("pending_user_message", "pending prompt"),
    ("read_only", True),
    ("source_tag", "subagent"),
])
def test_full_load_does_not_authorize_active_or_read_only_session(session_get, field, value):
    session, request, _loads = session_get
    setattr(session, field, value)
    assert "regeneration_revision" not in request("messages=1&msg_limit=all")


def test_bounded_load_does_not_authorize_partial_history(session_get):
    _session, request, _loads = session_get
    payload = request("messages=1&msg_limit=1")
    assert payload["_messages_truncated"] is True
    assert "regeneration_revision" not in payload
