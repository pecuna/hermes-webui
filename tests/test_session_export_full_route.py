"""Coverage for /api/session/export_full and its full-export download wiring."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import types
from pathlib import Path
from urllib.parse import urlparse

import pytest

from api import routes

ROOT = Path(__file__).parent.parent
BOOT_JS = ROOT / "static" / "boot.js"
NODE = shutil.which("node")

_STUB_OK = '''
class ExportError(RuntimeError):
    pass

def export_session(session_id="", fmt="md", output_dir="", **_kw):
    from pathlib import Path
    path = Path(output_dir) / ("hermes-" + session_id + "-full." + fmt)
    path.write_bytes(b"FULL-EXPORTED-BYTES")
    return {"ok": True, "files": [{"kind": fmt, "path": str(path)}]}
'''

_STUB_FAIL = '''
class ExportError(RuntimeError):
    pass

def export_session(**_kw):
    raise ExportError("chromium produced no PDF")
'''


class _Handler:
    def __init__(self):
        self.wfile = io.BytesIO()
        self.headers = {}
        self.status = None

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.headers[key] = value

    def end_headers(self):
        pass


def _install_plugin(tmp_path, source):
    plugin_dir = tmp_path / "plugins" / "session-export"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "exporter.py").write_text(source, encoding="utf-8")


def _patch_boundaries(monkeypatch, profile="default", active="default"):
    monkeypatch.setattr(routes, "get_session",
                        lambda sid: types.SimpleNamespace(profile=profile))
    monkeypatch.setattr(routes, "get_active_profile_name", lambda: active)
    monkeypatch.setattr(routes, "_profiles_match", lambda p, a: p == a)
    calls: list[tuple[str, int]] = []

    def _bad(handler, message, code=400):
        calls.append((str(message), code))
        return True

    monkeypatch.setattr(routes, "bad", _bad)
    return calls


def test_export_full_missing_session_id_is_400(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = _patch_boundaries(monkeypatch)
    routes._handle_session_export_full(_Handler(), urlparse("/api/session/export_full"))
    assert calls and calls[0][1] == 400


def test_export_full_rejects_html_format(monkeypatch, tmp_path):
    # HTML/JSON stay on the existing /api/session/export route; the plugin
    # renderer only knows md and pdf.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = _patch_boundaries(monkeypatch)
    routes._handle_session_export_full(
        _Handler(), urlparse("/api/session/export_full?session_id=abc&format=html"))
    assert calls and calls[0][1] == 400


def test_export_full_cross_profile_is_404(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = _patch_boundaries(monkeypatch, profile="other", active="default")
    routes._handle_session_export_full(
        _Handler(), urlparse("/api/session/export_full?session_id=abc&format=md"))
    assert calls and calls[0][1] == 404


def test_export_full_missing_plugin_is_501(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "absent-home"))
    calls = _patch_boundaries(monkeypatch)
    routes._handle_session_export_full(
        _Handler(), urlparse("/api/session/export_full?session_id=abc&format=md"))
    assert calls and calls[0][1] == 501


def test_export_full_streams_markdown_attachment(monkeypatch, tmp_path):
    _install_plugin(tmp_path, _STUB_OK)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = _patch_boundaries(monkeypatch)
    handler = _Handler()
    handled = routes._handle_session_export_full(
        handler, urlparse("/api/session/export_full?session_id=abc123&format=md"))
    body = handler.wfile.getvalue()
    assert handled is True and not calls
    assert handler.status == 200
    assert handler.headers["Content-Type"] == "text/markdown; charset=utf-8"
    assert handler.headers["Content-Disposition"] == 'attachment; filename="hermes-abc123-full.md"'
    assert body == b"FULL-EXPORTED-BYTES"
    assert int(handler.headers["Content-Length"]) == len(body)
    assert handler.headers["Cache-Control"] == "no-store"


def test_export_full_streams_pdf_attachment(monkeypatch, tmp_path):
    _install_plugin(tmp_path, _STUB_OK)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = _patch_boundaries(monkeypatch)
    handler = _Handler()
    routes._handle_session_export_full(
        handler, urlparse("/api/session/export_full?session_id=abc123&format=pdf"))
    assert not calls and handler.status == 200
    assert handler.headers["Content-Type"] == "application/pdf"
    assert handler.headers["Content-Disposition"] == 'attachment; filename="hermes-abc123-full.pdf"'
    assert handler.wfile.getvalue() == b"FULL-EXPORTED-BYTES"


def test_export_full_exporter_failure_is_502(monkeypatch, tmp_path):
    _install_plugin(tmp_path, _STUB_FAIL)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = _patch_boundaries(monkeypatch)
    routes._handle_session_export_full(
        _Handler(), urlparse("/api/session/export_full?session_id=abc&format=pdf"))
    assert calls and calls[0][1] == 502 and "chromium produced no PDF" in calls[0][0]


# --- browser wiring (same browser-free harness style as the subpath tests) ---


def _boot_source() -> str:
    return BOOT_JS.read_text(encoding="utf-8")


def _function_source(source: str, name: str) -> str:
    marker = f"function {name}("
    start = source.find(marker)
    assert start >= 0, f"{name} must be defined in product source"
    brace = source.find("{", start)
    assert brace >= 0
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unterminated {name}")


def _onclick_source(source: str, element_id: str) -> str:
    marker = f"$('{element_id}').onclick="
    start = source.find(marker)
    assert start >= 0, f"{element_id} must have an export click handler"
    arrow = source.find("()=>", start)
    assert arrow >= 0
    expression_start = arrow + len("()=>")
    if source[expression_start] != "{":
        end = source.find(";", expression_start)
        assert end >= 0
        return source[arrow:end]
    brace = expression_start
    assert brace >= 0
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[arrow : index + 1]
    raise AssertionError(f"unterminated {element_id} click handler")


def _run_full_export_actions(base_uri: str) -> list[dict[str, str]]:
    source = _boot_source()
    builder = _function_source(source, "_buildSessionExportFullUrl")
    md_handler = _onclick_source(source, "btnDownload")
    pdf_handler = _onclick_source(source, "btnExportPDF")
    program = json.dumps(f"{builder}\nreturn [{md_handler}, {pdf_handler}];")
    script = f"""
const document = {{
  baseURI: {json.dumps(base_uri)},
  createElement: () => ({{click() {{ clicked.push(this); }}}}),
}};
const location = {{href: {json.dumps(base_uri)}}};
const clicked = [];
const S = {{session: {{session_id: 'session /?&=✓'}}}};
const handlers = new Function('document', 'location', 'URL', 'S',
  {program},
)(document, location, URL, S);
handlers[0]();
handlers[1]();
const urls = clicked.map((anchor) => {{
  const url = new URL(anchor.href);
  return {{
    pathname: url.pathname,
    session_id: url.searchParams.get('session_id'),
    format: url.searchParams.get('format') || '',
    download: anchor.download || '',
  }};
}});
console.log(JSON.stringify(urls));
"""
    result = subprocess.run(
        [NODE, "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


@pytest.mark.skipif(NODE is None, reason="node is required for browser URL checks")
def test_full_export_urls_keep_root_and_subpath_mounts() -> None:
    for base_uri, expected_path in (
        ("https://example.test/", "/api/session/export_full"),
        ("https://example.test/hermes-webui/", "/hermes-webui/api/session/export_full"),
    ):
        md_export, pdf_export = _run_full_export_actions(base_uri)
        assert md_export == {
            "pathname": expected_path,
            "session_id": "session /?&=✓",
            "format": "md",
            "download": "hermes-session /?&=✓-full.md",
        }
        assert pdf_export["pathname"] == expected_path
        assert pdf_export["session_id"] == "session /?&=✓"
        assert pdf_export["format"] == "pdf"
        assert pdf_export["download"] == "hermes-session /?&=✓-full.pdf"


@pytest.mark.skipif(NODE is None, reason="node is required for browser URL checks")
def test_download_button_no_longer_builds_client_side_blob() -> None:
    handler = _onclick_source(_boot_source(), "btnDownload")
    assert "transcript()" not in handler and "createObjectURL" not in handler
    assert "_buildSessionExportFullUrl" in handler
