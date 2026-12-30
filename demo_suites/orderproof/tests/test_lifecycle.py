import pytest

from audit.checks import discrepancies
from tests.checks import rejected


@pytest.mark.smoke
def test_pay_refund_retries_and_reuse(api, sql, database):
    order = api.create().json()
    order_id = order["id"]
    for _ in range(2):
        paid = api.pay(order_id)
        assert paid.status_code == 200
        assert paid.json()["state"] == "PAID"
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
    assert sql("SELECT kind,amount,payment_id FROM ledger") == [("PAY", 8480, "tx-0001")]
    rejected(api.create(), 409, "COUPON_BUSY")

    for _ in range(2):
        refunded = api.act(order_id, "refund")
        assert refunded.status_code == 200
        assert refunded.json()["state"] == "REFUNDED"
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(5,)]
    assert sql("SELECT kind,amount FROM ledger ORDER BY kind") == [
        ("PAY", 8480),
        ("REFUND", 8480),
    ]
    assert api.create().status_code == 201

    # 延迟的成功回调只能读取终态，不能把旧单复活或再次扣款。
    assert api.pay(order_id).json()["state"] == "REFUNDED"
    assert sql("SELECT state FROM orders ORDER BY id") == [("REFUNDED",), ("PENDING",)]
    assert sql("SELECT COUNT(*) FROM ledger") == [(2,)]
    assert discrepancies(database) == []


@pytest.mark.smoke
def test_cancel_then_retry_original_key(api, sql):
    first = api.create(key="cart-1").json()
    for _ in range(2):
        assert api.act(first["id"], "cancel").json()["state"] == "CANCELLED"
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(5,)]
    replay = api.create(key="cart-1")
    assert replay.status_code == 200
    assert replay.json()["state"] == "CANCELLED"
    assert api.create(key="cart-2").status_code == 201
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
    assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]


@pytest.mark.parametrize(
    ("before", "action"),
    [
        ([], "refund"),
        (["cancel"], "pay"),
        (["cancel"], "refund"),
        (["pay"], "cancel"),
        (["pay", "refund"], "cancel"),
        (["pay"], "pay"),
        (["pay", "refund"], "pay"),
    ],
    ids=[
        "unpaid-refund",
        "late-pay",
        "cancelled-refund",
        "paid-cancel",
        "refunded-cancel",
        "second-payment",
        "repay-refunded",
    ],
)
def test_invalid_transitions_leave_every_table_unchanged(api, sql, before, action):
    order_id = api.create().json()["id"]
    for step in before:
        response = api.pay(order_id) if step == "pay" else api.act(order_id, step)
        assert response.status_code == 200

    def snapshot():
        return [
            sql("SELECT * FROM orders"),
            sql("SELECT * FROM ledger"),
            sql("SELECT * FROM inventory"),
        ]

    previous = snapshot()
    response = api.pay(order_id, "tx-2") if action == "pay" else api.act(order_id, action)
    rejected(response, 409, "INVALID_STATE")
    assert snapshot() == previous


@pytest.mark.parametrize("amount", [8479, 8481, 9980])
def test_wrong_amount_can_retry_same_id(api, sql, amount):
    order_id = api.create().json()["id"]
    rejected(api.pay(order_id, amount=amount), 409, "AMOUNT_MISMATCH")
    assert sql("SELECT state FROM orders") == [("PENDING",)]
    assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]
    assert api.pay(order_id).status_code == 200
    rejected(api.pay(order_id, amount=amount), 409, "AMOUNT_MISMATCH")


def test_payment_id_cannot_be_reused_for_another_order(api, sql):
    one, two = [api.create(1, None).json()["id"] for _ in range(2)]
    assert api.pay(one, amount=4990).status_code == 200
    rejected(api.pay(two, amount=4990), 409, "PAYMENT_CONFLICT")
    assert sql("SELECT order_id, amount FROM ledger") == [(one, 4990)]
    assert sql("SELECT state FROM orders WHERE id=?", (two,)) == [("PENDING",)]
