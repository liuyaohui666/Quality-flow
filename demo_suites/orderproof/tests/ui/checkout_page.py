"""页面对象只封装交互及定位。价格、状态和 SQL 预期保留在用例里。"""

import json

from playwright.sync_api import Page, expect


class CheckoutPage:
    def __init__(self, page: Page, url: str):
        self.page = page
        self.url = url
        self.total = page.get_by_test_id("total")
        self.stock = page.get_by_test_id("stock")
        self.coupon = page.get_by_role("checkbox", name="使用满减券")
        self.quantity = page.get_by_test_id("quantity")
        self.submit = page.get_by_role("button", name="提交订单")
        self.orders = page.get_by_role("region", name="我的订单")
        self.latest = self.orders.get_by_role("article").first
        self.state = self.latest.get_by_test_id("state")
        self.message = page.get_by_role("status")
        self.profile = page.get_by_role("combobox", name="当前访客")

    def share_login(self, api):
        self.page.add_init_script(
            "localStorage.setItem('paperday:lin'," + json.dumps(api.token) + ")"
        )

    def add(self, product):
        self.page.get_by_role("button", name="添加" + product).click()

    def open(self):
        response = self.page.goto(self.url)
        assert response and response.ok, "结算页应返回 200"
        expect(self.page.get_by_role("heading", name="确认订单")).to_be_visible()

    def adjust(self, direction):
        self.page.get_by_role("button", name=direction + "数量").click()

    def order_action(self, name):
        self.latest.get_by_role("button", name=name).click()

    def confirm(self, name):
        self.page.get_by_role("dialog").get_by_role("button", name=name).click()
