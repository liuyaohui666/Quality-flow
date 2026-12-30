"""外部成功回调表示已收款。即使订单已终止，这笔钱也必须能在账本上追踪。"""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Barrier, get_ident

import pytest

from tests.checks import rejected


def balance(sql):
    return sql(
        "SELECT COALESCE(SUM(CASE WHEN kind='PAY' THEN amount ELSE -amount END),0) FROM ledger"
    )[0][0]


@pytest.mark.parametrize(
    ("offset", "state"),
    [(-1, "PAID"), (0, "EXPIRED"), (1, "EXPIRED")],
    ids=["one-second-before", "at-deadline", "one-second-after"],
)
def test_exact_deadline_for_direct_payment(api, clock, sql, offset, state):
    order = api.create().json()
    assert order["expires_at"] - order["created_at"] == 900
    clock.advance(900 + offset)
    result = api.pay(order["id"])
    if state == "PAID":
        assert result.status_code == 200
        assert balance(sql) == 8480
    else:
        rejected(result, 409, "ORDER_EXPIRED")
        assert balance(sql) == 0
        assert sql("SELECT stock FROM inventory WHERE id=1") == [(5,)]
    assert sql("SELECT state FROM orders") == [(state,)]


def test_event_replay_before_and_after_delivery(api, other, clock, sql, jobs):
    order = api.create().json()["id"]
    for code in (202, 200):
        response = api.notify(order, "wire1", delay=7)
        assert response.status_code == code
        assert response.json()["result"] == "QUEUED"
    rejected(api.notify(order, "wire1", delay=8), 409, "EVENT_CONFLICT")
    rejected(other.event("wire1"), 404, "EVENT_NOT_FOUND")
    assert jobs.consume_one() is None
    clock.advance(7)
    assert jobs.consume_one()["result"] == "PAID"
    assert api.notify(order, "wire1", delay=7).json()["result"] == "PAID"
    assert api.event("wire1").json()["result"] == "PAID"
    assert jobs.consume_one() is None
    assert sql("SELECT COUNT(*) FROM callbacks") == [(1,)]
    assert balance(sql) == 8480


@pytest.mark.smoke
def test_real_worker_handles_out_of_order_duplicate_and_late_events(api, clock, jobs, sql):
    done = Queue()

    def completed(event):
        done.put((get_ident(), event["event_id"], event["result"]))

    def check(event_id, result):
        thread, actual_id, actual_result = done.get(timeout=10)
        assert thread != get_ident()
        assert (actual_id, actual_result) == (event_id, result)

    order = api.create().json()["id"]
    assert api.notify(order, "pending", kind="PROCESSING", delay=8).status_code == 202
    assert api.notify(order, "first", kind="FAILED").status_code == 202
    with jobs.running(on_commit=completed):
        check("first", "IGNORED")
        assert api.notify(order, "ok").status_code == 202
        check("ok", "PAID")
        assert api.notify(order, "dup").status_code == 202
        check("dup", "DUPLICATE")
        clock.advance(8)
        jobs.wake()
        check("pending", "IGNORED")
        assert api.notify(order, "old-failure", kind="FAILED").status_code == 202
        check("old-failure", "IGNORED")
        assert api.store()["orders"][0]["state"] == "PAID"
        assert balance(sql) == 8480
        assert api.act(order, "refund").status_code == 200
        assert api.notify(order, "stale").status_code == 202
        check("stale", "DUPLICATE")
        assert api.notify(order, "second-charge", payment_id="tx-02").status_code == 202
        check("second-charge", "AUTO_REFUND")
    assert sql("SELECT state FROM orders") == [("REFUNDED",)]
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(5,)]
    assert sql("SELECT source,COUNT(*) FROM ledger GROUP BY source ORDER BY source") == [
        ("NORMAL", 2),
        ("RETURNED", 2),
    ]
    assert balance(sql) == 0


@pytest.mark.parametrize("end", ["cancel", "expire", "wrong-amount"])
def test_late_capture_is_returned_once_without_reviving_order(api, sql, jobs, clock, end):
    order = api.create().json()["id"]
    amount = 8479 if end == "wrong-amount" else 8480
    if end == "cancel":
        assert api.act(order, "cancel").status_code == 200
    elif end == "expire":
        clock.advance(900)
    for index, result in enumerate(["AUTO_REFUND", "DUPLICATE"]):
        assert api.notify(order, "late-" + str(index), amount=amount).status_code == 202
        assert jobs.consume_one()["result"] == result
    state = {"cancel": "CANCELLED", "expire": "EXPIRED", "wrong-amount": "PENDING"}[end]
    assert sql("SELECT state FROM orders") == [(state,)]
    assert sql("SELECT kind,amount FROM ledger ORDER BY kind") == [
        ("PAY", amount),
        ("REFUND", amount),
    ]
    assert balance(sql) == 0
    assert api.store()["stock"] == (3 if state == "PENDING" else 5)


@pytest.mark.race
@pytest.mark.parametrize("second", [899, 900], ids=["before", "at"])
def test_expiry_and_two_consumers_compete_for_one_event(api, clock, jobs, sql, second):
    order = api.create().json()["id"]
    assert api.notify(order, "captured", delay=second).status_code == 202
    clock.advance(second)
    gate = Barrier(3)

    def start(fn):
        gate.wait(timeout=8)
        return fn()

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(start, fn) for fn in (jobs.sweep, jobs.consume_one, jobs.consume_one)
        ]
        _, one, two = [job.result(timeout=15) for job in futures]
    assert (one is None) != (two is None)
    if second == 899:
        assert sql("SELECT state FROM orders") == [("PAID",)]
        assert sql("SELECT result FROM callbacks") == [("PAID",)]
        assert balance(sql) == 8480
        assert api.store()["stock"] == 3
    else:
        assert sql("SELECT state FROM orders") == [("EXPIRED",)]
        assert sql("SELECT result FROM callbacks") == [("AUTO_REFUND",)]
        assert balance(sql) == 0
        assert api.store()["stock"] == 5
        assert api.store()["coupon"]["available"] is True


def test_expiry_releases_all_lines_and_coupon_once(api, clock, jobs, sql):
    order = api.cart(("BOOK", 2), ("PEN", 2), coupon="PAPER15").json()
    clock.advance(899)
    assert jobs.sweep() == 0
    clock.advance(1)
    assert jobs.sweep() == 1
    assert jobs.sweep() == 0
    assert sql("SELECT stock FROM inventory ORDER BY sku") == [(5,), (4,), (3,)]
    rejected(api.act(order["id"], "cancel"), 409, "ORDER_EXPIRED")
    assert api.create().status_code == 201


@pytest.mark.parametrize(
    ("kind", "delay"),
    [("FREE", 0), ("SUCCESS", -1), ("FAILED", True), ([], 2)],
    ids=["bad-kind", "negative", "boolean", "array"],
)
def test_invalid_notification_never_enters_queue(api, sql, kind, delay):
    order = api.create().json()["id"]
    rejected(api.notify(order, "bad", kind=kind, delay=delay), 422, "INVALID_EVENT")
    assert sql("SELECT COUNT(*) FROM callbacks") == [(0,)]
