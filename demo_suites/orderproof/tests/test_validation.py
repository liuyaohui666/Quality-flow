import pytest

from tests.checks import empty_shop, rejected


@pytest.mark.parametrize("quantity", [0, -1, 6, 1.5, "2", None, True, False, [2]])
def test_strict_integer_range(api, sql, quantity):
    rejected(api.create(quantity), 422, "INVALID_QUANTITY")
    empty_shop(sql)


@pytest.mark.parametrize("key", ["", "k" * 65, "two words", "a/b"])
def test_invalid_request_key(api, sql, key):
    rejected(api.create(key=key), 400, "INVALID_KEY")
    empty_shop(sql)


def test_missing_request_key(api, sql):
    response = api.request("POST", "/orders", json={"quantity": 1})
    rejected(response, 400, "INVALID_KEY")
    empty_shop(sql)


@pytest.mark.parametrize(
    "options",
    [
        {"json": []},
        {"data": "oops", "headers": {"Content-Type": "application/json"}},
        {"json": {}},
        {"json": {"quantity": 2, "total": 1}},
        {"json": {"quantity": 2, "discount": 9980}},
    ],
    ids=["array", "broken-json", "no-quantity", "client-total", "client-discount"],
)
def test_reject_noncanonical_body(api, sql, options):
    headers = {"Idempotency-Key": "strict", **options.get("headers", {})}
    response = api.request("POST", "/orders", **{**options, "headers": headers})
    rejected(response, 400, "INVALID_BODY")
    empty_shop(sql)


@pytest.mark.parametrize("coupon", ["", "paper15", "OTHER", False, [], {}])
def test_unknown_coupon(api, sql, coupon):
    rejected(api.create(coupon=coupon), 422, "UNKNOWN_COUPON")
    empty_shop(sql)


@pytest.mark.parametrize("amount", [True, 8480.0, "8480", -1, 0, None])
def test_payment_amount_must_be_positive_integer(api, sql, amount):
    order = api.create().json()
    rejected(api.pay(order["id"], amount=amount), 422, "INVALID_AMOUNT")
    assert sql("SELECT state FROM orders") == [("PENDING",)]
    assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]


@pytest.mark.parametrize("payment_id", ["", "x" * 65, True, "x y"])
def test_payment_requires_valid_identifier(api, sql, payment_id):
    order = api.create().json()
    rejected(api.pay(order["id"], payment_id), 400, "INVALID_PAYMENT_ID")
    assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]


@pytest.mark.parametrize("action", ["pay", "refund", "cancel"])
def test_unknown_order(api, sql, action):
    response = api.pay(999) if action == "pay" else api.act(999, action)
    rejected(response, 404, "ORDER_NOT_FOUND")
    empty_shop(sql)


def test_route_id_outside_sqlite_integer_range(api, sql):
    rejected(api.act(2**63, "cancel"), 404, "ORDER_NOT_FOUND")
    empty_shop(sql)
