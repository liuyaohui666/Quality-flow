"""区分 POST 未知的结局与 POST 已成功但读回库存失败。"""

import pytest
from playwright.sync_api import expect

from tests.ui.checkout_page import CheckoutPage

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("coupon", [False, True], ids=["without-coupon", "with-coupon"])
def test_known_created_fences_writes_until_fresh_store(page, url, sql, coupon):
    shop = CheckoutPage(page, url)
    shop.open()
    expect(shop.total).to_have_text("¥84.80")
    if not coupon:
        shop.coupon.uncheck()

    writes = []

    def capture_post(route):
        response = route.fetch()
        writes.append((response.status, route.request.headers["idempotency-key"]))
        route.fulfill(response=response)

    page.route("**/api/orders", capture_post)
    page.route("**/api/store", lambda route: route.abort("failed"), times=2)
    shop.submit.click()
    expect(shop.message).to_contain_text("订单 #0001 已创建", timeout=2000)
    expect(shop.submit).to_be_disabled()
    expect(shop.coupon).to_be_disabled()
    expect(page.get_by_role("button", name="增加数量")).to_be_disabled()
    assert sql("SELECT COUNT(*) FROM orders") == [(1,)]
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
    # 第二次 GET 仍失败也不能解锁。调用原生 click 验证禁用不是仅靠按钮外观。
    shop.submit.evaluate("element => element.click()")
    reload_store = page.get_by_role("button", name="刷新库存")
    with page.expect_event("requestfailed"):
        reload_store.click()
    expect(shop.message).to_contain_text("订单 #0001 已创建")
    expect(shop.submit).to_be_disabled()
    reload_store.click()
    expect(shop.state).to_have_text("待支付")
    expect(shop.stock).to_have_text("3")
    assert [status for status, _ in writes] == [201]
    # 有了最新报价后，允许用户明确再买一份，且新单必须使用新的键。
    expect(shop.total).to_have_text("¥99.80")
    shop.submit.click()
    expect(shop.orders.get_by_role("article")).to_have_count(2)
    assert [status for status, _ in writes] == [201, 201]
    assert writes[0][1] != writes[1][1]
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(1,)]


def test_unknown_post_can_be_reconciled_by_reading_without_resubmit(page, url, sql):
    shop = CheckoutPage(page, url)
    shop.open()
    expect(shop.total).to_have_text("¥84.80")
    shop.coupon.uncheck()

    def drop(route):
        assert route.fetch().status == 201
        route.abort("failed")

    page.route("**/api/orders", drop, times=1)
    shop.submit.click()
    expect(shop.message).to_contain_text("提交结果未知")
    page.get_by_role("button", name="刷新库存").click()
    expect(shop.message).to_contain_text("订单 #0001 已确认")
    expect(shop.state).to_have_text("待支付")
    assert sql("SELECT COUNT(*) FROM orders") == [(1,)]
