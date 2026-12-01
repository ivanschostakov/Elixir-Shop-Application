from uuid import UUID

import pytest
from sqlalchemy import create_engine, select, text

from src.app.services.admin.order_search import order_search_clause
from src.database.models import Order, User


MS_ORDER_ID = UUID("a46afe24-ed8a-11f1-0a80-0d82002ded56")
MS_INVOICE_ID = UUID("3fda6ed1-403e-4a45-8f60-a5fcaf8c4779")


@pytest.fixture
def orders_database():
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, phone_number TEXT, name TEXT, surname TEXT)")
        db.exec_driver_sql("CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER, order_code TEXT, "
                           "payment_invoice_id TEXT, moysklad_customerorder_number TEXT, "
                           "moysklad_customerorder_id TEXT, moysklad_invoiceout_id TEXT)")
        db.execute(text("INSERT INTO users VALUES (1, 'customer@example.test', '+79001112233', 'Test', 'Customer')"))
        db.execute(
            text("INSERT INTO orders VALUES (1,1,'EP-CENFWFG5','bank-42','01-P58DS21',:ms_order,:ms_invoice), "
                 "(2,1,'EP-UNRELATED',NULL,NULL,NULL,NULL)"),
            {"ms_order": MS_ORDER_ID.hex, "ms_invoice": MS_INVOICE_ID.hex},
        )
        yield db
    engine.dispose()


@pytest.mark.parametrize("value", [
    "01-P58DS21", "p58ds21", " № 01-P58DS21 ", "#01-P58DS21", "EP-CENFWFG5",
    "bank-42", str(MS_ORDER_ID).upper(), str(MS_INVOICE_ID),
])
def test_order_identifiers_work_without_a_customer_join(orders_database, value):
    query = select(Order.id).where(order_search_clause(value))
    assert orders_database.scalars(query).all() == [1]


@pytest.mark.parametrize("value", ["%", "_", "01-DOES-NOT-EXIST"])
def test_no_match_for_wildcards_or_unknown_codes(orders_database, value):
    query = select(Order.id).where(order_search_clause(value))
    assert orders_database.scalars(query).all() == []


def test_order_list_and_export_can_still_filter_by_customer(orders_database):
    query = select(Order.id).join(User).where(order_search_clause("customer@example.test", include_customer=True))
    assert orders_database.scalars(query).all() == [1, 2]
    assert order_search_clause("  ") is None
