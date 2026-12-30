"""Ensure visual evidence is navigable offline on large and small screens."""

from pathlib import Path

import pytest

from scripts.agent_lab.tool_recording import ARCHIVE
from scripts.tool_report import export


@pytest.mark.parametrize("width", [375, 1280])
def test_tool_report_filters_and_compares_the_same_sample(browser, tmp_path: Path, width):
    from playwright.sync_api import expect

    path = tmp_path / "index.html"
    export(ARCHIVE, path)
    context = browser.new_context(offline=True, viewport={"width": width, "height": 860})
    try:
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(path.as_uri())
        expect(page.locator("#count")).to_contain_text("72 / 72")
        expect(page.locator("#selected")).to_contain_text("T17")
        expect(page.locator("#selected")).to_contain_text("丹东")
        expect(page.locator("#selected")).to_contain_text("烟台")
        page.locator("[data-filter=loss]").click()
        expect(page.locator("#count")).to_contain_text("5 / 72")
        page.locator("[data-filter=gain]").click()
        expect(page.locator("#count")).to_contain_text("3 / 72")
        page.locator("[data-group='工具故障']").click()
        expect(page.locator("#count")).to_contain_text("9 / 72")
        page.locator("[data-filter=rollback]").click()
        page.locator("[data-key='T31-73']").click()
        expect(page.locator("#selected")).to_contain_text("已回滚")
        page.locator(".version summary").last.click()
        expect(page.locator(".version pre").last).to_contain_text("calendar.preview")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#query").fill("nonexistent")
        expect(page.locator("#selected")).to_contain_text("没有匹配")
        page.locator("#selected button").click()
        expect(page.locator("#count")).to_contain_text("72 / 72")
        assert not errors
    finally:
        context.close()
