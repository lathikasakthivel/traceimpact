-- Simulated regression migration.
--
-- Replaces the composite (customer_id, placed_at DESC) and
-- (status, placed_at DESC) indexes with narrow single-column indexes. Order
-- history and recent-orders-by-status lose their ordered index scans and fall
-- back to scanning/sorting more rows.

DROP INDEX IF EXISTS idx_orders_customer_placed;
CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders (customer_id);

DROP INDEX IF EXISTS idx_orders_status_placed;
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status);
