import re
import sqlite3
import time
from contextlib import contextmanager

from flask import Flask, request

from . import store
from .db import Postgres, initialize, transaction
from .jobs import Jobs, enqueue, receipt


def token(value, code):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise store.Rejection(code, 400)
    return value


def body(required=(), optional=()):
    data = request.get_json(silent=True)
    if type(data) is not dict or not set(required) <= data.keys() <= set(required + optional):
        raise store.Rejection("INVALID_BODY", 400)
    return data


def order_items(data):
    if ("quantity" in data) == ("items" in data):
        raise store.Rejection("INVALID_BODY", 400)
    lines = data["items"] if "items" in data else [{"sku": "BOOK", "quantity": data["quantity"]}]
    if type(lines) is not list or not 1 <= len(lines) <= 3:
        raise store.Rejection("INVALID_ITEMS", 422)
    items = {}
    for line in lines:
        if (
            type(line) is not dict
            or set(line) != {"sku", "quantity"}
            or type(line["sku"]) is not str
        ):
            raise store.Rejection("INVALID_ITEMS", 422)
        sku, qty = line["sku"], line["quantity"]
        if sku in items:
            raise store.Rejection("DUPLICATE_SKU", 422)
        if type(qty) is not int or not 1 <= qty <= 5:
            raise store.Rejection("INVALID_QUANTITY", 422)
        items[sku] = qty
    return items


def payment(data):
    if type(data["amount"]) is not int or not 1 <= data["amount"] <= 1_000_000_000:
        raise store.Rejection("INVALID_AMOUNT", 422)
    token(data["payment_id"], "INVALID_PAYMENT_ID")


def create_app(database, *, clock=None):
    app = Flask(__name__)
    initialize(database)
    now = clock or (lambda: int(time.time()))
    jobs = Jobs(database, now)
    app.extensions["jobs"] = jobs

    @contextmanager
    def session(*, write=False, lock_user=False):
        with transaction(database, write=write) as db:
            user = store.identify(db, request.headers.get("Authorization", ""), lock=lock_user)
            yield db, user

    @app.get("/")
    def checkout():
        return app.send_static_file("index.html")

    @app.errorhandler(store.Rejection)
    def rejected(error):
        return {"error": error.code}, error.status

    @app.errorhandler(sqlite3.DatabaseError)
    def storage_failure(error):
        app.logger.exception("Database operation failed")
        return {"error": "STORAGE_FAILURE"}, 503

    if isinstance(database, Postgres):
        import psycopg

        app.register_error_handler(psycopg.DatabaseError, storage_failure)

    @app.post("/api/sessions")
    def new_user():
        body()
        with transaction(database, write=True) as db:
            return store.new_user(db)

    @app.get("/api/store")
    def overview():
        jobs.sweep()
        with session() as (db, user):
            snapshot = {**store.overview(db, user), "now": now(), "worker_active": jobs.active}
            key = request.headers.get("Idempotency-Key")
            if key:
                previous = db.execute(
                    "SELECT id FROM orders WHERE user_id=? AND request_key=?", (user, key)
                ).fetchone()
                snapshot["confirmed_id"] = previous["id"] if previous else None
            return snapshot

    @app.post("/api/orders")
    def create_order():
        key = token(request.headers.get("Idempotency-Key"), "INVALID_KEY")
        data = body(optional=("quantity", "items", "coupon"))
        items = order_items(data)
        jobs.sweep()
        with session(write=True, lock_user=True) as (db, user):
            return store.reserve(db, user, key, items, data.get("coupon"), now())

    @app.post("/api/orders/<int:order_id>/pay")
    def pay_order(order_id):
        data = body(("payment_id", "amount"))
        payment(data)
        with session(write=True) as (db, user):
            order = store.expire(db, store.get_order(db, user, order_id), now())
            if order["state"] == "EXPIRED":
                return {"error": "ORDER_EXPIRED"}, 409
            updated, _ = store.charge(db, order, data["payment_id"], data["amount"])
            return updated

    @app.post("/api/orders/<int:order_id>/cancel", defaults={"refund": False})
    @app.post("/api/orders/<int:order_id>/refund", defaults={"refund": True})
    def close_order(order_id, refund):
        body()
        with session(write=True) as (db, user):
            order = store.expire(db, store.get_order(db, user, order_id), now())
            if order["state"] == "EXPIRED":
                return {"error": "ORDER_EXPIRED"}, 409
            return store.release(db, order, "REFUNDED" if refund else "CANCELLED")

    @app.post("/api/orders/<int:order_id>/callbacks")
    def notify(order_id):
        data = body(("event_id", "payment_id", "amount", "kind"), ("delay",))
        payment(data)
        token(data["event_id"], "INVALID_EVENT_ID")
        delay = data.setdefault("delay", 0)
        if (
            data["kind"] not in ("SUCCESS", "FAILED", "PROCESSING")
            or type(delay) is not int
            or not 0 <= delay <= 86400
        ):
            raise store.Rejection("INVALID_EVENT", 422)
        with session(write=True, lock_user=True) as (db, user):
            result = enqueue(db, user, order_id, data, now())
        jobs.wake()
        return result

    @app.get("/api/callbacks/<event_id>")
    def get_receipt(event_id):
        with session() as (db, user):
            event = receipt(db, user, event_id)
            if event is None:
                raise store.Rejection("EVENT_NOT_FOUND", 404)
            return event

    return app
