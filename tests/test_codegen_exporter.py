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
    # first nav only, no duplicate goto (plus the _goto_app helper def)
    assert code.count("page.goto(") == 2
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
    # helper def + one deduped recorded goto (prelude uses the helper)
    assert code.count("page.goto(") == 2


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


def test_heal_script_replaces_ungrounded_specs_from_snapshot(tmp_path):
    from recordweb.exporter.codegen import heal_script, offline_locator_report

    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/login"),
        _ev(2, "click", selector={"tag": "button", "css": "#old-login-btn",
                                  "id": "old-login-btn", "ariaLabel": "SIGN IN"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "type": "password",
                                  "css": "#old-pw", "id": "old-pw"},
            input={"value": None, "value_length": 9, "field_type": "password"}),
    ])
    dom = bundle / "dom"
    dom.mkdir()
    (dom / "0001.html").write_text(
        "<html><body><form><label for='p1'>Password</label>"
        "<input id='p1' type='password'>"
        "<button id='new-login-btn' aria-label='SIGN IN'>›</button></form></body></html>",
        encoding="utf-8")
    script = tmp_path / "gen.py"
    script.write_text(generate_codegen_script(bundle), encoding="utf-8")
    before = offline_locator_report(bundle, script_path=script)
    assert not before["verified"]
    changed, note = heal_script(bundle, script)
    assert changed, note
    compile(script.read_text(encoding="utf-8"), str(script), "exec")
    after = offline_locator_report(bundle, script_path=script)
    assert after["verified"], after


def test_generated_act_fill_resolves_descendant_input(tmp_path):
    # Mendix textbox widgets: recorded locators resolve to the wrapper
    # <div>, not the <input> inside it. _act_fill must descend to the
    # editable element instead of timing out on the wrapper.
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/"),
        _ev(2, "click", selector={"tag": "button", "text": "Go", "css": "#go",
                                  "role": "button", "ariaLabel": "Go"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "type": "text", "css": "#n",
                                  "label": "Name"},
            input={"value": "x", "value_length": 1, "field_type": "text"}),
    ])
    ns = {"__name__": "gen_under_test", "__file__": str(tmp_path / "gen.py")}
    exec(generate_codegen_script(bundle), ns)
    filled = []

    class _Inner:
        def is_visible(self):
            return True

        def fill(self, value, **_k):
            filled.append(value)

    class _Wrapper:
        def count(self):
            return 1

        def nth(self, _i):
            return self

        def is_visible(self):
            return True

        def evaluate(self, _expr, *_a):
            return "DIV|0"

        def locator(self, _sel):
            inner = _Inner()
            inner.count = lambda: 1
            inner.first = inner
            inner.nth = lambda _i: inner
            return inner

    class _Page:
        def locator(self, _sel):
            return _Wrapper()

        def wait_for_timeout(self, _ms):
            return None

    ns["_act_fill"](_Page(), [("css", "#wrap")], "hello", "desc", timeout=5)
    assert filled == ["hello"]


def test_generated_act_helpers_convert_element_errors_to_timeout(tmp_path):
    # Regression (live create-flow replay): a fill locator resolving to a
    # <label> made Playwright raise immediately, escaping the caller's
    # `except TimeoutError` soft-skip and killing the whole script.
    # Helpers must retry until the deadline, then raise TimeoutError.
    import pytest

    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/login"),
        _ev(2, "click", selector={"tag": "button", "text": "Go", "css": "#go",
                                  "role": "button", "ariaLabel": "Go"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "type": "text", "css": "#name",
                                  "label": "Name"},
            input={"value": "x", "value_length": 1, "field_type": "text"}),
    ])
    ns = {"__name__": "gen_under_test", "__file__": str(tmp_path / "gen.py")}
    exec(generate_codegen_script(bundle), ns)

    class _BadLoc:
        def count(self):
            return 1

        def nth(self, _i):
            return self

        def is_visible(self):
            return True

        def fill(self, *_a, **_k):
            raise Exception("Element is not an <input> element")

        def click(self, **_k):
            raise Exception("element is not clickable")

    class _Page:
        def locator(self, _sel):
            return _BadLoc()

        def wait_for_timeout(self, _ms):
            return None

    with pytest.raises(TimeoutError):
        ns["_act_fill"](_Page(), [("css", "#x")], "v", "desc", timeout=1)
    with pytest.raises(TimeoutError):
        ns["_act_click"](_Page(), [("css", "#x")], "desc", timeout=1)


def _fill_for(label, value=None, **sel_extra):
    from recordweb.exporter.codegen import _fill_expr

    sel = {"tag": "input", "type": "text", "label": label}
    sel.update(sel_extra)
    return _fill_expr(sel, {"value": value, "field_type": "text"})


def test_fill_expr_fresh_data_for_masked_fields():
    # masked (value None) form fields must get deterministic fresh data,
    # never an empty string that silently submits nothing
    assert _fill_for("เลขที่บัตร") == "_fresh_thai_id(_rng)"
    assert _fill_for("ชื่อ [ไทย]") == "_fresh_first_name(_rng, False)"
    assert _fill_for("ชื่อกลาง [ไทย]") == "_fresh_first_name(_rng, False)"
    assert _fill_for("นามสกุล [ไทย]") == "_fresh_last_name(_rng, False)"
    assert _fill_for("ชื่อ [อังกฤษ]") == "_fresh_first_name(_rng, True)"
    assert _fill_for("นามสกุล [อังกฤษ]") == "_fresh_last_name(_rng, True)"
    assert _fill_for("วันเดือนปีเกิด") == "_fresh_birth_date(_rng)"
    assert _fill_for("วันที่ออกบัตร") == "_fresh_issue_date(_rng)"
    assert _fill_for("วันหมดอายุบัตร") == "_fresh_expiry_date(_rng)"
    assert _fill_for("วันที่เริ่มงาน") == "_fresh_date(_rng)"
    assert _fill_for("หมายเหตุ") == "_fresh_text(_rng)"
    # username fields must never get a fresh person name
    assert _fill_for("User name", "Karn_CC_Checker01") == repr("Karn_CC_Checker01")
    assert _fill_for("Username") == 'os.environ.get("RW_MAKER_USER", "")'
    # recorded names are still regenerated, not replayed verbatim
    assert _fill_for("ชื่อ [ไทย]", "สมชาย เดิม") == "_fresh_first_name(_rng, False)"
    # plain recorded text with no semantic pattern stays verbatim
    assert _fill_for("Notes", "hello") == repr("hello")


def test_generated_fresh_helpers_produce_valid_values(tmp_path):
    from datetime import date, datetime

    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/"),
        _ev(2, "click", selector={"tag": "button", "text": "Go", "css": "#go",
                                  "role": "button", "ariaLabel": "Go"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "type": "text", "css": "#n",
                                  "label": "Name"},
            input={"value": "x", "value_length": 1, "field_type": "text"}),
    ])
    ns = {"__name__": "gen_under_test", "__file__": str(tmp_path / "gen.py")}
    exec(generate_codegen_script(bundle), ns)
    rng = ns["_rng"]
    thai_id = ns["_fresh_thai_id"](rng)
    assert len(thai_id) == 13 and thai_id.isdigit()
    total = sum(int(ch) * (13 - i) for i, ch in enumerate(thai_id[:12]))
    assert (11 - (total % 11)) % 10 == int(thai_id[12])
    assert ns["_fresh_first_name"](rng, False)
    assert ns["_fresh_last_name"](rng, True)
    assert ns["_fresh_text"](rng)
    birth = datetime.strptime(ns["_fresh_birth_date"](rng), "%d/%m/%Y").date()
    assert birth.year <= 2005
    expiry = datetime.strptime(ns["_fresh_expiry_date"](rng), "%d/%m/%Y").date()
    assert expiry > date.today()


def test_combobox_select_fill_becomes_choose_action(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/form"),
        _ev(2, "input", selector={"tag": "select", "role": "combobox",
                                  "label": "เพศ", "text": "ชาย\nหญิง\nไม่ระบุ"},
            input={"value": None, "value_length": 0, "field_type": "select"}),
        _ev(3, "click", selector={"tag": "button", "text": "Save", "css": "#save",
                                  "role": "button", "ariaLabel": "Save"},
            point={"x": 1, "y": 2}),
    ])
    code = generate_codegen_script(bundle)
    assert "_act_choose" in code
    assert "'ชาย'" in code


def test_combobox_toggle_fill_option_becomes_single_choose(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/form"),
        _ev(2, "click", selector={"tag": "div", "css": "#downshift-1-toggle-button > div"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "role": "combobox",
                                  "label": "คำนำหน้าชื่อ", "type": "text"},
            input={"value": None, "value_length": 3, "field_type": "text"}),
        _ev(4, "click", selector={"tag": "div", "text": "Mr.", "css": "#opt-mr"},
            point={"x": 3, "y": 4}),
        _ev(5, "click", selector={"tag": "button", "text": "Save", "css": "#save",
                                  "role": "button", "ariaLabel": "Save"},
            point={"x": 1, "y": 2}),
    ])
    code = generate_codegen_script(bundle)
    assert "_act_choose" in code
    assert "'Mr.'" in code
    # the option click is consumed by the choose action, not re-emitted
    assert code.count("#opt-mr") == 0
    # recorded toggle clicks are dropped: downshift-N ids are runtime
    # counters that shift between sessions, and _act_choose opens the
    # list itself via the widget's own toggle button found in the DOM
    assert "#downshift-1-toggle-button" not in code
    assert "ArrowDown" in code


def test_combobox_fill_before_save_button_not_consumed_as_option(tmp_path):
    # Regression: a combobox search fill followed by a Save button click
    # must not turn "Save" into the combobox option.
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/form"),
        _ev(2, "click", selector={"tag": "div", "css": "#downshift-1-toggle-button > div"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "role": "combobox",
                                  "label": "จังหวัด", "type": "text"},
            input={"value": None, "value_length": 4, "field_type": "text"}),
        _ev(4, "click", selector={"tag": "button", "text": "Save", "css": "#save",
                                  "role": "button", "ariaLabel": "Save"},
            point={"x": 3, "y": 4}),
    ])
    code = generate_codegen_script(bundle)
    # unconsumed combobox search becomes choose-first-option, and the
    # Save button must not be swallowed as the option
    assert "_act_choose(page, [" in code
    assert "_act_click(page" in code  # Save stays a plain click


def test_choose_option_refined_from_later_snapshot_display(tmp_path):
    # The recorded select's option list starts with an unchosen first
    # option; the actually-chosen value is visible in later snapshots as
    # static display text and must win.
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/form"),
        _ev(2, "input", selector={"tag": "select", "role": "combobox",
                                  "id": "w.dept_jnm_126", "label": "แผนก",
                                  "text": "Customer\nCustomer Management 1\nRelationship Manager"},
            input={"value": None, "value_length": 18, "field_type": "select-one"}),
        _ev(3, "click", selector={"tag": "button", "text": "Save", "css": "#save",
                                  "role": "button", "ariaLabel": "Save"},
            point={"x": 1, "y": 2}),
    ])
    dom = bundle / "dom"
    dom.mkdir()
    (dom / "0001.html").write_text(
        '<html><body><label for="w.dept_nsi_133" id="w.dept_nsi_133-label">แผนก</label>'
        '<div class="mx-compound-control"><div class="form-control-static">'
        'Customer Management 1</div></div></body></html>',
        encoding="utf-8")
    code = generate_codegen_script(bundle)
    assert "_act_choose" in code
    assert "'Customer Management 1'" in code


def test_combobox_typed_value_plus_enter_becomes_choose(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/form"),
        _ev(2, "click", selector={"tag": "div", "css": "#downshift-1-toggle-button > div"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "role": "combobox", "id": "city",
                                  "label": "จังหวัด", "type": "text"},
            input={"value": "กรุงเทพ", "value_length": 8, "field_type": "text"}),
        _ev(4, "key", key="Enter",
            selector={"tag": "input", "role": "combobox", "id": "city",
                      "label": "จังหวัด", "type": "text"}),
        _ev(5, "click", selector={"tag": "button", "text": "Save", "css": "#save",
                                  "role": "button", "ariaLabel": "Save"},
            point={"x": 3, "y": 4}),
    ])
    code = generate_codegen_script(bundle)
    assert "_act_choose(page, [" in code
    assert "'กรุงเทพ'" in code
    assert 'keyboard.press("Enter")' not in code  # consumed by choose


def test_combobox_typed_value_without_key_becomes_choose(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/form"),
        _ev(2, "input", selector={"tag": "input", "role": "combobox", "id": "city",
                                  "label": "จังหวัด", "type": "text"},
            input={"value": "เชียงใหม่", "value_length": 9, "field_type": "text"}),
        _ev(3, "click", selector={"tag": "button", "text": "Save", "css": "#save",
                                  "role": "button", "ariaLabel": "Save"},
            point={"x": 3, "y": 4}),
    ])
    code = generate_codegen_script(bundle)
    assert "_act_choose(page, [" in code
    assert "'เชียงใหม่'" in code


def test_checker_ref_click_uses_captured_ref_not_recorded_literal(tmp_path):
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/form"),
        _ev(2, "click", selector={"tag": "button", "text": "Sent for Approval",
                                  "css": "#submit", "role": "button",
                                  "ariaLabel": "Sent for Approval"},
            point={"x": 1, "y": 2}),
        _ev(3, "click", selector={"tag": "span", "text": "C1234567", "css": "#row1"},
            point={"x": 3, "y": 4}),
        _ev(4, "click", selector={"tag": "button", "text": "Approve", "css": "#ok",
                                  "role": "button", "ariaLabel": "Approve"},
            point={"x": 5, "y": 6}),
    ])
    code = generate_codegen_script(bundle)
    assert "_find_customer_ref" in code
    assert "_act_click_ref" in code
    assert "_customer_ref" in code
    # recorded ref must not be emitted as a text locator spec (it is only
    # allowed as the last-resort fallback argument)
    assert "('text', 'C1234567'" not in code


def test_codegen_emits_login_prelude_when_recording_had_none(tmp_path):
    # Recordings made on an already-authenticated profile contain no
    # login actions; the rerun script must still be able to sign in
    # from a logged-out profile (soft prelude, env-based credentials).
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/home"),
        _ev(2, "click", selector={"tag": "a", "text": "Overview", "css": "#ov",
                                  "role": "link", "ariaLabel": "Overview"},
            point={"x": 1, "y": 2}),
        _ev(3, "input", selector={"tag": "input", "type": "text", "css": "#q",
                                  "label": "Search"},
            input={"value": "abc", "value_length": 3, "field_type": "text"}),
    ])
    code = generate_codegen_script(bundle)
    compile(code, "gen.py", "exec")
    assert "RW_MAKER_USER" in code
    assert "RW_MAKER_PASSWORD" in code
    # prelude must navigate first (fresh page is about:blank)
    assert code.index("page.goto") < code.index("_act_logout_soft(page)")
    assert code.index("_act_logout_soft(page)") < code.index("#ov")


def test_specs_collapse_duplicated_label_name():
    # Collector labelTextOf can join the same label twice
    # ("สัญชาติ สัญชาติ"); role/label specs with the doubled name
    # never match the live element.
    from recordweb.exporter.codegen import _specs_for

    specs = _specs_for({"tag": "input", "role": "combobox",
                        "label": "สัญชาติ สัญชาติ", "ariaLabel": "สัญชาติ สัญชาติ",
                        "type": "text", "css": "#comboBox1"})
    assert ("role", "combobox", "สัญชาติ") in specs
    assert ("label", "สัญชาติ") in specs
    assert ("role", "combobox", "สัญชาติ สัญชาติ") not in specs


def test_username_click_before_password_fill_is_soft(tmp_path):
    # Checker-login cluster: click username field -> fill user -> fill
    # password. The click must be soft too (form absent when the
    # previous logout/switch did not land on the login page).
    bundle = _write_clicks(tmp_path, [
        _ev(1, "nav", url="https://ex.test/home"),
        _ev(2, "input", selector={"tag": "input", "type": "password", "css": "#pw0"},
            input={"value": None, "value_length": 9, "field_type": "password"}),
        _ev(3, "click", selector={"tag": "button", "text": "Home", "css": "#home",
                                  "role": "button", "ariaLabel": "Home"},
            point={"x": 1, "y": 2}),
        _ev(4, "click", selector={"tag": "input", "type": "text", "id": "usernameInput",
                                  "css": "#usernameInput"},
            point={"x": 3, "y": 4}),
        _ev(5, "input", selector={"tag": "input", "type": "text", "id": "usernameInput",
                                  "css": "#usernameInput", "label": "Username"},
            input={"value": "someone", "value_length": 7, "field_type": "text"}),
        _ev(6, "input", selector={"tag": "input", "type": "password", "css": "#pw"},
            input={"value": None, "value_length": 9, "field_type": "password"}),
        _ev(7, "key", key="Enter",
            selector={"tag": "input", "type": "password", "css": "#pw"}),
    ])
    code = generate_codegen_script(bundle)
    line = next(ln for ln in code.splitlines() if "#usernameInput" in ln and "_act_click" in ln)
    assert "timeout=6" in line, line


def test_codegen_returns_empty_when_too_few_actions(tmp_path):
    bundle = _write_clicks(tmp_path, [_ev(1, "nav", url="https://ex.test/")])
    assert generate_codegen_script(bundle) == ""
    empty = tmp_path / "empty.record"
    empty.mkdir()
    assert generate_codegen_script(empty) == ""
