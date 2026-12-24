"""Realistic Django ORM QuerySet patterns (static extraction fixture)."""

from shop.models import Order


def customer_orders(customer_id):
    return (
        Order.objects.filter(customer_id=customer_id, status="paid")
        .exclude(total__lt=10)
        .order_by("-created_at", "id")[:20]
    )


def order_page():
    return Order.objects.filter(status="paid").values("id", "total").order_by("id")[10:20]


def paid_count():
    return Order.objects.filter(status="paid", total__gte=100).count()


def any_paid():
    return Order.objects.filter(status="paid").exists()


def first_paid():
    return Order.objects.filter(status="paid").first()


def with_customer():
    return Order.objects.select_related("customer").filter(status="paid").order_by("-id")


def raw_orders():
    return Order.objects.raw(
        "SELECT id, total FROM orders WHERE status = 'paid' ORDER BY created_at DESC"
    )
