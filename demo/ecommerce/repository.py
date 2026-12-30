"""Data-access layer for the TraceImpact e-commerce demo.

Contains both raw SQL and SQLAlchemy ORM query patterns. The SQL strings and
builder chains are tagged with ``traceimpact:qid=<id>`` comments matching
``queries.sql`` so ``traceimpact code extract`` / ``traceimpact code map`` can
attribute benchmark queries to these functions.

Deliberately includes:
  * an N+1 pattern in ``ORMRepository.customer_orders_n_plus_one``;
  * a deep OFFSET query;
  * a leading-wildcard product search;
  * parameterized queries whose plans depend on customer/status values.

SQLAlchemy is optional at runtime; TraceImpact's static extraction reads this
file without importing it. The raw SQL repository only needs ``psycopg2``.
"""

from __future__ import annotations

import os
from typing import Any, Optional

try:  # Raw SQL execution requires psycopg2; static extraction does not import this module.
    import psycopg2
    import psycopg2.extras
except ImportError:  # pragma: no cover - documentation/demo convenience
    psycopg2 = None  # type: ignore[assignment]


class RawRepository:
    """Repository using hand-written SQL (same statements as queries.sql)."""

    def __init__(self, dsn: Optional[str] = None) -> None:
        if psycopg2 is None:
            raise RuntimeError("psycopg2 is required to execute the raw repository")
        self.dsn = dsn or os.environ.get("TRACEIMPACT_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not self.dsn:
            raise ValueError("Pass a PostgreSQL DSN or set TRACEIMPACT_DATABASE_URL")
        self.conn = psycopg2.connect(self.dsn)

    def close(self) -> None:
        self.conn.close()

    def _fetch(self, sql: str, params: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        with self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        self.conn.commit()
        return [dict(row) for row in rows]

    def order_history(self, customer_id: int) -> list[dict[str, Any]]:
        return self._fetch(
            """
            /* traceimpact:qid=order_history */
            SELECT o.id, o.status, o.total, o.placed_at
            FROM orders o
            WHERE o.customer_id = %(customer_id)s
            ORDER BY o.placed_at DESC
            LIMIT 20
            """,
            {"customer_id": customer_id},
        )

    def recent_orders_by_status(self, status: str) -> list[dict[str, Any]]:
        return self._fetch(
            """
            /* traceimpact:qid=recent_orders_by_status */
            SELECT o.id, o.customer_id, o.total, o.placed_at
            FROM orders o
            WHERE o.status = %(status)s
              AND o.placed_at >= now() - interval '30 days'
            ORDER BY o.placed_at DESC
            LIMIT 50
            """,
            {"status": status},
        )

    def order_detail(self, order_id: int) -> list[dict[str, Any]]:
        return self._fetch(
            """
            /* traceimpact:qid=order_detail */
            SELECT o.id AS order_id, p.name AS product_name, oi.quantity, oi.unit_price
            FROM orders o
            JOIN order_items oi ON oi.order_id = o.id
            JOIN products p ON p.id = oi.product_id
            WHERE o.id = %(order_id)s
            """,
            {"order_id": order_id},
        )

    def payment_reconciliation(self) -> list[dict[str, Any]]:
        return self._fetch(
            """
            /* traceimpact:qid=payment_reconciliation */
            SELECT o.id AS order_id, o.total, p.amount, p.provider, p.paid_at
            FROM orders o
            JOIN payments p ON p.order_id = o.id
            WHERE p.status = 'completed'
            ORDER BY p.paid_at DESC
            LIMIT 100
            """
        )

    def product_search(self) -> list[dict[str, Any]]:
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

    def low_stock(self, warehouse: str) -> list[dict[str, Any]]:
        return self._fetch(
            """
            /* traceimpact:qid=low_stock */
            SELECT i.product_id, p.name, i.quantity_on_hand, i.reorder_level
            FROM inventory i
            JOIN products p ON p.id = i.product_id
            WHERE i.warehouse = %(warehouse)s
              AND i.quantity_on_hand <= i.reorder_level
            ORDER BY i.quantity_on_hand ASC
            LIMIT 50
            """,
            {"warehouse": warehouse},
        )

    def recent_orders_paginated(self) -> list[dict[str, Any]]:
        return self._fetch(
            """
            /* traceimpact:qid=recent_orders_paginated */
            SELECT o.id, o.customer_id, o.total, o.placed_at
            FROM orders o
            ORDER BY o.placed_at DESC
            LIMIT 20 OFFSET 1500
            """
        )


class ORMRepository:
    """SQLAlchemy query-builder equivalents plus a deliberate N+1 example.

    Requires ``pip install sqlalchemy`` to execute; TraceImpact statically
    extracts the representative SQL even when SQLAlchemy is not installed.
    """

    def __init__(self, session) -> None:
        self.session = session

    def order_history(self, customer_id: int):
        from sqlalchemy import select

        from models import Order

        stmt = (  # traceimpact:qid=order_history
            select(Order)
            .where(Order.customer_id == customer_id)
            .order_by(Order.placed_at.desc())
            .limit(20)
        )
        return self.session.scalars(stmt).all()

    def recent_orders_by_status(self, status: str):
        from sqlalchemy import select

        from models import Order

        stmt = (  # traceimpact:qid=recent_orders_by_status
            select(Order.id, Order.status, Order.total)
            .where(Order.status == status)
            .order_by(Order.placed_at.desc())
            .limit(50)
        )
        return self.session.execute(stmt).all()

    def order_detail(self, order_id: int):
        from sqlalchemy import select

        from models import Order, OrderItem, Product

        stmt = (  # traceimpact:qid=order_detail
            select(Order.id, Product.name, OrderItem.quantity, OrderItem.unit_price)
            .join(OrderItem, OrderItem.order_id == Order.id)
            .join(Product, Product.id == OrderItem.product_id)
            .where(Order.id == order_id)
        )
        return self.session.execute(stmt).all()

    def product_search(self):
        from sqlalchemy import select

        from models import Product

        return self.session.scalars(
            # traceimpact:qid=product_search
            select(Product)
            .where(Product.name.like("%widget%"))
            .order_by(Product.price.desc())
            .limit(25)
        ).all()

    def customer_orders_n_plus_one(self, customer_id: int):
        """Deliberate N+1: fetch orders, then query items and payments per order.

        TraceImpact extracts the outer and inner builder queries statically for
        source attribution and ORM extraction. ``scripts/runtime_demo.py``
        observes this method at runtime through the opt-in SQLAlchemy
        instrumentation and quantifies repeated executions; compare it with
        :meth:`customer_orders_batched`.
        """
        from sqlalchemy import select

        from models import Order, OrderItem, Payment

        orders = self.session.scalars(
            # traceimpact:qid=customer_orders_outer
            select(Order)
            .where(Order.customer_id == customer_id)
            .order_by(Order.placed_at.desc())
            .limit(20)
        ).all()
        for order in orders:
            items = self.session.scalars(
                # traceimpact:qid=order_items_inner
                select(OrderItem).where(OrderItem.order_id == order.id)
            ).all()
            payments = self.session.scalars(
                # traceimpact:qid=payments_inner
                select(Payment).where(Payment.order_id == order.id)
            ).all()
            order._items_preview = items
            order._payments_preview = payments
        return orders

    def customer_orders_batched(self, customer_id: int):
        """Fixed variant: same outer order query with eager-loaded items/payments.

        ``selectinload`` issues one batched ``IN`` query per relationship for
        the whole page of orders instead of two queries per order. Run
        ``scripts/runtime_demo.py`` to measure before/after runtime captures.
        """
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        from models import Order

        stmt = (
            select(Order)
            .options(selectinload(Order.items), selectinload(Order.payments))
            .where(Order.customer_id == customer_id)
            .order_by(Order.placed_at.desc())
            .limit(20)
        )
        orders = self.session.scalars(stmt).all()
        return orders


def main() -> None:
    """Small smoke run for the raw SQL repository (never mutates data)."""
    repo = RawRepository()
    try:
        print(f"order_history(1): {len(repo.order_history(1))} row(s)")
        print(f"recent_orders_by_status('paid'): {len(repo.recent_orders_by_status('paid'))} row(s)")
        print(f"order_detail(10): {len(repo.order_detail(10))} row(s)")
        print(f"payment_reconciliation(): {len(repo.payment_reconciliation())} row(s)")
        print(f"product_search(): {len(repo.product_search())} row(s)")
        print(f"low_stock('east'): {len(repo.low_stock('east'))} row(s)")
        print(f"recent_orders_paginated(): {len(repo.recent_orders_paginated())} row(s)")
    finally:
        repo.close()


if __name__ == "__main__":
    main()
