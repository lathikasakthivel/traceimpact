CREATE TYPE order_status AS ENUM ('pending', 'paid', 'shipped', 'cancelled');
CREATE SEQUENCE order_number_seq START WITH 1000 INCREMENT BY 1;

CREATE TABLE customers (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email text NOT NULL UNIQUE,
    country text NOT NULL DEFAULT 'US'
);

CREATE TABLE products (
    id bigint PRIMARY KEY,
    sku text NOT NULL,
    name text NOT NULL,
    category text NOT NULL,
    price numeric(12, 2) NOT NULL,
    attributes jsonb,
    is_active boolean NOT NULL DEFAULT true
);

CREATE TABLE orders (
    id bigint PRIMARY KEY,
    customer_id bigint NOT NULL REFERENCES customers (id),
    status order_status NOT NULL DEFAULT 'pending',
    subtotal numeric(12, 2) NOT NULL,
    tax numeric(12, 2) NOT NULL,
    total numeric(12, 2) GENERATED ALWAYS AS (subtotal + tax) STORED,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT orders_customer_status_key UNIQUE (customer_id, status)
);

CREATE TABLE order_items (
    id bigserial PRIMARY KEY,
    order_id bigint NOT NULL,
    product_id bigint NOT NULL REFERENCES products (id),
    quantity integer NOT NULL CHECK (quantity > 0),
    CONSTRAINT order_items_order_id_fkey FOREIGN KEY (order_id)
        REFERENCES orders (id) ON DELETE CASCADE
);

CREATE INDEX idx_orders_customer_created
    ON orders (customer_id, created_at DESC);
CREATE INDEX idx_orders_paid_recent
    ON orders (created_at DESC) INCLUDE (total)
    WHERE status = 'paid';
CREATE INDEX idx_customers_lower_email
    ON customers (lower(email));
CREATE UNIQUE INDEX idx_products_sku ON products (sku);
CREATE INDEX idx_products_attributes ON products USING gin (attributes jsonb_path_ops);

CREATE VIEW active_products AS
    SELECT id, sku, name, price FROM products WHERE is_active;

CREATE MATERIALIZED VIEW order_totals_mv AS
    SELECT customer_id, count(*) AS order_count, sum(total) AS revenue
    FROM orders GROUP BY customer_id;

CREATE TABLE events (
    id bigint NOT NULL,
    occurred_at timestamptz NOT NULL,
    payload jsonb
) PARTITION BY RANGE (occurred_at);

CREATE TABLE events_2025 PARTITION OF events
    FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');

CREATE TABLE events_2026 PARTITION OF events
    FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
