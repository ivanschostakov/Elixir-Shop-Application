from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.integrations.amocrm.client import AsyncAmoCRM


EMAIL = "buyer@example.com"
PHONE = "+79000000001"


def contact(contact_id, phone, *, extra_phone=None):
    fields = []
    if extra_phone:
        fields.append({"field_name": "Номер телефона", "values": [{"value": extra_phone}]})
    fields.extend([
        {"field_code": "PHONE", "values": [{"value": phone}]},
        {"field_code": "EMAIL", "values": [{"value": EMAIL}]},
    ])
    return {"id": contact_id, "custom_fields_values": fields}


def client_with_contacts(*contacts):
    client = AsyncAmoCRM()
    client.search_contacts = AsyncMock(return_value=list(contacts))
    client.create_contact = AsyncMock()
    client.update_contact = AsyncMock()
    return client


@pytest.mark.anyio
@pytest.mark.parametrize("stored", ["79000000001", "9000000001", "8 (900) 000-00-01"])
async def test_matching_phone_formats_reuse_checkout_contact(stored):
    existing = contact(91, stored)
    client = client_with_contacts(existing)

    result = await client.find_or_create_contact(lead_name="Buyer", phone=PHONE, email=EMAIL)

    assert result == existing
    client.create_contact.assert_not_awaited()
    client.update_contact.assert_not_awaited()


@pytest.mark.anyio
async def test_standard_phone_takes_priority_over_a_custom_phone_field():
    existing = contact(91, PHONE, extra_phone="+79000000002")
    client = client_with_contacts(existing)

    result = await client.find_or_create_contact(lead_name="Buyer", phone=PHONE, email=EMAIL)

    assert result == existing
    client.create_contact.assert_not_awaited()
    client.update_contact.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("contacts", [
    [contact(91, "+79000000002", extra_phone=PHONE)],
    [contact(91, "+19000000001")],
    [contact(91, PHONE), contact(92, "9000000001")],
])
async def test_conflicting_and_duplicate_contacts_still_require_review(contacts):
    client = client_with_contacts(*contacts)

    with pytest.raises(HTTPException) as error:
        await client.find_or_create_contact(lead_name="Buyer", phone=PHONE, email=EMAIL)

    assert error.value.status_code == 409
    client.create_contact.assert_not_awaited()
    client.update_contact.assert_not_awaited()
