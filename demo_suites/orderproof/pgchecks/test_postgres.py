"""同一批 HTTP 用例换真实 PostgreSQL 后端，另外证明行锁确实发生。"""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic

import psycopg

from audit.checks import discrepancies
from tests.test_async import (  # noqa: F401
    test_event_replay_before_and_after_delivery,
    test_exact_deadline_for_direct_payment,
    test_expiry_and_two_consumers_compete_for_one_event,
    test_expiry_releases_all_lines_and_coupon_once,
    test_late_capture_is_returned_once_without_reviving_order,
    test_real_worker_handles_out_of_order_duplicate_and_late_events,
)
from tests.test_checkout import test_reserve_at_exact_threshold  # noqa: F401
from tests.test_lifecycle import (  # noqa: F401
    test_cancel_then_retry_original_key,
    test_pay_refund_retries_and_reuse,
)
from tests.test_multiline import (  # noqa: F401
    test_multiline_pricing_reorder_and_refund,
    test_one_short_line_rolls_back_all_other_skus,
    test_opposite_item_order_across_guests_has_one_winner,
    test_user_scoped_key_coupon_and_ownership,
)
from tests.test_races import (  # noqa: F401
    test_concurrent_redelivery_of_one_notification,
    test_coupon_has_one_winner_with_stock_for_both,
    test_duplicate_callbacks_and_refunds,
    test_last_unit_has_one_winner,
    test_one_payment_id_cannot_pay_two_orders,
    test_parallel_same_key_returns_one_order,
    test_pay_versus_cancel_has_two_valid_outcomes,
)


def test_blocked_book_does_not_block_another_guest_buying_a_pen(api, other, database, sql):
    with ThreadPoolExecutor(max_workers=1) as workers:
        with psycopg.connect(database.dsn) as holder:
            table = psycopg.sql.Identifier(database.schema, "inventory")
            holder.execute(
                psycopg.sql.SQL("SELECT id FROM {} WHERE sku='BOOK' FOR UPDATE").format(table)
            )
            blocked = workers.submit(api.cart, ("BOOK", 1))
            deadline = monotonic() + 6
            while monotonic() < deadline:
                waiting = holder.execute("""SELECT EXISTS(SELECT 1 FROM pg_stat_activity
                            WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))""").fetchone()[0]
                if waiting:
                    break
                holder.execute("SELECT pg_stat_clear_snapshot()")
            assert waiting and not blocked.done()
            assert other.cart(("PEN", 1)).status_code == 201
            assert not blocked.done()
        assert blocked.result(timeout=8).status_code == 201
    assert sql("SELECT stock FROM inventory ORDER BY sku") == [(4,), (3,), (3,)]
    assert discrepancies(database) == []


def test_postgres_audit_detects_offsetting_rows(api, database):
    assert api.cart(("BOOK", 2), ("PEN", 2)).status_code == 201
    assert discrepancies(database) == []
    with psycopg.connect(database.dsn) as db:
        table = psycopg.sql.Identifier(database.schema, "inventory")
        db.execute(
            psycopg.sql.SQL("""UPDATE {} SET stock=CASE sku WHEN 'BOOK' THEN 4
             WHEN 'PEN' THEN 1 ELSE stock END""").format(table)
        )
    assert discrepancies(database) == [("STOCK", "BOOK", 3, 4), ("STOCK", "PEN", 2, 1)]
