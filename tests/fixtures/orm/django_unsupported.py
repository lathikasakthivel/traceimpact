"""Django ORM constructs the static extractor must refuse rather than guess."""

from django.db.models import Count, F, Q, Subquery

from shop.models import Customer, Order


def q_expression():
    return Order.objects.filter(Q(status="paid") | Q(total__gt=100))


def relation_traversal():
    return Order.objects.filter(customer__country="US")


def annotation():
    return Order.objects.values("customer_id").annotate(orders=Count("id"))


def expression_filter():
    return Order.objects.filter(total__gt=F("subtotal"))


def subquery_filter():
    return Customer.objects.filter(
        id__in=Subquery(Order.objects.filter(status="paid").values("customer_id"))
    )


def distinct_on_fields():
    return Order.objects.filter(status="paid").distinct("customer_id")


def random_ordering():
    return Order.objects.filter(status="paid").order_by("?")
