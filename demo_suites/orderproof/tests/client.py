"""测试只通过 HTTP 写入。每次请求独立建连，可供多个线程同时使用。"""

from uuid import uuid4

import requests


class ShopAPI:
    def __init__(self, url):
        self.url = url
        self.token = None
        session = self.request("POST", "/sessions", json={})
        session.raise_for_status()
        self.token = session.json()["token"]

    def request(self, method, path, **options):
        with requests.Session() as session:
            session.trust_env = False
            if self.token:
                session.headers["Authorization"] = "Bearer " + self.token
            return session.request(method, f"{self.url}/api{path}", timeout=12, **options)

    def cart(self, *lines, coupon=None, key=None):
        items = [{"sku": sku, "quantity": qty} for sku, qty in lines]
        return self.request(
            "POST",
            "/orders",
            json={"items": items, "coupon": coupon},
            headers={"Idempotency-Key": key or uuid4().hex},
        )

    def notify(
        self, order_id, event_id, payment_id="tx-0001", amount=8480, kind="SUCCESS", delay=0
    ):
        return self.act(
            order_id,
            "callbacks",
            event_id=event_id,
            payment_id=payment_id,
            amount=amount,
            kind=kind,
            delay=delay,
        )

    def event(self, event_id):
        return self.request("GET", "/callbacks/" + event_id)

    def store(self):
        result = self.request("GET", "/store")
        result.raise_for_status()
        return result.json()

    def create(self, quantity=2, coupon="PAPER15", key=None, **extra):
        body = {"quantity": quantity, "coupon": coupon, **extra}
        headers = {"Idempotency-Key": uuid4().hex if key is None else key}
        return self.request("POST", "/orders", headers=headers, json=body)

    def act(self, order_id, action, **body):
        return self.request("POST", f"/orders/{order_id}/{action}", json=body)

    def pay(self, order_id, payment_id="tx-0001", amount=8480):
        return self.act(order_id, "pay", payment_id=payment_id, amount=amount)
