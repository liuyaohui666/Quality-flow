"""在本用例的临时数据库布置一次写入故障，不给演示程序添加测试开关。"""

import sqlite3
from contextlib import closing

import pytest

from tests.checks import empty_shop, rejected


def test_insert_failure_rolls_back_stock_and_allows_retry(api, database, sql):
    with closing(sqlite3.connect(database)) as setup:
        setup.executescript("""
            CREATE TRIGGER simulate_failure BEFORE INSERT ON orders
            BEGIN SELECT RAISE(ABORT, 'blocked in test'); END;
        """)
        response = api.create(key="retry")
        empty_shop(sql)
        rejected(response, 503, "STORAGE_FAILURE")
        assert "blocked in test" not in response.text
        setup.execute("DROP TRIGGER simulate_failure")
    assert api.create(key="retry").status_code == 201
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]


def test_refund_failure_rolls_back_ledger_and_inventory(api, database, sql):
    order_id = api.create().json()["id"]
    assert api.pay(order_id).status_code == 200
    with closing(sqlite3.connect(database)) as setup:
        setup.executescript("""
            CREATE TRIGGER simulate_failure BEFORE UPDATE OF state ON orders
            WHEN NEW.state = 'REFUNDED'
            BEGIN SELECT RAISE(ABORT, 'blocked in test'); END;
        """)
    response = api.act(order_id, "refund")
    rejected(response, 503, "STORAGE_FAILURE")
    assert sql("SELECT state FROM orders") == [("PAID",)]
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
    assert sql("SELECT kind, amount FROM ledger") == [("PAY", 8480)]
    assert api.store()["coupon"]["available"] is False


def test_callback_commit_failure_leaves_message_for_retry(api, database, sql, jobs):
    oid = api.create().json()["id"]
    assert api.notify(oid, "queued").status_code == 202
    with closing(sqlite3.connect(database)) as setup:
        setup.executescript("""
            CREATE TRIGGER block_ack BEFORE UPDATE OF result ON callbacks
            BEGIN SELECT RAISE(ABORT, 'fail after charge'); END;
        """)
        with pytest.raises(sqlite3.IntegrityError, match="fail after charge"):
            jobs.consume_one()
        assert sql("SELECT result FROM callbacks") == [("QUEUED",)]
        assert sql("SELECT state FROM orders") == [("PENDING",)]
        assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]
        setup.execute("DROP TRIGGER block_ack")
    assert jobs.consume_one()["result"] == "PAID"
    assert jobs.consume_one() is None
    assert sql("SELECT kind,amount FROM ledger") == [("PAY", 8480)]
