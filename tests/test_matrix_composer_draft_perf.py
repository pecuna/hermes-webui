import json

from api import models


def test_composer_draft_sidecar_avoids_rewriting_large_session_and_survives_reload(monkeypatch, tmp_path):
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    session = models.Session(
        session_id="matrix-draft-test",
        messages=[{"role": "assistant", "content": "x" * 100_000}],
    )
    session.save(touch_updated_at=False, skip_index=True)
    transcript_before = session.path.read_bytes()

    session.composer_draft = {"text": "unfinished thought", "files": []}
    session.save_composer_draft()

    assert session.path.read_bytes() == transcript_before
    draft_path = tmp_path / "_drafts" / "matrix-draft-test.json"
    assert json.loads(draft_path.read_text(encoding="utf-8")) == {
        "text": "unfinished thought",
        "files": [],
    }
    reloaded = models.Session.load("matrix-draft-test")
    assert reloaded.composer_draft == {"text": "unfinished thought", "files": []}
    metadata_only = models.Session.load_metadata_only("matrix-draft-test")
    assert metadata_only.composer_draft == {"text": "unfinished thought", "files": []}


def test_first_draft_persists_new_unsaved_session_shell(monkeypatch, tmp_path):
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    session = models.Session(session_id="matrix-new-draft")
    session.composer_draft = {"text": "new conversation draft", "files": []}

    session.save_composer_draft()

    assert session.path.exists()
    reloaded = models.Session.load("matrix-new-draft")
    assert reloaded.composer_draft == {"text": "new conversation draft", "files": []}
