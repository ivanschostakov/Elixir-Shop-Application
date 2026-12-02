import asyncio
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

from src.integrations.moysklad import order_sync
from src.integrations.moysklad.client import MoySkladClient
from src.integrations.moysklad.order_sync.attributes import _moysklad_attr_values


def test_order_export_reports_only_the_applied_welcome_discount_in_rubles():
    snapshot = {"benefits": {"applications": [
        {"source_kind": "app_referral", "discount_amount": "200.00"},
        {"source_kind": "app_welcome", "discount_amount": "750.25"},
        {"source_kind": "moysklad_settlement", "discount_amount": "500.00"},
    ]}}
    order = SimpleNamespace(checkout_snapshot=snapshot, delivery_total=Decimal("0"))
    client = MoySkladClient()
    field_id = "24db8361-ee8e-11f1-0a80-0c5700052815"

    def welcome_attributes():
        attributes = client.build_customerorder_attributes(values=_moysklad_attr_values(order))
        return [row for row in attributes if row["meta"]["href"].endswith(field_id)]

    assert [row["value"] for row in welcome_attributes()] == [750.25]
    snapshot["benefits"]["applications"].pop(1)
    assert welcome_attributes() == []


class _MoySkladClientStub:
    async def find_country_by_name_or_code(self, *values: str):
        normalized = {value.strip().upper() for value in values if value and value.strip()}
        if "RU" in normalized or "РОССИЯ" in normalized:
            return {
                "id": "b6f25f13-e3df-46a8-b4d5-64c10e955f4d",
                "meta": {
                    "href": "https://api.moysklad.ru/api/remap/1.2/entity/country/b6f25f13-e3df-46a8-b4d5-64c10e955f4d",
                    "type": "country",
                    "mediaType": "application/json",
                },
            }
        return None

    async def find_region_by_name(self, name: str, *, country_id: UUID | None = None):
        normalized = (name or "").strip().lower()
        if normalized in {"москва", "г. москва"}:
            return {
                "id": "f9358e5f-f82f-482e-b204-6089f290f9c9",
                "meta": {
                    "href": "https://api.moysklad.ru/api/remap/1.2/entity/region/f9358e5f-f82f-482e-b204-6089f290f9c9",
                    "type": "region",
                    "mediaType": "application/json",
                },
            }
        return None


def test_shipment_address_full_includes_structured_fields_and_refs():
    order = SimpleNamespace(
        selected_delivery_payload={
            "address": {
                "full_address": "123557, Россия, Москва, пер. Большой Тишинский, 26, корп. 15-16, кв. 88",
                "city": "Москва",
                "postal_code": "123557",
                "country_code": "RU",
                "street": "пер. Большой Тишинский",
                "house": "26, корп. 15-16",
                "apartment": "88",
                "region": "Москва",
                "details": "Подъезд 2",
            }
        },
        delivery_address=SimpleNamespace(
            city="Москва",
            postal_code="123557",
            details="Подъезд 2",
            country_code="RU",
        ),
        delivery_string=None,
    )

    result = asyncio.run(order_sync._shipment_address_full(order, moysklad_client=_MoySkladClientStub()))

    assert result is not None
    assert result["city"] == "Москва"
    assert result["postalCode"] == "123557"
    assert result["street"] == "пер. Большой Тишинский"
    assert result["house"] == "26, корп. 15-16"
    assert result["apartment"] == "88"
    assert result["comment"] == "Подъезд 2"
    assert result["country"]["meta"]["type"] == "country"
    assert result["region"]["meta"]["type"] == "region"
    assert "addInfo" not in result


def test_shipment_address_full_extracts_house_and_apartment_from_full_address():
    order = SimpleNamespace(
        selected_delivery_payload={
            "address": {
                "full_address": "123557, Россия, Москва, Москва, пер. Большой Тишинский, 26, корп. 15-16, кв. 88",
                "city": "Москва",
                "postal_code": "123557",
                "country_code": "RU",
            }
        },
        delivery_address=SimpleNamespace(
            city="Москва",
            postal_code="123557",
            details=None,
            country_code="RU",
        ),
        delivery_string=None,
    )

    result = asyncio.run(order_sync._shipment_address_full(order, moysklad_client=_MoySkladClientStub()))

    assert result is not None
    assert result["street"] == "пер. Большой Тишинский"
    assert result["house"] == "26, корп. 15-16"
    assert result["apartment"] == "88"
    assert "addInfo" not in result


def test_shipment_address_full_keeps_add_info_as_fallback_when_no_structured_location():
    order = SimpleNamespace(
        selected_delivery_payload={
            "address": {
                "full_address": "Пункт выдачи CDEK MSK-777, код 1035",
                "country_code": "RU",
            }
        },
        delivery_address=SimpleNamespace(
            city=None,
            postal_code=None,
            details=None,
            country_code="RU",
        ),
        delivery_string=None,
    )

    result = asyncio.run(order_sync._shipment_address_full(order, moysklad_client=_MoySkladClientStub()))

    assert result is not None
    assert result["addInfo"] == "Пункт выдачи CDEK MSK-777, код 1035"


def test_organization_id_is_rejected_when_it_points_to_another_legal_entity(monkeypatch):
    wrong_id = UUID("11111111-1111-4111-8111-111111111111")
    correct_id = UUID("22222222-2222-4222-8222-222222222222")

    class Client:
        async def get_organization(self, organization_id):
            assert organization_id == wrong_id
            return {"id": str(wrong_id), "name": "ИП Хоменко"}

        async def find_organization_by_name(self, name):
            assert name == "ИП Хакимов"
            return {"id": str(correct_id), "name": name}

    monkeypatch.setattr('src.integrations.moysklad.order_sync.organization.MOY_SKLAD_ORGANIZATION_ID', str(wrong_id))
    monkeypatch.setattr('src.integrations.moysklad.order_sync.organization.MOY_SKLAD_ORGANIZATION_NAME', "ИП Хакимов")

    assert asyncio.run(order_sync._resolve_organization_id(Client())) == correct_id
