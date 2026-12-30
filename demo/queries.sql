-- TraceImpact demo workload: an e-commerce schema with deliberately imperfect queries.
-- Directives: -- name:, -- description:, -- params: key=v1,v2, -- tag: key=value

-- name: order_history
-- description: Recent orders for a customer (missing composite index; parameter-sensitive)
-- params: customer_id=1,250,5000
-- tag: critical=true
SELECT o.id, o.status, o.total, o.created_at
FROM orders o
WHERE o.customer_id = :customer_id
ORDER BY o.created_at DESC
LIMIT 20;

-- name: orders_by_status
-- description: Recent orders in a status (regresses when idx_orders_status_created_at is dropped)
-- params: status=paid,pending
-- tag: critical=true
SELECT o.id, o.customer_id, o.total, o.created_at
FROM orders o
WHERE o.status = :status
  AND o.created_at >= now() - interval '30 days'
ORDER BY o.created_at DESC
LIMIT 50;

-- name: product_search
-- description: Leading-wildcard product search (cannot use a B-tree index)
-- tag: search=true
SELECT p.id, p.name, p.price
FROM products p
WHERE p.name ILIKE '%widget%'
ORDER BY p.price DESC
LIMIT 25;

-- name: customer_order_summary
-- description: Orders with line items and product names (nested loop without an order_items index)
-- params: customer_id=1,50
SELECT o.id AS order_id, p.name AS product_name, oi.quantity, oi.unit_price
FROM orders o
JOIN order_items oi ON oi.order_id = o.id
JOIN products p ON p.id = oi.product_id
WHERE o.customer_id = :customer_id
ORDER BY o.created_at DESC;

-- name: top_products
-- description: Revenue by category (aggregate baseline)
SELECT p.category, SUM(oi.quantity * oi.unit_price) AS revenue
FROM order_items oi
JOIN products p ON p.id = oi.product_id
GROUP BY p.category
ORDER BY revenue DESC;

-- name: recent_orders_paginated
-- description: Deep OFFSET pagination anti-pattern
SELECT o.id, o.customer_id, o.total, o.created_at
FROM orders o
ORDER BY o.created_at DESC
LIMIT 20 OFFSET 5000;
