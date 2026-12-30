"""多账户与多商品按真实 HTTP 交互，价格来自固定样例业务约定。"""

from functools import partial

import pytest
import requests

from tests.checks import rejected

CART = (("BOOK", 1), ("PEN", 2), ("TAPE", 1))


def test_new_guest_has_private_orders_and_shared_stock(url):
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(url + "/api/sessions", json={}, timeout=8)
        assert response.status_code == 201
        rejected(session.get(url + "/api/store", timeout=8), 401, "UNAUTHENTICATED")
        rejected(
            session.get(url + "/api/store", headers={"Authorization": "Bearer invalid"}, timeout=8),
            401,
            "UNAUTHENTICATED",
        )


def test_user_scoped_key_coupon_and_ownership(api, other, sql):
    first = api.create(key="common")
    assert first.status_code == 201
    order_id = first.json()["id"]
    remote = other.store()
    assert remote["stock"] == 3
    assert remote["orders"] == []
    assert remote["coupon"]["available"]
    for response in (
        other.pay(order_id),
        other.act(order_id, "cancel"),
        other.act(order_id, "refund"),
        other.notify(order_id, "alien"),
    ):
        rejected(response, 404, "ORDER_NOT_FOUND")
    second = other.create(key="common")
    assert second.status_code == 201 and second.json()["id"] != order_id
    assert [o["id"] for o in api.store()["orders"]] == [order_id]
    assert sql("SELECT COUNT(DISTINCT user_id), COUNT(*) FROM orders") == [(2, 2)]
    assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]


def test_multiline_pricing_reorder_and_refund(api, sql):
    response = api.cart(*CART, coupon="PAPER15", key="mixed")
    assert response.status_code == 201
    order = response.json()
    assert (order["subtotal"], order["discount"], order["total"]) == (10460, 1500, 8960)
    assert sql("SELECT sku,quantity,unit_price FROM order_lines ORDER BY sku") == [
        ("BOOK", 1, 4990),
        ("PEN", 2, 1990),
        ("TAPE", 1, 1490),
    ]
    assert sql("SELECT sku, stock FROM inventory ORDER BY sku") == [
        ("BOOK", 4),
        ("PEN", 2),
        ("TAPE", 2),
    ]
    replay = api.cart(*reversed(CART), coupon="PAPER15", key="mixed")
    assert replay.status_code == 200 and replay.json() == order
    rejected(
        api.cart(("BOOK", 2), ("PEN", 1), ("TAPE", 1), coupon="PAPER15", key="mixed"),
        409,
        "KEY_CONFLICT",
    )
    assert api.pay(order["id"], amount=8960).status_code == 200
    for _ in range(2):
        assert api.act(order["id"], "refund").json()["state"] == "REFUNDED"
    assert sql("SELECT stock FROM inventory ORDER BY sku") == [(5,), (4,), (3,)]
    assert sql("SELECT kind,amount FROM ledger ORDER BY kind") == [("PAY", 8960), ("REFUND", 8960)]


def test_one_short_line_rolls_back_all_other_skus(api, sql):
    rejected(api.cart(("BOOK", 2), ("TAPE", 4), coupon="PAPER15", key="reused"), 409, "NO_STOCK")
    assert sql("SELECT stock FROM inventory ORDER BY sku") == [(5,), (4,), (3,)]
    assert sql("SELECT COUNT(*) FROM order_lines") == [(0,)]
    assert api.cart(*CART, coupon="PAPER15", key="reused").status_code == 201


@pytest.mark.parametrize(
    ("lines", "error"),
    [
        ([], "INVALID_ITEMS"),
        ([("PEN", 1), ("PEN", 1)], "DUPLICATE_SKU"),
        ([("PEN", True)], "INVALID_QUANTITY"),
        ([("PEN", 0)], "INVALID_QUANTITY"),
        ([("NONE", 1)], "UNKNOWN_SKU"),
    ],
    ids=["empty", "duplicate", "boolean", "zero", "unknown"],
)
def test_validate_each_line(api, sql, lines, error):
    rejected(api.cart(*lines), 422, error)
    assert sql("SELECT COUNT(*) FROM orders") == [(0,)]
    assert sql("SELECT stock FROM inventory ORDER BY sku") == [(5,), (4,), (3,)]


def test_mixed_legacy_and_new_format_rejected(api, sql):
    rejected(api.create(items=[{"sku": "BOOK", "quantity": 2}]), 400, "INVALID_BODY")
    assert sql("SELECT COUNT(*) FROM orders") == [(0,)]


@pytest.mark.race
def test_opposite_item_order_across_guests_has_one_winner(api, other, sql, race):
    left = (("BOOK", 3), ("PEN", 3))
    replies = race(partial(api.cart, *left), partial(other.cart, *reversed(left)))
    assert sorted(r.status_code for r in replies) == [201, 409]
    rejected(next(r for r in replies if r.status_code == 409), 409, "NO_STOCK")
    assert sql("SELECT stock FROM inventory ORDER BY sku") == [(2,), (1,), (3,)]
    assert sql("SELECT COUNT(*) FROM order_lines") == [(2,)]
