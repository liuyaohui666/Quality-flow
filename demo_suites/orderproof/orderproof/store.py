"""订单和账本的业务规则。单位为分，按商品编码排序以统一锁定顺序。"""

import hashlib
import secrets

COUPON = {"code": "PAPER15", "minimum": 9980, "discount": 1500}
TTL = 900


class Rejection(Exception):
    def __init__(self, code, status=409):
        self.code = code
        self.status = status
        super().__init__(code)


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_user(db):
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO users(token_digest) VALUES(?)", (digest(token),))
    return {"token": token}, 201


def identify(db, authorization, *, lock=False):
    if not authorization.startswith("Bearer "):
        raise Rejection("UNAUTHENTICATED", 401)
    execute = db.lock if lock else db.execute
    user = execute(
        "SELECT id FROM users WHERE token_digest=?", (digest(authorization[7:]),)
    ).fetchone()
    if user is None:
        raise Rejection("UNAUTHENTICATED", 401)
    return user["id"]


def available(db, user):
    return (
        db.execute(
            "SELECT 1 FROM orders WHERE user_id=? AND coupon=? AND state IN ('PENDING','PAID')",
            (user, COUPON["code"]),
        ).fetchone()
        is None
    )


def public(db, order):
    data = dict(order)
    del data["request_key"], data["user_id"]
    data["items"] = [
        dict(line)
        for line in db.execute(
            "SELECT sku,quantity,unit_price FROM order_lines WHERE order_id=? ORDER BY sku",
            (order["id"],),
        )
    ]
    return data


def overview(db, user):
    products = [
        dict(row) for row in db.execute("SELECT sku,title,price,stock FROM inventory ORDER BY id")
    ]
    return {
        "price": products[0]["price"],
        "stock": products[0]["stock"],
        "products": products,
        "coupon": {**COUPON, "available": available(db, user)},
        "orders": [
            public(db, r)
            for r in db.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC", (user,))
        ],
    }


def reserve(db, user, key, items, coupon, now):
    previous = db.execute(
        "SELECT * FROM orders WHERE user_id=? AND request_key=?", (user, key)
    ).fetchone()
    if previous:
        order = public(db, previous)
        prior = {item["sku"]: item["quantity"] for item in order["items"]}
        if prior != items or order["coupon"] != coupon:
            raise Rejection("KEY_CONFLICT")
        return order, 200
    prices = {r["sku"]: r["price"] for r in db.execute("SELECT sku,price FROM inventory")}
    if not items.keys() <= prices.keys():
        raise Rejection("UNKNOWN_SKU", 422)
    subtotal = sum(prices[sku] * qty for sku, qty in items.items())
    discount = 0
    if coupon is not None:
        if coupon != COUPON["code"]:
            raise Rejection("UNKNOWN_COUPON", 422)
        if subtotal < COUPON["minimum"]:
            raise Rejection("BELOW_MINIMUM", 422)
        if not available(db, user):
            raise Rejection("COUPON_BUSY")
        discount = COUPON["discount"]

    for sku in sorted(items):
        qty = items[sku]
        changed = db.execute(
            "UPDATE inventory SET stock=stock-? WHERE stock>=? AND sku=?", (qty, qty, sku)
        )
        if changed.rowcount != 1:
            raise Rejection("NO_STOCK")
    saved = db.execute(
        """INSERT INTO orders(user_id,request_key,quantity,coupon,subtotal,discount,total,
                              created_at,expires_at,state)
           VALUES(?,?,?,?,?,?,?,?,?,'PENDING') RETURNING *""",
        (
            user,
            key,
            sum(items.values()),
            coupon,
            subtotal,
            discount,
            subtotal - discount,
            now,
            now + TTL,
        ),
    ).fetchone()
    for sku, qty in sorted(items.items()):
        db.execute(
            "INSERT INTO order_lines(order_id,sku,quantity,unit_price) VALUES(?,?,?,?)",
            (saved["id"], sku, qty, prices[sku]),
        )
    return public(db, saved), 201


def get_order(db, user, order_id):
    if order_id > 2**63 - 1:
        raise Rejection("ORDER_NOT_FOUND", 404)
    order = db.lock("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user)).fetchone()
    if order is None:
        raise Rejection("ORDER_NOT_FOUND", 404)
    return public(db, order)


def change_state(db, order, state):
    db.execute("UPDATE orders SET state=? WHERE id=?", (state, order["id"]))
    return {**order, "state": state}


def release(db, order, target):
    if order["state"] == target:
        return order
    source = "PAID" if target == "REFUNDED" else "PENDING"
    if order["state"] != source:
        raise Rejection("INVALID_STATE")
    if target == "REFUNDED":
        charge = db.execute(
            "SELECT payment_id FROM ledger WHERE order_id=? AND kind='PAY' AND source='NORMAL'",
            (order["id"],),
        ).fetchone()
        db.execute(
            """INSERT INTO ledger(order_id,kind,amount,payment_id,source)
               VALUES(?,'REFUND',?,?,'NORMAL')""",
            (order["id"], order["total"], charge["payment_id"]),
        )
    for item in order["items"]:
        db.execute(
            "UPDATE inventory SET stock=stock+? WHERE sku=?", (item["quantity"], item["sku"])
        )
    return change_state(db, order, target)


def expire(db, order, now):
    if order["state"] == "PENDING" and now >= order["expires_at"]:
        return release(db, order, "EXPIRED")
    return order


def charge(db, order, payment_id, amount, *, callback=False):
    # 同步支付模拟收款意向，金额错误可直接拒绝。异步成功通知代表款项已经到账。
    if not callback and amount != order["total"]:
        raise Rejection("AMOUNT_MISMATCH")
    event = db.execute(
        "SELECT order_id,amount FROM ledger WHERE payment_id=? AND kind='PAY'", (payment_id,)
    ).fetchone()
    if event:
        if event["order_id"] != order["id"] or event["amount"] != amount:
            raise Rejection("PAYMENT_CONFLICT")
        return order, "DUPLICATE"
    returned = order["state"] != "PENDING" or amount != order["total"]
    if returned and not callback:
        raise Rejection("INVALID_STATE")
    source = "RETURNED" if returned else "NORMAL"
    written = db.execute(
        """INSERT INTO ledger(order_id,kind,amount,payment_id,source)
           VALUES(?,'PAY',?,?,?) ON CONFLICT(payment_id,kind) DO NOTHING""",
        (order["id"], amount, payment_id, source),
    )
    if written.rowcount != 1:
        raise Rejection("PAYMENT_CONFLICT")
    if returned:
        db.execute(
            """INSERT INTO ledger(order_id,kind,amount,payment_id,source)
               VALUES(?,'REFUND',?,?,'RETURNED')""",
            (order["id"], amount, payment_id),
        )
        return order, "AUTO_REFUND"
    return change_state(db, order, "PAID"), "PAID"
