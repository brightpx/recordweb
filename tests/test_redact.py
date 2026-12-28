import json

from recordweb.analyzer.redact import redact_entry


def test_redact_masks_headers_cookies_and_nested_json():
    entry = {
        "request": {
            "method": "POST", "url": "http://x/api/login?token=abc123",
            "headers": [{"name": "Authorization", "value": "Bearer abc123"},
                        {"name": "X-Ok", "value": "visible"}],
            "cookies": [{"name": "session", "value": "s3cr3t"}],
            "postData": {"mimeType": "application/json",
                         "text": json.dumps({"user": "fan", "password": "pw-1", "nested": {"api_key": "k-9"}})},
        },
        "response": {"status": 200, "headers": [{"name": "Set-Cookie", "value": "sid=xyz"}],
                     "cookies": [], "content": {"mimeType": "application/json", "text": '{"token":"tok-1"}'}},
    }
    out = redact_entry(entry)
    blob = json.dumps(out)
    for secret in ("abc123", "s3cr3t", "pw-1", "k-9", "sid=xyz", "tok-1"):
        assert secret not in blob, secret
    assert "visible" in blob
    assert "fan" in blob
