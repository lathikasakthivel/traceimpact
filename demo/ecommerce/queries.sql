-- TraceImpact e-commerce demo workload.
-- Directives: -- name:, -- description:, -- params: key=v1,v2, -- tag: key=value

-- name: order_history
-- description: Recent orders for one customer (needs composite customer_id, placed_at DESC)
-- params: customer_id=1,25,250
-- tag: critical=true
SELECT o.id, o.status, o.total, o.placed_at
FROM orders o
WHERE o.customer_id = :customer_id
ORDER BY o.placed_at DESC
LIMIT 20;

-- name: recent_orders_by_status
-- description: Orders with a status in the last 30 days (needs composite status, placed_at DESC)
-- params: status=paid,pending
SELECT o.id, o.customer_id, o.total, o.placed_at
FROM orders o
WHERE o.status = :status
  AND o.placed_at >= now() - interval '30 days'
ORDER BY o.placed_at DESC
LIMIT 50;

-- name: order_detail
-- description: One order with line items and product names (needs order_items(order_id))
-- params: order_id=10,500
SELECT o.id AS order_id, p.name AS product_name, oi.quantity, oi.unit_price
FROM orders o
JOIN order_items oi ON oi.order_id = o.id
JOIN products p ON p.id = oi.product_id
WHERE o.id = :order_id;

-- name: payment_reconciliation
-- description: Completed payments joined back to their orders (needs payments(order_id))
SELECT o.id AS order_id, o.total, p.amount, p.provider, p.paid_at
FROM orders o
JOIN payments p ON p.order_id = o.id
WHERE p.status = 'completed'
ORDER BY p.paid_at DESC
LIMIT 100;

-- name: product_search
-- description: Leading-wildcard product search (benefits from a trigram GIN index)
-- tag: search=true
SELECT p.id, p.name, p.price
FROM products p
WHERE p.name ILIKE '%widget%'
ORDER BY p.price DESC
LIMIT 25;

-- name: low_stock
-- description: Low-stock inventory rows per warehouse (needs inventory(warehouse, quantity_on_hand))
-- params: warehouse=east,west
SELECT i.product_id, p.name, i.quantity_on_hand, i.reorder_level
FROM inventory i
JOIN products p ON p.id = i.product_id
WHERE i.warehouse = :warehouse
  AND i.quantity_on_hand <= i.reorder_level
ORDER BY i.quantity_on_hand ASC
LIMIT 50;

-- name: recent_orders_paginated
-- description: Deep OFFSET pagination anti-pattern
SELECT o.id, o.customer_id, o.total, o.placed_at
FROM orders o
ORDER BY o.placed_at DESC
LIMIT 20 OFFSET 1500;
