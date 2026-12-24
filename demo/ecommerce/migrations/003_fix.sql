-- Corrected migration: restore the regressed composite indexes and add the
-- missing indexes for the join, reconciliation, low-stock and search queries.

CREATE INDEX IF NOT EXISTS idx_orders_customer_placed ON orders (customer_id, placed_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_status_placed ON orders (status, placed_at DESC);
DROP INDEX IF EXISTS idx_orders_customer;
DROP INDEX IF EXISTS idx_orders_status;

CREATE INDEX IF NOT EXISTS idx_order_items_order_id ON order_items (order_id);
CREATE INDEX IF NOT EXISTS idx_order_items_product_id ON order_items (product_id);
CREATE INDEX IF NOT EXISTS idx_payments_order_id ON payments (order_id);
CREATE INDEX IF NOT EXISTS idx_inventory_warehouse_qty
    ON inventory (warehouse, quantity_on_hand);
CREATE INDEX IF NOT EXISTS idx_products_name_trgm
    ON products USING gin (name gin_trgm_ops);

ANALYZE;
