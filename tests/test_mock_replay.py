import json

from fastapi.testclient import TestClient

from recordweb.bundle.writer import BundleWriter
from recordweb.replay.mock_server import ReplayConfig, create_app


def _bundle(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    def e(seq, method, url, resp_body, status=200, rt="fetch", qs=None):
        return {"id": str(seq), "seq": seq, "startedDateTime": "t",
                "request": {"method": method, "url": url, "headers": [], "queryString": qs or []},
                "response": {"status": status,
                             "headers": [{"name": "Content-Type", "value": "application/json"}],
                             "content": {"mimeType": "application/json"}},
                "resourceType": rt}, resp_body
    rows = [
        e(1, "POST", "http://orig/api/login", b'{"token":"tok-recorded"}'),
        e(2, "GET", "http://orig/api/seats?zone=A", b'{"seats":["A1"]}', qs=[{"name": "zone", "value": "A"}]),
        e(3, "POST", "http://orig/api/orders", b'{"orderId":"ORD-1"}', status=201),
        e(4, "GET", "http://orig/api/orders/111", b'{"orderId":"ORD-111"}'),
        e(5, "GET", "http://orig/api/orders/222", b'{"orderId":"ORD-222"}'),
    ]
    for ent, body in rows:
        w.append_entry(ent, resp_body=body)
    w.finalize()
    return tmp_path / "b.record"


def test_replay_matches_despite_volatile_auth(tmp_path):
    client = TestClient(create_app(_bundle(tmp_path)))
    r = client.post("/api/login", json={"user": "someone-else", "password": "whatever"})
    assert r.status_code == 200 and r.json()["token"] == "tok-recorded"
    r = client.get("/api/seats?zone=A", headers={"Authorization": "Bearer totally-different-token"})
    assert r.status_code == 200 and r.json()["seats"] == ["A1"]
    r = client.post("/api/orders", json={"seat": "B9"})
    assert r.status_code == 201


def test_replay_query_mismatch_and_unknown_404(tmp_path):
    client = TestClient(create_app(_bundle(tmp_path)))
    assert client.get("/api/seats").status_code == 404
    r = client.get("/api/never-recorded")
    assert r.status_code == 404
    assert r.json()["path"] == "/api/never-recorded"


def test_mock_root_shows_landing_page_not_404(tmp_path):
    client = TestClient(create_app(_bundle(tmp_path)))
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    assert "/api/seats" in r.text  # links to recorded paths


def test_replay_strict_sequence(tmp_path):
    client = TestClient(create_app(_bundle(tmp_path),
                                   ReplayConfig(strict_sequence=True)))
    assert client.get("/api/orders/999").json()["orderId"] == "ORD-111"
    assert client.get("/api/orders/888").json()["orderId"] == "ORD-222"
    assert client.get("/api/orders/777").status_code == 404
