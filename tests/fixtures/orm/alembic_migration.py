"""Alembic migration using raw SQL and SQLAlchemy text() (static fixture)."""

import sqlalchemy as sa
from alembic import op


def upgrade():
    op.execute("UPDATE orders SET status = 'archived' WHERE created_at < '2023-01-01'")
    op.execute(
        sa.text(
            "DELETE FROM order_items WHERE order_id IN "
            "(SELECT id FROM orders WHERE status = 'cancelled')"
        )
    )
    op.add_column("orders", sa.Column("archived_at", sa.DateTime()))
    op.create_index("idx_orders_archived", "orders", ["archived_at"])
    sa.text("SELECT count(*) FROM orders WHERE status = 'paid'")


def downgrade():
    op.drop_index("idx_orders_archived", table_name="orders")
    op.drop_column("orders", "archived_at")
