-- Fix migration: restore the regressed index and add the missing indexes
-- identified by TraceImpact's diagnostics and index advisor.

CREATE INDEX IF NOT EXISTS idx_orders_status_created_at ON orders (status, created_at DESC);
DROP INDEX IF EXISTS idx_orders_status;

-- Missing index behind the sequential scan in `order_history`.
CREATE INDEX IF NOT EXISTS idx_orders_customer_created_at ON orders (customer_id, created_at DESC);

-- Missing join indexes behind the nested loop in `customer_order_summary`.
CREATE INDEX IF NOT EXISTS idx_order_items_order_id ON order_items (order_id);
CREATE INDEX IF NOT EXISTS idx_order_items_product_id ON order_items (product_id);

-- Trigram index for the leading-wildcard search in `product_search`.
CREATE INDEX IF NOT EXISTS idx_products_name_trgm ON products USING gin (name gin_trgm_ops);

ANALYZE;
