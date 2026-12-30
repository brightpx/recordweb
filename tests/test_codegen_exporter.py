import json

from recordweb.exporter.codegen import generate_codegen_script


def _write_clicks(tmp_path, events):
    bundle = tmp_path / "b.record"
    bundle.mkdir()
    (bundle / "clicks.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events), encoding="utf-8")
    return bundle


def _ev(seq, type_, **kw):
    base = {"seq": seq, "type": type_, "url": "https://ex.test/",
            "t_offset_ms": seq * 100, "viewport": {"w": 1280, "h": 900}}
    base.update(kw)
    return base


def test_codegen_scored_locators_and_env_fills(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/login"),
        _ev(2, "input", selector={"tag": "input", "type": "text", "name": "username",
                                  "css": "#txtUser_qqt_1", "text": "",
                                  "role": "textbox", "label": "Username"},
            input={"value": None, "value_length": 12, "field_type": "text"}),
        _ev(3, "input", selector={"tag": "input", "type": "password", "css": "#pw",
                                  "role": "textbox", "label": "Password"},
            input={"value": None, "value_length": 9, "field_type": "password"}),
        _ev(4, "click", selector={"tag": "button", "text": "SIGN IN",
                                  "css": "div > button:nth-of-type(1)",
                                  "role": "button", "ariaLabel": "SIGN IN"},
            point={"x": 10, "y": 20}),
        _ev(5, "input", selector={"tag": "input", "type": "text", "name": "phone",
                                  "css": "#ph", "role": "textbox", "label": "เบอร์โทรศัพท์"},
            input={"value": "0812345678", "value_length": 10, "field_type": "text"}),
    ])
    code = generate_codegen_script(bundle)
    compile(code, "codegen.py", "exec")
    # first nav only, no duplicate goto
    assert code.count("goto") == 1
    # role+name preferred for the button, label locator for username
    assert "get_by_role" in code and "SIGN IN" in code
    assert "get_by_label" in code
    # recorded phone value must not appear verbatim; env generator used instead
    assert "0812345678" not in code
    assert "fresh_phone" in code
    # password fill comes from env (sensitive input values are never recorded)
    assert "RW_MAKER_PASSWORD" in code


def test_codegen_password_input_gets_type_fallback_first(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/login"),
        _ev(2, "input", selector={"tag": "input", "type": "password",
                                  "id": "passwordInput", "css": "#passwordInput"},
            input={"value": None, "value_length": 9, "field_type": "password"}),
        _ev(3, "click", selector={"tag": "button", "text": "SIGN IN",
                                  "css": "#btn", "role": "button",
                                  "ariaLabel": "SIGN IN"},
            point={"x": 1, "y": 2}),
    ])
    code = generate_codegen_script(bundle)
    assert "input[type='password']" in code
    assert code.index("input[type='password']") < code.index("#passwordInput")
    # login prelude actions are soft-wrapped (already-logged-in profiles)
    assert "except TimeoutError" in code
    # a logout attempt is emitted before password fills (checker switch)
    assert "_act_logout_soft(page)" in code


def test_codegen_prefers_recorded_best_spec(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/"),
        _ev(2, "click", selector={"tag": "button", "text": "SIGN IN",
                                  "css": "div > button:nth-of-type(1)",
                                  "role": "button", "ariaLabel": "SIGN IN",
                                  "best": {"spec": ["role", "button", "SIGN IN"],
                                           "score": 100, "count": 1, "index": 0}},
            point={"x": 1, "y": 2}),
        _ev(3, "click", selector={"tag": "a", "text": "Next", "css": "#next",
                                  "role": "link", "ariaLabel": "Next"},
            point={"x": 3, "y": 4}),
    ])
    code = generate_codegen_script(bundle)
    role_pos = code.index('("role", \'button\', \'SIGN IN\')') \
        if '("role", \'button\', \'SIGN IN\')' in code else code.index("SIGN IN")
    css_pos = code.index("div > button:nth-of-type(1)")
    assert role_pos < css_pos
    # runtime helper enforces exactly-one-visible uniqueness
    assert "visible_matches" in code


def test_codegen_skips_duplicate_nav_and_submit(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/"),
        _ev(2, "nav", url="https://ex.test/"),
        _ev(3, "click", selector={"tag": "button", "text": "Go", "css": "#go",
                                  "role": "button", "ariaLabel": "Go"},
            point={"x": 1, "y": 2}),
        _ev(4, "submit", selector={"tag": "form", "css": "form"}),
        _ev(5, "click", selector={"tag": "a", "text": "Next", "css": "#next",
                                  "role": "link", "ariaLabel": "Next"},
            point={"x": 3, "y": 4}),
    ])
    code = generate_codegen_script(bundle)
    assert code.count("goto") == 1


def test_offline_locator_report_grounds_actions_in_snapshots(tmp_path):
    from recordweb.exporter.codegen import offline_locator_report

    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/login"),
        _ev(2, "click", selector={"tag": "button", "text": "SIGN IN",
                                  "css": "#btn", "role": "button",
                                  "ariaLabel": "SIGN IN"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "type": "password",
                                  "css": "#pw", "role": "textbox", "label": "Password"},
            input={"value": None, "value_length": 9, "field_type": "password"}),
    ])
    dom = bundle / "dom"
    dom.mkdir()
    (dom / "0001.html").write_text(
        "<html><body><form><label for='pw'>Password</label>"
        "<input id='pw' type='password'>"
        "<button id='btn'>SIGN IN</button></form></body></html>",
        encoding="utf-8")
    report = offline_locator_report(bundle)
    assert report["available"] is True
    assert report["verified"] is True
    assert len(report["actions"]) == 2
    assert all(a["grounded"] for a in report["actions"])


def test_offline_locator_report_detects_missing_element(tmp_path):
    from recordweb.exporter.codegen import offline_locator_report

    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/login"),
        _ev(2, "click", selector={"tag": "button", "text": "NOPE",
                                  "css": "#missing", "role": "button",
                                  "ariaLabel": "NOPE"},
            point={"x": 1, "y": 2}),
    ])
    dom = bundle / "dom"
    dom.mkdir()
    (dom / "0001.html").write_text("<html><body><p>hi</p></body></html>",
                                   encoding="utf-8")
    report = offline_locator_report(bundle)
    assert report["available"] is True
    assert report["verified"] is False


def test_codegen_returns_empty_when_too_few_actions(tmp_path):
    bundle = _write_clicks(tmp_path, [_ev(1, "nav", url="https://ex.test/")])
    assert generate_codegen_script(bundle) == ""
    empty = tmp_path / "empty.record"
    empty.mkdir()
    assert generate_codegen_script(empty) == ""
