"""先在 Flask 请求入口集合所有参与者，再一起进入写事务。只断言允许的结果集合。"""

from functools import partial

import pytest

from audit.checks import discrepancies

pytestmark = pytest.mark.race


def outcomes(responses):
    return sorted((r.status_code, r.json().get("error", "")) for r in responses)


def test_last_unit_has_one_winner(api, race, sql):
    assert api.create(4, None).status_code == 201
    responses = race(*[partial(api.create, 1, None) for _ in range(8)])
    assert outcomes(responses) == [(201, "")] + [(409, "NO_STOCK")] * 7
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(0,)]
    assert sql("SELECT SUM(quantity), COUNT(*) FROM orders") == [(5, 2)]


def test_coupon_has_one_winner_with_stock_for_both(api, race, sql):
    responses = race(api.create, api.create)
    assert outcomes(responses) == [(201, ""), (409, "COUPON_BUSY")]
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
    assert sql("SELECT coupon, total FROM orders") == [("PAPER15", 8480)]


def test_parallel_same_key_returns_one_order(api, race, sql):
    submit = partial(api.create, key="double-click")
    responses = race(*([submit] * 6))
    assert outcomes(responses) == [(200, "")] * 5 + [(201, "")]
    assert len({r.json()["id"] for r in responses}) == 1
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
    assert sql("SELECT COUNT(*) FROM orders") == [(1,)]


def test_pay_versus_cancel_has_two_valid_outcomes(api, race, sql, database):
    order_id = api.create().json()["id"]
    pay, cancel = race(partial(api.pay, order_id), partial(api.act, order_id, "cancel"))
    assert outcomes([pay, cancel]) == [(200, ""), (409, "INVALID_STATE")]
    if pay.ok:
        assert sql("SELECT state FROM orders") == [("PAID",)]
        assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
        assert sql("SELECT kind, amount FROM ledger") == [("PAY", 8480)]
        assert api.store()["coupon"]["available"] is False
    else:
        assert sql("SELECT state FROM orders") == [("CANCELLED",)]
        assert sql("SELECT stock FROM inventory WHERE id=1") == [(5,)]
        assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]
        assert api.store()["coupon"]["available"] is True
    assert discrepancies(database) == []


def test_duplicate_callbacks_and_refunds(api, race, sql):
    order_id = api.create().json()["id"]
    for action in (partial(api.pay, order_id), partial(api.act, order_id, "refund")):
        responses = race(*([action] * 4))
        assert outcomes(responses) == [(200, "")] * 4
    assert sql("SELECT kind,amount FROM ledger ORDER BY kind") == [("PAY", 8480), ("REFUND", 8480)]
    assert sql("SELECT state FROM orders") == [("REFUNDED",)]
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(5,)]


def test_one_payment_id_cannot_pay_two_orders(api, race, sql):
    first, second = [api.create(1, None).json()["id"] for _ in range(2)]
    responses = race(*[partial(api.pay, n, "shared", 4990) for n in (first, second)])
    assert outcomes(responses) == [(200, ""), (409, "PAYMENT_CONFLICT")]
    assert sql("SELECT state FROM orders ORDER BY state") == [("PAID",), ("PENDING",)]
    assert sql("SELECT payment_id,amount FROM ledger") == [("shared", 4990)]


def test_concurrent_redelivery_of_one_notification(api, race, jobs, sql):
    order = api.create().json()["id"]
    deliver = partial(api.notify, order, "repeat")
    responses = race(*([deliver] * 5))
    assert outcomes(responses) == [(200, "")] * 4 + [(202, "")]
    assert sql("SELECT COUNT(*) FROM callbacks") == [(1,)]
    assert jobs.consume_one()["result"] == "PAID"
    assert jobs.consume_one() is None
    assert sql("SELECT COUNT(*), SUM(amount) FROM ledger") == [(1, 8480)]
