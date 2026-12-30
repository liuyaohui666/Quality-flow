import pytest
from playwright.sync_api import expect

from tests.ui.checkout_page import CheckoutPage

pytestmark = pytest.mark.ui


@pytest.mark.parametrize(
    "page",
    [{"width": 1366, "height": 900}, {"width": 390, "height": 844}],
    indirect=True,
    ids=["desktop", "mobile"],
)
def test_guest_switch_isolates_history_and_coupon_but_shares_stock(page, url, sql):
    shop = CheckoutPage(page, url)
    shop.open()
    shop.adjust("减少")
    shop.add("中性笔")
    shop.add("中性笔")
    shop.add("和纸胶带")
    expect(shop.total).to_have_text("¥89.60")
    shop.submit.click()
    expect(shop.latest).to_contain_text("手账本 × 1")
    expect(shop.latest).to_contain_text("中性笔 × 2")
    expect(shop.latest).to_contain_text("和纸胶带 × 1")
    expect(shop.coupon).to_be_disabled()
    shop.profile.select_option("yu")
    expect(shop.orders).to_contain_text("还没有订单")
    expect(shop.coupon).to_be_checked()
    expect(shop.stock).to_have_text("4")
    shop.submit.click()
    expect(shop.latest).to_contain_text("¥84.80")
    shop.profile.select_option("lin")
    expect(shop.latest).to_contain_text("¥89.60")
    expect(shop.orders.get_by_role("article")).to_have_count(1)
    assert sql("SELECT COUNT(DISTINCT user_id), COUNT(*) FROM orders") == [(2, 2)]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_delayed_payment_with_real_worker(page, url, clock, jobs, sql):
    with jobs.running():
        shop = CheckoutPage(page, url)
        shop.open()
        shop.submit.click()
        expect(shop.state).to_have_text("待支付")
        shop.order_action("延时支付")
        expect(shop.message).to_contain_text("等待支付通知")
        clock.advance(2)
        jobs.wake()
        expect(shop.state).to_have_text("已支付")
        assert sql("SELECT amount,kind FROM ledger") == [(8480, "PAY")]


def test_expiry_after_refresh_releases_coupon(page, url, clock, sql):
    shop = CheckoutPage(page, url)
    shop.open()
    shop.submit.click()
    expect(shop.state).to_have_text("待支付")
    clock.advance(900)
    page.get_by_role("button", name="刷新库存").click()
    expect(shop.state).to_have_text("已过期")
    expect(shop.stock).to_have_text("5")
    expect(shop.coupon).to_be_checked()
    assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]
