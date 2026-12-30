"""故意在单个临时库中制造脏数据，验证对账工具本身。"""

import sqlite3
from contextlib import closing

import pytest

from audit.checks import discrepancies


def corrupt(path, statement):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement)


def test_ledger_errors_do_not_cancel_out_between_orders(api, database):
    for key in ("one", "two"):
        order_id = api.create(1, None).json()["id"]
        assert api.pay(order_id, key, 4990).status_code == 200
    assert discrepancies(database) == []
    corrupt(database, "UPDATE ledger SET amount=CASE order_id WHEN 1 THEN 4991 ELSE 4989 END")
    assert discrepancies(database) == [
        ("PAY", 1, 4990, 4991),
        ("PAY", 2, 4990, 4989),
    ]


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("UPDATE inventory SET stock=4 WHERE id=1", ("STOCK", "BOOK", 3, 4)),
        ("UPDATE orders SET total=9980, discount=0", ("TOTAL", 1, 8480, 9980)),
        ("DELETE FROM ledger", ("PAY", 1, 8480, 0)),
        ("UPDATE ledger SET amount=9980 WHERE kind='REFUND'", ("REFUND", 1, 8480, 9980)),
        ("UPDATE orders SET coupon='OTHER'", ("COUPON", 1, "PAPER15", "OTHER")),
    ],
)
def test_detects_one_inconsistent_row(api, database, statement, expected):
    order_id = api.create().json()["id"]
    assert api.pay(order_id).status_code == 200
    if expected[0] == "REFUND":
        assert api.act(order_id, "refund").status_code == 200
    assert discrepancies(database) == []
    corrupt(database, statement)
    assert expected in discrepancies(database)


def test_missing_database_is_not_created(tmp_path):
    missing = tmp_path / "does-not-exist.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        discrepancies(missing)
    assert not missing.exists()


def test_audit_exposes_offsetting_stock_and_price_errors(api, database):
    assert api.cart(("BOOK", 1), ("PEN", 1)).status_code == 201
    assert discrepancies(database) == []
    corrupt(
        database,
        "UPDATE inventory SET stock=CASE sku WHEN 'BOOK' THEN 3 WHEN 'PEN' THEN 4 ELSE stock END",
    )
    corrupt(
        database, "UPDATE order_lines SET unit_price=CASE sku WHEN 'BOOK' THEN 4991 ELSE 1989 END"
    )
    assert discrepancies(database) == [
        ("STOCK", "BOOK", 4, 3),
        ("STOCK", "PEN", 3, 4),
        ("UNIT_PRICE", "1/BOOK", 4990, 4991),
        ("UNIT_PRICE", "1/PEN", 1990, 1989),
    ]


def test_audit_matches_each_returned_payment_to_its_refund(api, database, jobs):
    order_id = api.create().json()["id"]
    assert api.act(order_id, "cancel").status_code == 200
    for event in ("late-a", "late-b"):
        assert api.notify(order_id, event, payment_id=event).status_code == 202
        assert jobs.consume_one()["result"] == "AUTO_REFUND"
    assert discrepancies(database) == []
    corrupt(
        database,
        "UPDATE ledger SET amount=CASE payment_id WHEN 'late-a' THEN 8481 ELSE 8479 END WHERE kind='REFUND'",
    )
    assert discrepancies(database) == [
        ("RETURN_REFUND", "1/late-a", 8480, 8481),
        ("RETURN_REFUND", "1/late-b", 8480, 8479),
    ]


def test_multiple_users_may_each_hold_one_coupon(api, other, database):
    assert api.create().status_code == other.create().status_code == 201
    assert discrepancies(database) == []
    corrupt(database, "UPDATE order_lines SET quantity=1 WHERE order_id=2")
    problems = discrepancies(database)
    assert ("QUANTITY", 2, 1, 2) in problems
    assert ("SUBTOTAL", 2, 4990, 9980) in problems
    assert ("STOCK", "BOOK", 2, 1) in problems
