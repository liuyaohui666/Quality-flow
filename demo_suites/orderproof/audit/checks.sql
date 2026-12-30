-- 从业务约定重建价格和期初数。不要从被测系统的库存或已落单价格生成预期。
WITH catalog(sku,price,initial_stock) AS (
    VALUES ('BOOK',4990,5),('PEN',1990,4),('TAPE',1490,3)
),
reserved AS (
    SELECT l.sku,SUM(l.quantity) AS qty
    FROM order_lines l JOIN orders o ON o.id=l.order_id
    WHERE o.state IN ('PENDING','PAID') GROUP BY l.sku
),
rollup AS (
    SELECT o.id,COALESCE(SUM(l.quantity),0) AS units,
           COALESCE(SUM(l.quantity*c.price),0) AS gross
    FROM orders o LEFT JOIN order_lines l ON o.id=l.order_id
    LEFT JOIN catalog c ON l.sku=c.sku GROUP BY o.id
),
expected AS (
    SELECT o.*,r.units,r.gross,CAST(o.id AS TEXT) AS ref,
           r.gross-CASE WHEN coupon='PAPER15' AND r.gross>=9980 THEN 1500 ELSE 0 END AS due
    FROM orders o JOIN rollup r ON o.id=r.id
),
money AS (
    SELECT ref,
           CASE WHEN state IN ('PAID','REFUNDED') THEN due ELSE 0 END AS pay_due,
           CASE WHEN state='REFUNDED' THEN due ELSE 0 END AS refund_due,
           COALESCE(p.amount,0) AS paid,COALESCE(r.amount,0) AS refunded
    FROM expected e
    LEFT JOIN ledger p ON p.order_id=e.id AND p.source='NORMAL' AND p.kind='PAY'
    LEFT JOIN ledger r ON r.order_id=e.id AND r.source='NORMAL' AND r.kind='REFUND'
                       AND r.payment_id=p.payment_id
),
-- 对每个迟到或金额不符的已捕获支付单独查一收一退，包括两笔金额相互抵消的情形。
returned AS (
    SELECT CAST(c.order_id AS TEXT)||'/'||c.payment_id AS ref,c.amount,
           COALESCE(p.amount,0) AS paid,COALESCE(r.amount,0) AS refunded
    FROM callbacks c
    LEFT JOIN ledger p ON p.payment_id=c.payment_id AND p.order_id=c.order_id
                       AND p.kind='PAY' AND p.source='RETURNED'
    LEFT JOIN ledger r ON r.payment_id=c.payment_id AND r.order_id=c.order_id
                       AND r.kind='REFUND' AND r.source='RETURNED'
    WHERE c.result='AUTO_REFUND'
),
checks(rule,ref,want,got) AS (
    SELECT 'STOCK',c.sku,c.initial_stock-COALESCE(r.qty,0),i.stock
    FROM catalog c LEFT JOIN reserved r ON r.sku=c.sku LEFT JOIN inventory i ON i.sku=c.sku
    UNION ALL
    SELECT 'CATALOG_PRICE',c.sku,c.price,i.price
    FROM catalog c LEFT JOIN inventory i ON c.sku=i.sku
    UNION ALL
    SELECT 'UNKNOWN_SKU',i.sku,0,1 FROM inventory i
    WHERE NOT EXISTS (SELECT 1 FROM catalog c WHERE c.sku=i.sku)
    UNION ALL
    SELECT 'UNIT_PRICE',CAST(order_id AS TEXT)||'/'||l.sku,c.price,l.unit_price
    FROM order_lines l JOIN catalog c ON c.sku=l.sku
    UNION ALL
    SELECT 'QUANTITY',ref,units,quantity FROM expected
    UNION ALL
    SELECT 'SUBTOTAL',ref,gross,subtotal FROM expected
    UNION ALL
    SELECT 'TOTAL',ref,due,total FROM expected
    UNION ALL
    SELECT 'MINIMUM',ref,9980,gross FROM expected WHERE coupon IS NOT NULL AND gross<9980
    UNION ALL
    SELECT 'DOUBLE_USE','user/'||CAST(user_id AS TEXT),1,COUNT(*)
    FROM orders WHERE coupon IS NOT NULL AND state IN ('PENDING','PAID')
    GROUP BY user_id HAVING COUNT(*)>1
    UNION ALL
    SELECT 'PAY',ref,pay_due,paid FROM money
    UNION ALL
    SELECT 'REFUND',ref,refund_due,refunded FROM money
    UNION ALL
    SELECT 'RETURN_PAY',ref,amount,paid FROM returned
    UNION ALL
    SELECT 'RETURN_REFUND',ref,amount,refunded FROM returned
    UNION ALL
    SELECT 'UNMATCHED_RETURN',CAST(l.order_id AS TEXT)||'/'||l.payment_id,0,l.amount
    FROM ledger l WHERE source='RETURNED' AND NOT EXISTS (
        SELECT 1 FROM callbacks c WHERE c.order_id=l.order_id AND c.payment_id=l.payment_id
                                    AND c.result='AUTO_REFUND')
    UNION ALL
    SELECT 'ORPHAN',CAST(order_id AS TEXT),0,amount FROM ledger l
    WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.id=l.order_id)
    UNION ALL
    SELECT 'EVENT_OWNER','event/'||CAST(c.id AS TEXT),o.user_id,c.user_id
    FROM callbacks c JOIN orders o ON o.id=c.order_id
)
SELECT rule,ref,CAST(want AS TEXT) AS expected_value,CAST(got AS TEXT) AS actual_value
FROM checks WHERE want<>got OR got IS NULL
UNION ALL
SELECT 'COUPON',ref,'PAPER15',coupon FROM expected WHERE coupon<>'PAPER15'
ORDER BY 1,2;
