"""SQLAlchemy constructs the static extractor must refuse rather than guess."""

from sqlalchemy import func, select

from app.models import Customer, Order


def subquery_filter(session):
    subq = select(Order.customer_id).where(Order.total > 100).scalar_subquery()
    return session.execute(select(Customer.id).where(Customer.id.in_(subq)))


def function_filter(session):
    return session.execute(select(Order.id).where(func.lower(Order.status) == "paid"))


def relationship_join(session):
    return session.execute(select(Order.id).join(Order.customer))


def opaque_in_list(session, ids):
    return session.execute(select(Order.id).where(Order.id.in_(ids)))


def opaque_limit(session, limit):
    return session.execute(select(Order.id).limit(limit))


def window_annotation(session):
    return session.execute(
        select(Order.id, func.row_number().over(order_by=Order.created_at).label("rn"))
    )
