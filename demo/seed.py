#!/usr/bin/env python
"""Deterministic dataset generator for the TraceImpact e-commerce demo.

Usage:
    python seed.py --db postgresql://postgres@localhost:5432/traceimpact_demo --orders 20000

When invoked by TraceImpact (benchmarks.seed_script) the connection string and
dataset size arrive via ``TRACEIMPACT_DATABASE_URL`` and ``TRACEIMPACT_DATASET_SIZE``.
The dataset size is the number of orders; customers, products and order items
are derived from it so the data distribution stays stable across sizes.
"""

from __future__ import annotations

import argparse
import os
import random
from datetime import datetime, timedelta, timezone

import psycopg2
from psycopg2.extras import execute_values

CATEGORIES = ["electronics", "books", "clothing", "home", "sports", "toys", "beauty", "garden"]
ADJECTIVES = ["Compact", "Premium", "Eco", "Smart", "Classic", "Ultra", "Portable", "Deluxe", "Essential", "Pro"]
NOUNS = [
    "Speaker", "Lamp", "Backpack", "Blender", "Notebook", "Jacket", "Bottle", "Charger",
    "Sneakers", "Kettle", "Puzzle", "Planter", "Headphones", "Scarf", "Cushion", "Mouse",
]
COUNTRIES = ["US", "GB", "DE", "FR", "IN", "CA", "AU", "JP", "BR", "NL"]
FIRST_NAMES = ["Alex", "Sam", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Jamie", "Avery", "Quinn"]
LAST_NAMES = ["Smith", "Patel", "Garcia", "Kim", "Muller", "Silva", "Nguyen", "Brown", "Wilson", "Chen"]


def generate_orders(order_count: int) -> list[tuple]:
    rng = random.Random(42)
    now = datetime.now(timezone.utc)
    statuses = ["paid"] * 70 + ["shipped"] * 15 + ["pending"] * 8 + ["cancelled"] * 5 + ["refunded"] * 2
    orders = []
    for order_id in range(1, order_count + 1):
        status = rng.choice(statuses)
        if rng.random() < 0.25:
            age_seconds = rng.uniform(0, 30 * 86400)  # last 30 days
        else:
            age_seconds = rng.uniform(30 * 86400, 365 * 86400)
        created_at = now - timedelta(seconds=age_seconds)
        orders.append((order_id, status, created_at, age_seconds))
    return orders


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the TraceImpact demo database")
    parser.add_argument("--db", default=os.environ.get("TRACEIMPACT_DATABASE_URL") or os.environ.get("DATABASE_URL"))
    parser.add_argument("--orders", type=int, default=int(os.environ.get("TRACEIMPACT_DATASET_SIZE", "20000")))
    args = parser.parse_args()
    if not args.db:
        raise SystemExit("No database URL: pass --db or set TRACEIMPACT_DATABASE_URL")

    order_count = max(100, args.orders)
    customer_count = max(50, order_count // 4)
    product_count = max(200, min(2000, order_count // 10))
    rng = random.Random(1337)
    now = datetime.now(timezone.utc)

    # ---- customers ---------------------------------------------------------
    customers = []
    for cid in range(1, customer_count + 1):
        name = f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}"
        customers.append((cid, name, f"customer{cid}@example.com", rng.choice(COUNTRIES)))

    # ---- products ----------------------------------------------------------
    products = []
    prices = []
    for pid in range(1, product_count + 1):
        if pid % 37 == 0:
            name = f"Widget {rng.choice(NOUNS)} {pid}"
        else:
            name = f"{rng.choice(ADJECTIVES)} {rng.choice(NOUNS)} {pid}"
        price = round(rng.uniform(4.99, 499.99), 2)
        prices.append(price)
        products.append((pid, name, rng.choice(CATEGORIES), price))

    # ---- orders & items ----------------------------------------------------
    heavy_customers = max(5, customer_count // 50)  # ~2% of customers are very active
    statuses = ["paid"] * 70 + ["shipped"] * 15 + ["pending"] * 8 + ["cancelled"] * 5 + ["refunded"] * 2
    orders = []
    items = []
    item_id = 1
    for order_id in range(1, order_count + 1):
        if rng.random() < 0.60:
            customer_id = rng.randint(1, heavy_customers)
        else:
            customer_id = rng.randint(1, customer_count)
        status = rng.choice(statuses)
        if rng.random() < 0.25:
            age_seconds = rng.uniform(0, 30 * 86400)
        else:
            age_seconds = rng.uniform(30 * 86400, 365 * 86400)
        created_at = now - timedelta(seconds=age_seconds)
        total = 0.0
        for _ in range(rng.randint(1, 5)):
            product_id = rng.randint(1, product_count)
            quantity = rng.randint(1, 4)
            unit_price = prices[product_id - 1]
            total += quantity * unit_price
            items.append((item_id, order_id, product_id, quantity, unit_price))
            item_id += 1
        orders.append((order_id, customer_id, status, round(total, 2), created_at))

    conn = psycopg2.connect(args.db)
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE order_items, orders, products, customers RESTART IDENTITY CASCADE")
            execute_values(
                cur,
                "INSERT INTO customers (id, name, email, country) VALUES %s",
                customers,
                page_size=1000,
            )
            execute_values(
                cur,
                "INSERT INTO products (id, name, category, price) VALUES %s",
                products,
                page_size=1000,
            )
            execute_values(
                cur,
                "INSERT INTO orders (id, customer_id, status, total, created_at) VALUES %s",
                orders,
                page_size=1000,
            )
            execute_values(
                cur,
                "INSERT INTO order_items (id, order_id, product_id, quantity, unit_price) VALUES %s",
                items,
                page_size=2000,
            )
            # Reset sequences to max(id) so application inserts keep working.
            cur.execute("SELECT setval(pg_get_serial_sequence('customers', 'id'), (SELECT MAX(id) FROM customers))")
            cur.execute("SELECT setval(pg_get_serial_sequence('products', 'id'), (SELECT MAX(id) FROM products))")
            cur.execute("SELECT setval(pg_get_serial_sequence('orders', 'id'), (SELECT MAX(id) FROM orders))")
            cur.execute("SELECT setval(pg_get_serial_sequence('order_items', 'id'), (SELECT MAX(id) FROM order_items))")
            cur.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()
    print(
        f"Seeded {customer_count} customers, {product_count} products, {order_count} orders, {len(items)} order items."
    )


if __name__ == "__main__":
    main()
