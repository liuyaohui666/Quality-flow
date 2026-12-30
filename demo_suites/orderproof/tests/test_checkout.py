import pytest

from tests.checks import empty_shop, rejected


@pytest.mark.smoke
def test_reserve_at_exact_threshold(api, sql):
    response = api.create()
    assert response.status_code == 201
    order = response.json()
    assert order["state"] == "PENDING"
    assert (order["subtotal"], order["discount"], order["total"]) == (9980, 1500, 8480)
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
    assert sql("SELECT quantity, coupon, total, state FROM orders") == [
        (2, "PAPER15", 8480, "PENDING")
    ]
    assert api.store()["coupon"]["available"] is False


def test_coupon_below_minimum_does_not_consume_key(api, sql):
    rejected(api.create(1, key="fixed"), 422, "BELOW_MINIMUM")
    empty_shop(sql)
    assert api.create(2, key="fixed").status_code == 201


def test_sell_last_units_then_fail_cleanly(api, sql):
    assert api.create(1, None).json()["total"] == 4990
    rejected(api.create(5, None), 409, "NO_STOCK")
    remaining = api.create(4, None)
    assert remaining.status_code == 201
    assert remaining.json()["total"] == 19960
    rejected(api.create(1, None), 409, "NO_STOCK")
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(0,)]
    assert sql("SELECT SUM(quantity), COUNT(*) FROM orders") == [(5, 2)]


def test_five_units_and_coupon(api, sql):
    result = api.create(5)
    assert result.status_code == 201
    assert result.json()["total"] == 23450
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(0,)]


def test_same_body_same_key_is_replay_even_with_busy_coupon(api, sql):
    key = "r" * 64
    first, retry = [api.create(key=key) for _ in range(2)]
    assert [first.status_code, retry.status_code] == [201, 200]
    assert first.json() == retry.json()
    assert "request_key" not in first.json()
    assert sql("SELECT COUNT(*) FROM orders") == [(1,)]
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]


@pytest.mark.parametrize(("quantity", "coupon"), [(3, "PAPER15"), (2, None)])
def test_reuse_key_for_different_intent_is_rejected(api, sql, quantity, coupon):
    assert api.create(key="same").status_code == 201
    rejected(api.create(quantity, coupon, key="same"), 409, "KEY_CONFLICT")
    assert sql("SELECT quantity, coupon FROM orders") == [(2, "PAPER15")]
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]


def test_omitted_coupon_equals_null(api):
    result = api.request(
        "POST", "/orders", headers={"Idempotency-Key": "single"}, json={"quantity": 1}
    )
    assert result.status_code == 201
    assert result.json() == api.create(1, None, key="single").json()
    assert api.store()["coupon"]["available"] is True


def test_sold_out_does_not_consume_coupon_or_key(api, sql):
    first = api.create(5, None).json()
    rejected(api.create(key="waiting"), 409, "NO_STOCK")
    assert api.store()["coupon"]["available"] is True
    assert api.act(first["id"], "cancel").status_code == 200
    assert api.create(key="waiting").status_code == 201
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(3,)]
