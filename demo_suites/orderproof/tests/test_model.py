"""以独立状态机生成操作序列。无需引用服务端价格、状态常量或库存计算函数。"""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from audit.checks import discrepancies
from orderproof import create_app

pytestmark = pytest.mark.model
PRICES = {"BOOK": 4990, "PEN": 1990, "TAPE": 1490}
CARTS = [
    {"BOOK": 2},
    {"BOOK": 1, "PEN": 2, "TAPE": 1},
    {"PEN": 1},
    {"TAPE": 2},
    {"BOOK": 3, "PEN": 2},
]


@dataclass
class Ticket:
    owner: int
    items: dict
    coupon: bool
    total: int
    deadline: int
    state: str = "PENDING"


class Model(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.tmp = TemporaryDirectory(prefix="orderproof-model-")
        self.path = Path(self.tmp.name) / "orders.db"
        self.now = 1_900_000_000
        self.app = create_app(self.path, clock=lambda: self.now)
        self.client = self.app.test_client()
        self.headers = []
        for _ in range(2):
            token = self.client.post("/api/sessions", json={}).json["token"]
            self.headers.append({"Authorization": "Bearer " + token})
        self.orders = {}
        self.captured = set()
        self.event_count = 0

    def teardown(self):
        self.tmp.cleanup()

    def resources(self):
        # 从当前订单集合重算期望，避免模仿生产的增量扣减与返还逻辑。
        free = {"BOOK": 5, "PEN": 4, "TAPE": 3}
        coupon = [True, True]
        for order in self.orders.values():
            if order.state in {"PAID", "PENDING"}:
                for sku, n in order.items.items():
                    free[sku] -= n
                if order.coupon:
                    coupon[order.owner] = False
        return free, coupon

    def place(self, owner, items, coupon):
        free, available = self.resources()
        gross = sum(PRICES[sku] * qty for sku, qty in items.items())
        body = {
            "items": [{"sku": sku, "quantity": qty} for sku, qty in items.items()],
            "coupon": "PAPER15" if coupon else None,
        }
        headers = {**self.headers[owner], "Idempotency-Key": "case-" + str(len(self.orders))}
        result = self.client.post("/api/orders", json=body, headers=headers)
        if coupon and gross < 9980:
            assert result.status_code == 422
        elif (coupon and not available[owner]) or any(n > free[s] for s, n in items.items()):
            assert result.status_code == 409
        else:
            assert result.status_code == 201
            oid = result.json["id"]
            assert oid not in self.orders
            self.orders[oid] = Ticket(
                owner, items, coupon, gross - (1500 if coupon else 0), self.now + 900
            )

    @initialize(owner=st.integers(0, 1), coupon=st.booleans())
    def initial_cart(self, owner, coupon):
        self.place(owner, CARTS[1], coupon)

    @rule(owner=st.integers(0, 1), items=st.sampled_from(CARTS), coupon=st.booleans())
    def buy(self, owner, items, coupon):
        self.place(owner, items, coupon)

    @rule(seconds=st.sampled_from([1, 899, 900, 901]))
    def tick(self, seconds):
        self.now += seconds
        for order in self.orders.values():
            if order.state == "PENDING" and self.now >= order.deadline:
                order.state = "EXPIRED"
        self.app.extensions["jobs"].sweep()

    @rule(
        index=st.integers(0, 30),
        action=st.sampled_from(["cancel", "refund"]),
        wrong_user=st.booleans(),
    )
    def close(self, index, action, wrong_user):
        oid = list(self.orders)[index % len(self.orders)]
        order = self.orders[oid]
        who = 1 - order.owner if wrong_user else order.owner
        result = self.client.post(f"/api/orders/{oid}/{action}", json={}, headers=self.headers[who])
        allowed = {"cancel": {"PENDING", "CANCELLED"}, "refund": {"PAID", "REFUNDED"}}
        if wrong_user:
            assert result.status_code == 404
        elif order.state in allowed[action]:
            assert result.status_code == 200
            order.state = {"cancel": "CANCELLED", "refund": "REFUNDED"}[action]
        else:
            assert result.status_code == 409

    @rule(
        index=st.integers(0, 30),
        number=st.integers(1, 2),
        kind=st.sampled_from(["SUCCESS", "FAILED"]),
    )
    def callback(self, index, number, kind):
        oid = list(self.orders)[index % len(self.orders)]
        order = self.orders[oid]
        self.event_count += 1
        payment_id = f"p-{oid}-{number}"
        body = {
            "event_id": f"e-{self.event_count}",
            "payment_id": payment_id,
            "amount": order.total,
            "kind": kind,
        }
        assert (
            self.client.post(
                f"/api/orders/{oid}/callbacks", json=body, headers=self.headers[order.owner]
            ).status_code
            == 202
        )
        self.app.extensions["jobs"].consume_one()
        if kind == "SUCCESS" and payment_id not in self.captured:
            self.captured.add(payment_id)
            if order.state == "PENDING":
                order.state = "PAID"

    @invariant()
    def compare_all(self):
        free, coupons = self.resources()
        for owner in (0, 1):
            view = self.client.get("/api/store", headers=self.headers[owner]).json
            assert {r["sku"]: r["stock"] for r in view["products"]} == free
            assert view["coupon"]["available"] == coupons[owner]
            assert {r["id"]: (r["state"], r["total"]) for r in view["orders"]} == {
                oid: (o.state, o.total) for oid, o in self.orders.items() if o.owner == owner
            }
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            payments = db.execute("SELECT payment_id FROM ledger WHERE kind='PAY'")
            assert {r[0] for r in payments} == self.captured
            balance = db.execute("""SELECT COALESCE(SUM(CASE WHEN kind='PAY' THEN amount
                                  ELSE -amount END),0) FROM ledger""").fetchone()[0]
        assert balance == sum(o.total for o in self.orders.values() if o.state == "PAID")
        assert discrepancies(self.path) == []


TestOrderModel = Model.TestCase
TestOrderModel.settings = settings(
    max_examples=12, stateful_step_count=16, database=None, derandomize=True, deadline=None
)
