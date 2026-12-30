CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    token_digest TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory (
    id INTEGER PRIMARY KEY,
    sku TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    price INTEGER NOT NULL CHECK (price > 0),
    stock INTEGER NOT NULL CHECK (stock >= 0)
);
INSERT INTO inventory(id, sku, title, price, stock) VALUES
    (1,'BOOK','林间日出 · 布面手账本',4990,5),
    (2,'PEN','木舟 · 中性笔',1990,4),
    (3,'TAPE','松林 · 和纸胶带',1490,3)
ON CONFLICT(id) DO NOTHING;

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    request_key TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 15),
    coupon TEXT,
    subtotal INTEGER NOT NULL,
    discount INTEGER NOT NULL,
    total INTEGER NOT NULL CHECK (total > 0 AND total = subtotal - discount),
    created_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('PENDING','PAID','CANCELLED','REFUNDED','EXPIRED')),
    UNIQUE(user_id, request_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_coupon ON orders(user_id,coupon)
    WHERE state IN ('PENDING','PAID');
CREATE INDEX IF NOT EXISTS due_orders ON orders(expires_at) WHERE state='PENDING';

CREATE TABLE IF NOT EXISTS order_lines (
    order_id INTEGER NOT NULL REFERENCES orders(id),
    sku TEXT NOT NULL REFERENCES inventory(sku),
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
    unit_price INTEGER NOT NULL CHECK (unit_price>0),
    PRIMARY KEY (order_id,sku)
);

-- 正常支付最多收退各一笔。迟到的真实扣款按支付号单独记一收一退。
CREATE TABLE IF NOT EXISTS ledger (
    order_id INTEGER NOT NULL REFERENCES orders(id),
    kind TEXT NOT NULL CHECK (kind IN ('PAY','REFUND')),
    amount INTEGER NOT NULL CHECK (amount > 0),
    payment_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('NORMAL','RETURNED')),
    PRIMARY KEY (payment_id,kind)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_regular_entry ON ledger(order_id,kind)
    WHERE source='NORMAL';

CREATE TABLE IF NOT EXISTS callbacks (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    event_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    kind TEXT NOT NULL CHECK (kind IN ('SUCCESS','FAILED','PROCESSING')),
    delay INTEGER NOT NULL,
    due_at BIGINT NOT NULL,
    result TEXT NOT NULL DEFAULT 'QUEUED',
    UNIQUE(user_id,event_id)
);
CREATE INDEX IF NOT EXISTS due_callbacks ON callbacks(due_at,id) WHERE result='QUEUED';
