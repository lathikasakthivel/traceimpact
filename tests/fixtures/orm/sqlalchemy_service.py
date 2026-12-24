"""Realistic SQLAlchemy 2.0 service queries (static extraction fixture).

These functions mirror common e-commerce read paths. They are intentionally
limited to constructs the static extractor can reconstruct conservatively;
see ``sqlalchemy_unsupported.py`` for refused patterns.
"""

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import selectinload

from app.models import Customer, Order


def list_customer_orders(session, customer_id):
    stmt = (
        select(Order)
        .where(Order.customer_id == customer_id, Order.status == "paid")
        .order_by(Order.created_at.desc())
        .limit(20)
        .offset(10)
    )
    return session.scalars(stmt).all()


def paid_or_high_value(session):
    return session.execute(
        select(Order.id)
        .where(or_(and_(Order.status == "paid", Order.total > 100), Order.customer_id == 7))
        .order_by(Order.id)
    )


def order_totals(session):
    return session.execute(
        select(Order.customer_id, func.sum(Order.total).label("revenue"))
        .group_by(Order.customer_id)
        .having(func.sum(Order.total) > 500)
        .order_by(func.sum(Order.total).desc())
    )


def count_paid(session):
    return session.scalar(
        select(func.count()).select_from(Order).where(Order.status == "paid")
    )


def recent_orders_with_customer(session):
    return session.execute(
        select(Order.id, Customer.country)
        .join(Customer, Order.customer_id == Customer.id)
        .where(Customer.country == "US")
        .order_by(Order.created_at.desc())
        .limit(50)
    )


def paged_query(session):
    return session.query(Order).filter(Order.status == "paid").order_by(Order.id)[10:20]


def parameterized(session, customer_id):
    return session.execute(select(Order.id).where(Order.customer_id == customer_id))


def eager_loaded(session):
    return session.scalars(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.status == "paid")
    )
