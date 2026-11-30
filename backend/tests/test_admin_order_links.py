from uuid import UUID

import pytest

from src.app.modules.admin import helpers
from src.database.models import Order


def test_order_links_use_configured_crm_and_provider_records(monkeypatch):
    monkeypatch.setattr(helpers, "AMOCRM_BASE_URL", "https://tenant.amocrm.ru/")
    order = Order(
        amocrm_lead_id=34940382,
        moysklad_customerorder_id=UUID("d83187c6-eb56-11f1-0a80-1629006807b5"),
        selected_delivery_service="CDEK",
        delivery_provider_ref="1234567890",
    )

    assert helpers._order_integration_links(order).model_dump() == {
        "amocrm": "https://tenant.amocrm.ru/leads/detail/34940382",
        "moysklad": "https://online.moysklad.ru/app/#customerorder/edit?id=d83187c6-eb56-11f1-0a80-1629006807b5",
        "delivery": "https://www.cdek.ru/ru/tracking/?order_id=1234567890",
    }


@pytest.mark.parametrize(("service", "reference"), [
    ("CDEK", None),
    ("CDEK", "d83187c6-eb56-11f1-0a80-1629006807b5"),
    ("CDEK", "cdek:EP-EXAMPLE"),
    ("YANDEX", "1234567890"),
])
def test_internal_and_missing_delivery_references_are_not_tracking_links(service, reference):
    order = Order(selected_delivery_service=service, delivery_provider_ref=reference)
    assert helpers._order_integration_links(order).model_dump() == {
        "amocrm": None, "moysklad": None, "delivery": None,
    }


@pytest.mark.parametrize("base_url", [
    "http://tenant.amocrm.ru",
    "https://tenant.amocrm.ru.example.com",
    "https://user:secret@tenant.amocrm.ru",
    "https://[invalid",
])
def test_invalid_crm_origins_do_not_become_links(monkeypatch, base_url):
    monkeypatch.setattr(helpers, "AMOCRM_BASE_URL", base_url)
    order = Order(amocrm_lead_id=1, selected_delivery_service="CDEK")
    assert helpers._order_integration_links(order).amocrm is None
