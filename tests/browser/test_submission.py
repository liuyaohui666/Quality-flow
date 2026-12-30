"""Chromium against the isolated API. Only the response after a real commit is lost."""

import os
import re

import pytest


@pytest.fixture
def page(browser):
    context = browser.new_context()
    try:
        tab = context.new_page()
        tab.set_default_timeout(8000)
        tab.goto(os.environ["QUALITY_FLOW_API_URL"] + "/ui/")
        yield tab
    finally:
        context.close()


def _form(page, suite="demo-api", scenario="ok"):
    page.locator(".nav-item[data-view=create]").click()
    page.locator("#test-type-select").select_option("api")
    page.locator("#suite-select").select_option(suite)
    if suite == "demo-api":
        page.locator("[data-parameter=scenario]").select_option(scenario)


def _lose_first_receipt(page, *, failure="http"):
    accepted = []

    def send(route):
        if route.request.method != "POST":
            route.continue_()
            return
        real = route.fetch()
        assert real.status == 202, real.status
        accepted.append((route.request.headers["idempotency-key"], real.json()["run_id"]))
        if len(accepted) > 1:
            route.fulfill(response=real)
        elif failure == "http":
            route.fulfill(status=503, json={"detail": "Response unavailable"})
        else:
            route.abort()

    page.route("**/api/v1/runs", send)
    return accepted


@pytest.mark.parametrize("failure", ["http", "disconnect"])
def test_uncertain_submission_retries_original_key_even_after_reload(page, failure):
    from playwright.sync_api import expect

    accepted = _lose_first_receipt(page, failure=failure)
    _form(page, "demo-workflow")
    page.locator("#request-body-editor").fill('{"name":"PrivateCanary","updated_name":"Grace"}')
    page.locator("#submit-run").click()
    expect(page.locator("#form-error")).to_be_visible()
    assert len(accepted) == 1
    assert "PrivateCanary" not in page.evaluate("JSON.stringify([localStorage, sessionStorage])")
    page.reload()
    _form(page, "demo-workflow")
    page.locator("#request-body-editor").fill('{"updated_name":"Grace", "name":"PrivateCanary"}')
    page.locator("#submit-run").click()
    expect(page.locator("#detail-id")).to_be_visible()
    assert accepted[0] == accepted[1]
    expect(page.locator("#detail-id")).to_contain_text(accepted[0][1])
    _form(page, "demo-workflow")
    page.locator("#request-body-editor").fill('{"name":"PrivateCanary","updated_name":"Grace"}')
    page.locator("#submit-run").click()
    expect(page.locator("#detail-id")).not_to_contain_text(accepted[0][1])
    assert accepted[2][0] != accepted[0][0]
    assert accepted[2][1] != accepted[0][1]


def test_edited_parameters_are_a_new_intent(page):
    from playwright.sync_api import expect

    accepted = _lose_first_receipt(page)
    _form(page)
    page.locator("#submit-run").click()
    expect(page.locator("#form-error")).to_be_visible()
    page.locator("[data-parameter=scenario]").select_option("error")
    page.locator("#submit-run").click()
    expect(page.locator("#detail-id")).to_be_visible()
    assert accepted[0][0] != accepted[1][0]
    assert accepted[0][1] != accepted[1][1]


def test_console_renders_native_orderproof_results(page):
    from playwright.sync_api import expect

    _form(page, "orderproof-api")
    page.locator("#submit-run").click()
    expect(page.locator("#detail-title")).to_have_text("orderproof-api")
    expect(page.locator("#cases-content")).to_contain_text(
        "test_last_unit_has_one_winner", timeout=120_000
    )
    expect(page.locator("#summary-grid")).to_contain_text(re.compile(r"\bpassed\b"))
    expect(page.locator("#cases-content")).to_contain_text("test_real_worker_handles_out_of_order")
