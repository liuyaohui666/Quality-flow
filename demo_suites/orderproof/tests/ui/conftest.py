import os
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when == "call":
        item.ui_failed = report.failed


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as driver:
        chromium = driver.chromium.launch()
        try:
            yield chromium
        finally:
            chromium.close()


@pytest.fixture
def page(browser, request):
    viewport = getattr(request, "param", {"width": 1366, "height": 900})
    context = browser.new_context(viewport=viewport, locale="zh-CN")
    context.tracing.start(screenshots=True, snapshots=True, sources=True)
    tab = context.new_page()
    tab.set_default_timeout(5000)
    try:
        yield tab
    finally:
        try:
            if getattr(request.node, "ui_failed", False):
                folder = Path(os.getenv("ORDERPROOF_ARTIFACTS", "artifacts")) / request.node.name
                folder.mkdir(parents=True, exist_ok=True)
                tab.screenshot(path=folder / "failure.png")
                tab.screenshot(path=folder / "full-page.png", full_page=True)
                context.tracing.stop(path=folder / "trace.zip")
                print(f"浏览器失败证据 {folder}")
            else:
                context.tracing.stop()
        finally:
            context.close()
