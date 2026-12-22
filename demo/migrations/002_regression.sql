-- Simulated regression migration (what a risky PR might do).
-- Replaces the composite (status, created_at) index with a narrower status-only
-- index. `orders_by_status` loses its index range scan and falls back to a
-- sequential scan + sort.

DROP INDEX IF EXISTS idx_orders_status_created_at;
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status);
