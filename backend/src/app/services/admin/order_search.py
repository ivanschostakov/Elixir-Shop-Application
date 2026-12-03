from sqlalchemy import or_

from src.database.models import Order, User
from src.normalize import coerce_uuid


def order_payment_status_clause(payment_status: str):
    if payment_status == "failed":
        return Order.payment_status.in_(("error", "canceled", "refunded"))
    return Order.payment_status == payment_status


def order_search_clause(query: str | None, *, include_customer: bool = False):
    value = (query or "").strip()
    number = value.lstrip("#№").strip()
    if not number:
        return None
    clauses = [
        Order.order_code.icontains(number, autoescape=True),
        Order.moysklad_customerorder_number.icontains(number, autoescape=True),
        Order.payment_invoice_id.icontains(value, autoescape=True),
    ]
    if document_id := coerce_uuid(number):
        clauses.extend((Order.moysklad_customerorder_id == document_id, Order.moysklad_invoiceout_id == document_id))
    if include_customer:
        clauses.extend(field.icontains(value, autoescape=True) for field in (
            User.email, User.phone_number, User.name, User.surname,
        ))
    return or_(*clauses)
