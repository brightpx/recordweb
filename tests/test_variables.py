from recordweb.analyzer.variables import find_variables
from recordweb.bundle.reader import read_bundle
from recordweb.bundle.writer import BundleWriter


def test_find_variables_token_flows_to_next_requests(tmp_path):
    w = BundleWriter(tmp_path / "b.record", meta={})
    def e(seq, method, url, headers=None, resp=None, req_body=None):
        ent = {"id": str(seq), "seq": seq, "startedDateTime": "t",
               "request": {"method": method, "url": url, "headers": headers or [],
                           "postData": {"text": req_body.decode()} if req_body else None},
               "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json"}}}
        return ent, req_body, resp
    rows = [
        e(1, "POST", "http://x/api/login", resp=b'{"token":"tok-secret-99","expiresIn":300}'),
        e(2, "GET", "http://x/api/seats", headers=[{"name": "Authorization", "value": "Bearer tok-secret-99"}], resp=b'{"seats":[]}'),
        e(3, "POST", "http://x/api/orders", headers=[{"name": "Authorization", "value": "Bearer tok-secret-99"}],
          req_body=b'{"seat":"A1"}', resp=b'{"orderId":"ORD-918273"}'),
        e(4, "GET", "http://x/api/orders/ORD-918273", headers=[{"name": "Authorization", "value": "Bearer tok-secret-99"}], resp=b'{}'),
    ]
    for ent, rb, resp in rows:
        w.append_entry(ent, req_body=rb, resp_body=resp)
    w.finalize()
    bundle = read_bundle(tmp_path / "b.record")
    variables = find_variables(bundle)
    by_name = {v["name"]: v for v in variables}
    assert "token" in by_name
    assert by_name["token"]["used_in_seqs"] == [2, 3, 4]
    assert "orderId" in by_name
    assert by_name["orderId"]["used_in_seqs"] == [4]
    assert "expiresIn" not in by_name  # 300 is too generic/short to be a variable
