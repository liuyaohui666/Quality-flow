"""持久化回调收件箱和超时扫描。认领、入账、回写结果在同一事务内。"""

import logging
from contextlib import contextmanager
from threading import Event, Thread

from . import store
from .db import transaction


def receipt(db, user, event_id):
    row = db.execute(
        """SELECT event_id,order_id,payment_id,amount,kind,delay,due_at,result
                      FROM callbacks WHERE user_id=? AND event_id=?""",
        (user, event_id),
    ).fetchone()
    return dict(row) if row else None


def enqueue(db, user, order_id, data, now):
    store.get_order(db, user, order_id)
    previous = receipt(db, user, data["event_id"])
    if previous:
        if previous["order_id"] != order_id or any(previous[k] != v for k, v in data.items()):
            raise store.Rejection("EVENT_CONFLICT")
        return previous, 200
    db.execute(
        """INSERT INTO callbacks(order_id,user_id,event_id,payment_id,amount,kind,delay,due_at)
                  VALUES(?,?,?,?,?,?,?,?)""",
        (
            order_id,
            user,
            data["event_id"],
            data["payment_id"],
            data["amount"],
            data["kind"],
            data["delay"],
            now + data["delay"],
        ),
    )
    return receipt(db, user, data["event_id"]), 202


class Jobs:
    def __init__(self, database, clock):
        self.database = database
        self.clock = clock
        self._wake = Event()
        self.active = False

    def wake(self):
        self._wake.set()

    def sweep(self):
        count = 0
        while True:
            with transaction(self.database, write=True) as db:
                order = db.lock(
                    """SELECT * FROM orders WHERE state='PENDING' AND expires_at<=?
                       ORDER BY expires_at,id LIMIT 1""",
                    (self.clock(),),
                    skip_locked=True,
                ).fetchone()
                if not order:
                    return count
                store.release(db, store.public(db, order), "EXPIRED")
                count += 1

    def consume_one(self):
        with transaction(self.database, write=True) as db:
            event = db.lock(
                """SELECT * FROM callbacks WHERE result='QUEUED' AND due_at<=?
                   ORDER BY due_at,id LIMIT 1""",
                (self.clock(),),
                skip_locked=True,
            ).fetchone()
            if not event:
                return None
            order = store.get_order(db, event["user_id"], event["order_id"])
            order = store.expire(db, order, self.clock())
            result = "IGNORED"
            if event["kind"] == "SUCCESS":
                try:
                    _, result = store.charge(
                        db, order, event["payment_id"], event["amount"], callback=True
                    )
                except store.Rejection as exc:
                    if exc.code != "PAYMENT_CONFLICT":
                        raise
                    result = exc.code
            db.execute("UPDATE callbacks SET result=? WHERE id=?", (result, event["id"]))
            return receipt(db, event["user_id"], event["event_id"])

    @contextmanager
    def running(self, *, on_commit=None):
        """后台轮询处理已到期任务。事务失败不确认消费，下一轮读取同一条记录。"""
        if self.active:
            raise RuntimeError("Worker already running")
        stop = Event()

        def poll():
            while not stop.is_set():
                self._wake.clear()
                try:
                    self.sweep()
                    while not stop.is_set() and (event := self.consume_one()):
                        if on_commit:
                            on_commit(event)
                except Exception:
                    logging.exception("回调消费失败，将重试未提交任务")
                self._wake.wait(timeout=0.4)

        thread = Thread(name="orderproof-jobs", target=poll, daemon=True)
        self.active = True
        thread.start()
        try:
            yield self
        finally:
            stop.set()
            self.wake()
            thread.join(timeout=12)
            self.active = False
            if thread.is_alive():
                raise RuntimeError("Worker did not stop")
