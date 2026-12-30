-- TraceImpact e-commerce demo: base schema.
--
-- Six related tables with foreign keys and a realistic mix of useful and
-- intentionally missing indexes. Query the generated traceimpact.yml or the
-- demo README for which indexes are deliberately absent in 001.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE customers (
    id serial PRIMARY KEY,
    name text NOT NULL,
    email text NOT NULL UNIQUE,
    country text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE products (
    id serial PRIMARY KEY,
    name text NOT NULL,
    category text NOT NULL,
    price numeric(10, 2) NOT NULL CHECK (price >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    customer_id integer NOT NULL REFERENCES customers(id),
    status text NOT NULL,
    total numeric(12, 2) NOT NULL DEFAULT 0,
    placed_at timestamptz NOT NULL DEFAULT now(),
    shipping_name text NOT NULL,
    notes text
);

CREATE TABLE order_items (
    id bigserial PRIMARY KEY,
    order_id bigint NOT NULL REFERENCES orders(id),
    product_id integer NOT NULL REFERENCES products(id),
    quantity integer NOT NULL CHECK (quantity > 0),
    unit_price numeric(10, 2) NOT NULL,
    UNIQUE (order_id, product_id)
);

CREATE TABLE payments (
    id bigserial PRIMARY KEY,
    order_id bigint NOT NULL REFERENCES orders(id),
    provider text NOT NULL,
    amount numeric(12, 2) NOT NULL,
    status text NOT NULL,
    paid_at timestamptz,
    reference text NOT NULL UNIQUE
);

CREATE TABLE inventory (
    id bigserial PRIMARY KEY,
    product_id integer NOT NULL REFERENCES products(id),
    warehouse text NOT NULL CHECK (warehouse IN ('east', 'west')),
    quantity_on_hand integer NOT NULL CHECK (quantity_on_hand >= 0),
    reorder_level integer NOT NULL DEFAULT 10 CHECK (reorder_level >= 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (product_id, warehouse)
);

-- Useful indexes present in the base schema. The regression migration (002)
-- drops the two composite order indexes and replaces them with narrow ones.
CREATE INDEX idx_orders_customer_placed ON orders (customer_id, placed_at DESC);
CREATE INDEX idx_orders_status_placed ON orders (status, placed_at DESC);
CREATE INDEX idx_products_category ON products (category);
CREATE INDEX idx_payments_paid_at ON payments (paid_at DESC);

-- Intentionally NOT indexed in the base schema:
--   order_items(order_id)           (join/N+1 hotspot)
--   order_items(product_id)         (product reporting joins)
--   payments(order_id)              (order -> payment reconciliation)
--   inventory(warehouse, quantity_on_hand) (low-stock scans)
--   products(name) trigram          (leading-wildcard product search)
