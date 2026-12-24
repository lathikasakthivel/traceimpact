ALTER TABLE orders ADD COLUMN archived_at timestamptz;
ALTER TABLE orders RENAME COLUMN status TO lifecycle_status;
ALTER TABLE order_items ALTER COLUMN quantity SET NOT NULL;
ALTER TABLE order_items DROP CONSTRAINT order_items_order_id_fkey;

DROP INDEX idx_orders_customer_created;
CREATE INDEX idx_orders_lifecycle_created
    ON orders (lifecycle_status, created_at DESC);

CREATE OR REPLACE VIEW active_products AS
    SELECT id, sku, name, price FROM products WHERE is_active AND price > 0;

DROP MATERIALIZED VIEW order_totals_mv;
ALTER TABLE orders RENAME CONSTRAINT orders_customer_status_key TO orders_customer_lifecycle_key;
