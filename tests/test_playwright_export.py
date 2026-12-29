import json

from recordweb.bundle.writer import BundleWriter
from recordweb.exporter.playwright_test import (
    build_playwright_test,
    filter_llm_assertions,
)


def _bundle(tmp_path):
    w = BundleWriter(tmp_path / "flow.record", meta={"start_url": "https://shop.example/"})
    w.append_entry({
        "id": "1", "seq": 1, "startedDateTime": "t",
        "request": {"method": "GET", "url": "https://shop.example/", "headers": []},
        "response": {"status": 200,
                     "headers": [{"name": "Content-Type", "value": "text/html"}],
                     "content": {"mimeType": "text/html"}},
        "resourceType": "document"},
        resp_body=b"<html><head><title>Shop Home</title></head><body></body></html>")
    clicks = [
        {"seq": 1, "type": "nav", "url": "https://shop.example/"},
        {"seq": 2, "type": "nav", "url": "https://shop.example/"},  # dup -> skipped
        {"seq": 3, "type": "click", "url": "https://shop.example/",
         "point": {"x": 10, "y": 20},
         "selector": {"css": "a.nav", "text": "Books"}},
        {"seq": 4, "type": "input", "url": "https://shop.example/books",
         "point": {"x": 30, "y": 40},
         "selector": {"css": "#q", "id": "q"},
         "input": {"value": "dune"}},
        {"seq": 5, "type": "input", "url": "https://shop.example/books",
         "point": {"x": 30, "y": 40},
         "selector": {"css": "#pw", "id": "pw"},
         "input": {"value": None}},
        {"seq": 6, "type": "scroll", "url": "https://shop.example/books",
         "scroll_x": 0, "scroll_y": 500},
        {"seq": 7, "type": "click", "url": "https://shop.example/books",
         "point": {"x": 99, "y": 88},
         "selector": {"css": "div > div > button"}},
        {"seq": 8, "type": "nav", "url": "https://js.stripe.com/v3/outer.html"},
    ]
    for c in clicks:
        w.append_jsonl("clicks.jsonl", c)
    w.finalize()
    from recordweb.bundle.reader import read_bundle
    return read_bundle(tmp_path / "flow.record")


def test_build_playwright_python_from_clicks(tmp_path):
    code = build_playwright_test(_bundle(tmp_path), lang="python")
    assert 'page.goto("https://shop.example/")' in code
    assert code.count("page.goto") == 1  # duplicate nav skipped
    assert "stripe.com" not in code  # third-party iframe nav noise dropped
    # strong text selector preferred for click
    assert 'page.get_by_text("Books"' in code
    # input with recorded value fills; masked value gets a TODO comment
    assert '.fill("dune")' in code
    assert "masked" in code
    # coordinate fallback for generic-css click
    assert "page.mouse.click(99" in code
    # final title assertion derived from recorded HTML
    assert "to_have_title" in code and "Shop Home" in code
    compile(code, "<generated>", "exec")  # must be valid Python


def test_build_playwright_ts_from_clicks(tmp_path):
    code = build_playwright_test(_bundle(tmp_path), lang="ts")
    assert "await page.goto(" in code
    assert "getByText" in code
    assert "expect(page).toHaveTitle" in code


def test_filter_llm_assertions_whitelist():
    lines = [
        'expect(page.get_by_text("Books")).to_be_visible()',
        'assert page.title() == "Shop Home"',
        'import os; os.system("rm -rf /")',
        'expect(__import__("os").getcwd()).to_be_visible()',
        "page.goto('https://evil.example')",
    ]
    kept = filter_llm_assertions(lines)
    assert kept == [
        'expect(page.get_by_text("Books")).to_be_visible()',
        'assert page.title() == "Shop Home"',
    ]
