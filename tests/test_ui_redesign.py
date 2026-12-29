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
                       "resume-btn", "resume-mode", "progress-bar",
                       "click-mode", "resume-click-mode"):
        assert f'id="{element_id}"' in html, element_id
    css = client.get("/static/style.css").text
    assert "--bg:" in css and "#070b16" in css  # midnight background token
    assert ".method-get" in css and ".inspector" in css
    # animations + progressbar + busy-button states
    assert "@keyframes fadeUp" in css and "@keyframes progress-slide" in css
    assert "#progress-bar" in css and ".btn.busy" in css
    assert "prefers-reduced-motion" in css
    # skeleton loading placeholders (shimmer) for first-open / bundle switch
    assert ".skeleton" in css and "@keyframes shimmer" in css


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
    # pollStatus must sync the mock button from server replay state
    assert "replay_port" in js and "replay_running" in js
    # primary replay button opens the HTML web replay, API mock is secondary
    assert "/replay-browser" in js and "เปิดเว็บ replay" in js
    assert "browser_replay_running" in js
    # click-playback button in the replay bar
    assert "เล่นคลิกตาม recording" in js and "play_clicks" in js
    # global progress + busy-button handling wired through apiFetch/setBusy
    assert "apiFetch" in js and "setBusy" in js and "progressBump" in js
    # skeleton placeholders shown while bundles/detail are loading
    assert "renderSkeletons" in js and "skeleton" in js
    # per-card delete button in the sidebar (two-step inline confirm)
    assert "delete-btn" in js and "DELETE" in js
    # bundle detail fetches run in parallel, not sequentially
    assert "Promise.all" in js
    assert "alert(" not in js  # toasts instead of modal alerts
