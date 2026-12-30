"""Playwright runs only for this test directory."""

import pytest


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as automation:
        instance = automation.chromium.launch()
        yield instance
        instance.close()
