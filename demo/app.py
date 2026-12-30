"""TraceImpact demo e-commerce application.

A small repository layer that issues the same queries as ``queries.sql``. Each
SQL statement carries a ``/* traceimpact:qid=<id> */`` tag so TraceImpact's
code-to-query attribution can link benchmark queries to this file (and to the
lines that changed in a pull request).

Run it directly to execute every query:

    python app.py --db postgresql://postgres@localhost:5432/traceimpact_demo
"""

from __future__ import annotations

import argparse
import os
from typing import Any, Optional

import psycopg2
import psycopg2.extras


class DemoRepository:
    """Data-access layer for the demo storefront."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.conn = psycopg2.connect(dsn)

    def close(self) -> None:
        self.conn.close()

    def _fetch(self, sql: str, params: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        with self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        self.conn.commit()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    def order_history(self, customer_id: int) -> list[dict[str, Any]]:
        """Recent orders for one customer."""
        return self._fetch(
            """
            /* traceimpact:qid=order_history */
            SELECT o.id, o.status, o.total, o.created_at
            FROM orders o
            WHERE o.customer_id = %(customer_id)s
            ORDER BY o.created_at DESC
            LIMIT 20
            """,
            {"customer_id": customer_id},
        )

    def orders_by_status(self, status: str) -> list[dict[str, Any]]:
        """Orders in a status created in the last 30 days."""
        return self._fetch(
            """
            /* traceimpact:qid=orders_by_status */
            SELECT o.id, o.customer_id, o.total, o.created_at
            FROM orders o
            WHERE o.status = %(status)s
              AND o.created_at >= now() - interval '30 days'
            ORDER BY o.created_at DESC
            LIMIT 50
            """,
            {"status": status},
        )

    def product_search(self) -> list[dict[str, Any]]:
        """Search products by name (leading wildcard)."""
        return self._fetch(
            """
            /* traceimpact:qid=product_search */
            SELECT p.id, p.name, p.price
            FROM products p
            WHERE p.name ILIKE '%widget%'
            ORDER BY p.price DESC
            LIMIT 25
            """
        )

    def customer_order_summary(self, customer_id: int) -> list[dict[str, Any]]:
        """Orders with line items and product names."""
        return self._fetch(
            """
            /* traceimpact:qid=customer_order_summary */
            SELECT o.id AS order_id, p.name AS product_name, oi.quantity, oi.unit_price
            FROM orders o
            JOIN order_items oi ON oi.order_id = o.id
            JOIN products p ON p.id = oi.product_id
            WHERE o.customer_id = %(customer_id)s
            ORDER BY o.created_at DESC
            """,
            {"customer_id": customer_id},
        )

    def top_products(self) -> list[dict[str, Any]]:
        """Revenue by product category."""
        return self._fetch(
            """
            /* traceimpact:qid=top_products */
            SELECT p.category, SUM(oi.quantity * oi.unit_price) AS revenue
            FROM order_items oi
            JOIN products p ON p.id = oi.product_id
            GROUP BY p.category
            ORDER BY revenue DESC
            """
        )

    def recent_orders_paginated(self) -> list[dict[str, Any]]:
        """Deep OFFSET pagination."""
        return self._fetch(
            """
            /* traceimpact:qid=recent_orders_paginated */
            SELECT o.id, o.customer_id, o.total, o.created_at
            FROM orders o
            ORDER BY o.created_at DESC
            LIMIT 20 OFFSET 5000
            """
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the TraceImpact demo application")
    parser.add_argument(
        "--db",
        default=os.environ.get("TRACEIMPACT_DATABASE_URL") or "postgresql://postgres@localhost:5432/traceimpact_demo",
    )
    args = parser.parse_args()
    repo = DemoRepository(args.db)
    try:
        calls = [
            ("order_history(customer_id=1)", lambda: repo.order_history(1)),
            ("orders_by_status(status='paid')", lambda: repo.orders_by_status("paid")),
            ("product_search()", lambda: repo.product_search()),
            ("customer_order_summary(customer_id=1)", lambda: repo.customer_order_summary(1)),
            ("top_products()", lambda: repo.top_products()),
            ("recent_orders_paginated()", lambda: repo.recent_orders_paginated()),
        ]
        for label, fn in calls:
            rows = fn()
            preview = rows[0] if rows else None
            print(f"{label}: {len(rows)} row(s); first={preview}")
    finally:
        repo.close()


if __name__ == "__main__":
    main()
