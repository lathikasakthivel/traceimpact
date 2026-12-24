-- Conditional / dynamic DDL that the static model cannot resolve completely.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_indexes WHERE indexname = 'idx_orders_created_at'
    ) THEN
        EXECUTE 'CREATE INDEX idx_orders_created_at ON orders (created_at)';
    END IF;
END
$$;

CREATE TABLE archived_orders AS
    SELECT id, customer_id, lifecycle_status, total FROM orders WHERE archived_at IS NOT NULL;

CREATE INDEX CONCURRENTLY idx_orders_archived_at ON orders (archived_at);
