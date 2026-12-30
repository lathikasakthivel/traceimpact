#!/usr/bin/env python
"""Deterministic dataset generator for the TraceImpact e-commerce demo.

Usage:
    python seed.py --db postgresql://postgres@localhost:5432/traceimpact_ecommerce --orders 4000

When invoked by TraceImpact (benchmarks.seed_script) the connection string and
dataset size arrive via ``TRACEIMPACT_DATABASE_URL`` and ``TRACEIMPACT_DATASET_SIZE``.
The dataset size is the number of orders; customers, products, items, payments
and inventory rows are derived deterministically so distributions stay stable
across sizes.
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
PROVIDERS = ["stripe", "adyen", "paypal"]
PAYMENT_STATUSES = ["completed"] * 78 + ["pending"] * 12 + ["failed"] * 10


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the TraceImpact e-commerce demo database")
    parser.add_argument("--db", default=os.environ.get("TRACEIMPACT_DATABASE_URL") or os.environ.get("DATABASE_URL"))
    parser.add_argument("--orders", type=int, default=int(os.environ.get("TRACEIMPACT_DATASET_SIZE", "4000")))
    args = parser.parse_args()
    if not args.db:
        raise SystemExit("No database URL: pass --db or set TRACEIMPACT_DATABASE_URL")

    order_count = max(200, args.orders)
    customer_count = max(80, order_count // 8)
    product_count = max(60, min(600, order_count // 8))
    rng = random.Random(20241223)
    now = datetime.now(timezone.utc)

    customers = []
    for cid in range(1, customer_count + 1):
        name = f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}"
        customers.append((cid, name, f"customer{cid}@example.com", rng.choice(COUNTRIES)))

    products = []
    prices = []
    for pid in range(1, product_count + 1):
        if pid % 29 == 0:
            name = f"Widget {rng.choice(NOUNS)} {pid}"
        else:
            name = f"{rng.choice(ADJECTIVES)} {rng.choice(NOUNS)} {pid}"
        price = round(rng.uniform(4.99, 499.99), 2)
        prices.append(price)
        products.append((pid, name, rng.choice(CATEGORIES), price))

    # A small set of customers accounts for most orders, and statuses are
    # skewed so index/parameter sensitivity is visible.
    heavy_customers = max(4, customer_count // 40)
    statuses = ["paid"] * 62 + ["shipped"] * 18 + ["pending"] * 10 + ["cancelled"] * 6 + ["refunded"] * 4
    orders = []
    items = []
    payments = []
    item_id = 1
    payment_id = 1
    for order_id in range(1, order_count + 1):
        if rng.random() < 0.55:
            customer_id = rng.randint(1, heavy_customers)
        else:
            customer_id = rng.randint(1, customer_count)
        status = rng.choice(statuses)
        if rng.random() < 0.35:
            age_seconds = rng.uniform(0, 30 * 86400)
        else:
            age_seconds = rng.uniform(30 * 86400, 365 * 86400)
        placed_at = now - timedelta(seconds=age_seconds)
        total = 0.0
        chosen_products: set[int] = set()
        for _ in range(rng.randint(1, 4)):
            product_id = rng.randint(1, product_count)
            if product_id in chosen_products:
                continue
            chosen_products.add(product_id)
            quantity = rng.randint(1, 4)
            unit_price = prices[product_id - 1]
            total += quantity * unit_price
            items.append((item_id, order_id, product_id, quantity, unit_price))
            item_id += 1
        total = round(total, 2)
        orders.append((order_id, customer_id, status, total, placed_at, f"Ship {customer_id}"))

        if status in {"paid", "shipped", "refunded"}:
            pay_status = "completed"
            paid_at = placed_at + timedelta(minutes=rng.randint(1, 30))
        else:
            pay_status = rng.choice(PAYMENT_STATUSES[30:])
            paid_at = None if pay_status != "completed" else placed_at + timedelta(minutes=5)
        payments.append(
            (
                payment_id,
                order_id,
                rng.choice(PROVIDERS),
                total,
                pay_status,
                paid_at,
                f"pay-{order_id:08d}",
            )
        )
        payment_id += 1

    inventory = []
    inventory_id = 1
    for pid in range(1, product_count + 1):
        for warehouse in ("east", "west"):
            qty = rng.randint(0, 250)
            reorder = rng.randint(10, 35)
            inventory.append((inventory_id, pid, warehouse, qty, reorder))
            inventory_id += 1

    conn = psycopg2.connect(args.db)
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE inventory, payments, order_items, orders, products, customers RESTART IDENTITY CASCADE"
            )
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
                "INSERT INTO orders (id, customer_id, status, total, placed_at, shipping_name) VALUES %s",
                orders,
                page_size=1000,
            )
            execute_values(
                cur,
                "INSERT INTO order_items (id, order_id, product_id, quantity, unit_price) VALUES %s",
                items,
                page_size=2000,
            )
            execute_values(
                cur,
                "INSERT INTO payments (id, order_id, provider, amount, status, paid_at, reference) VALUES %s",
                payments,
                page_size=1000,
            )
            execute_values(
                cur,
                "INSERT INTO inventory (id, product_id, warehouse, quantity_on_hand, reorder_level) VALUES %s",
                inventory,
                page_size=1000,
            )
            for table in ("customers", "products", "orders", "order_items", "payments", "inventory"):
                cur.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT MAX(id) FROM {table}))"
                )
            cur.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()
    print(
        f"Seeded {customer_count} customers, {product_count} products, {order_count} orders, "
        f"{len(items)} order items, {len(payments)} payments, {len(inventory)} inventory rows."
    )


if __name__ == "__main__":
    main()
