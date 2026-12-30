import pytest
from playwright.sync_api import expect

from tests.ui.checkout_page import CheckoutPage

pytestmark = pytest.mark.ui


@pytest.mark.smoke
def test_checkout_pay_refund(page, url, sql):
    shop = CheckoutPage(page, url)
    shop.open()
    expect(shop.quantity).to_have_text("2")
    expect(shop.coupon).to_be_checked()
    expect(shop.total).to_have_text("¥84.80")
    shop.submit.click()
    expect(shop.state).to_have_text("待支付")
    expect(shop.stock).to_have_text("3")
    expect(shop.coupon).to_be_disabled()
    expect(shop.latest).to_contain_text("¥84.80")
    shop.order_action("模拟支付")
    expect(shop.state).to_have_text("已支付")
    page.reload()
    expect(shop.state).to_have_text("已支付")
    shop.order_action("申请退款")
    shop.confirm("确认退款")
    expect(shop.state).to_have_text("已退款")
    expect(shop.stock).to_have_text("5")
    expect(shop.coupon).to_be_enabled()
    assert sql("SELECT kind,amount FROM ledger ORDER BY kind") == [("PAY", 8480), ("REFUND", 8480)]


@pytest.mark.parametrize("page", [{"width": 390, "height": 844}], indirect=True, ids=["mobile"])
def test_mobile_threshold_cancel_and_reuse(page, url, sql):
    shop = CheckoutPage(page, url)
    shop.open()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    shop.adjust("减少")
    expect(shop.coupon).to_be_disabled()
    expect(shop.total).to_have_text("¥49.90")
    shop.adjust("增加")
    expect(shop.coupon).to_be_enabled()
    shop.coupon.uncheck()
    expect(shop.total).to_have_text("¥99.80")
    shop.coupon.check()
    expect(shop.total).to_have_text("¥84.80")
    # 模拟只滚动到提交按钮露出的用户，避免浏览器自动居中而掩盖订单卡被遮挡。
    shop.submit.evaluate("button => button.scrollIntoView({block:'end'})")
    expect(shop.submit).to_be_in_viewport(ratio=0.99)
    shop.submit.click()
    expect(shop.state).to_have_text("待支付")
    expect(shop.latest).to_be_in_viewport(ratio=0.95, timeout=1500)
    shop.order_action("取消订单")
    shop.confirm("返回")
    expect(shop.state).to_have_text("待支付")
    shop.order_action("取消订单")
    shop.confirm("确认取消")
    expect(shop.state).to_have_text("已取消")
    expect(shop.coupon).to_be_enabled()
    expect(shop.stock).to_have_text("5")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]


def test_cart_stale_coupon_syncs_without_silent_repricing(page, url, api, sql):
    shop = CheckoutPage(page, url)
    shop.share_login(api)
    shop.open()
    expect(shop.total).to_have_text("¥84.80")
    assert api.create().status_code == 201  # 另一个标签页先占了券。
    shop.submit.click()
    expect(shop.message).to_contain_text("优惠券已被占用")
    expect(shop.coupon).to_be_disabled()
    expect(shop.total).to_have_text("¥99.80")
    assert sql("SELECT COUNT(*) FROM orders") == [(1,)]


def test_sell_out_then_release(page, url, api, sql):
    assert api.create(5, None).status_code == 201
    shop = CheckoutPage(page, url)
    shop.share_login(api)
    shop.open()
    expect(shop.submit).to_be_disabled()
    expect(shop.stock).to_have_text("0")
    shop.order_action("取消订单")
    shop.confirm("确认取消")
    expect(shop.submit).to_be_enabled()
    expect(shop.stock).to_have_text("5")
    assert sql("SELECT state FROM orders") == [("CANCELLED",)]


def test_retry_lost_response_reuses_key(page, url, sql):
    shop = CheckoutPage(page, url)
    shop.open()
    expect(shop.total).to_have_text("¥84.80")
    posted = []

    def drop_first_response(route):
        # 请求先到真实服务端并完成事务，随后只让浏览器丢失一次响应。
        response = route.fetch()
        posted.append((route.request.headers["idempotency-key"], response.status))
        if len(posted) == 1:
            route.abort("failed")
        else:
            route.fulfill(response=response)

    page.route("**/api/orders", drop_first_response)
    shop.submit.click()
    expect(shop.message).to_contain_text("连接中断")
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
    shop.submit.click()
    expect(shop.state).to_have_text("待支付")
    assert [code for _, code in posted] == [201, 200]
    assert posted[0][0] == posted[1][0]
    assert sql("SELECT COUNT(*),SUM(quantity) FROM orders") == [(1, 2)]
