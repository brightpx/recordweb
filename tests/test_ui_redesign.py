"""UI redesign contract: midnight theme + usable inspector/export/status."""
from fastapi.testclient import TestClient

from recordweb.server.app import create_app


def test_midnight_theme_and_layout(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert 'data-theme="midnight"' in html
    for element_id in ("status-pill", "record-panel", "bundle-list", "stats-cards",
                       "catalog-panel", "variables-panel", "entries-table",
                       "inspector", "export-bar", "replay-area", "raw-warning",
                       "filter-input", "kind-filter", "active-template-chip",
                       "resume-btn", "resume-mode"):
        assert f'id="{element_id}"' in html, element_id
    css = client.get("/static/style.css").text
    assert "--bg:" in css and "#070b16" in css  # midnight background token
    assert ".method-get" in css and ".inspector" in css


def test_app_js_has_structured_inspector_and_actions(tmp_path):
    client = TestClient(create_app(tmp_path))
    js = client.get("/static/app.js").text
    # structured inspector instead of raw JSON dump only
    assert "renderInspector" in js
    assert "headersTable" in js
    # per-entry curl copy/download + bundle-level exports with redaction toggle
    assert "/export/" in js and '"curl"' in js
    assert "redacted" in js
    # resume-recording button wired to the resume endpoint
    assert "/api/record/resume" in js
    # replay shows its URL inline (no alert), status polling drives the pill
    assert "replay-area" in js
    assert "pollStatus" in js
    assert "alert(" not in js  # toasts instead of modal alerts
