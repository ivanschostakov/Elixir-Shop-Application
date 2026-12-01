from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.app.services import delivery_quotes


def _request_quote(cdek, *, mode="pickup", variant_ids=(1,)):
    return delivery_quotes.calculate_authoritative_cdek_quote(
        SimpleNamespace(scalars=AsyncMock(return_value=variant_ids)),
        items=[{"variant_id": 1, "quantity": 3}], cdek=cdek,
        address={"provider": "CDEK", "mode": mode, "provider_reference": "TEST", "country_code": "RU",
                 "latitude": 55, "longitude": 37},
    )


@pytest.mark.anyio
@pytest.mark.parametrize("failure, expected_status", [
    (httpx.ReadTimeout("internal upstream details"), 503),
    (ValueError("internal upstream details"), 503),
    (HTTPException(502, "internal upstream details"), 503),
    (HTTPException(422, "Пункт выдачи не найден"), 422),
])
async def test_pickup_lookup_errors_preserve_address_errors_and_treat_outages_as_retryable(monkeypatch, failure, expected_status):
    direct_quote = AsyncMock()
    monkeypatch.setattr(delivery_quotes, "quote_cdek_tariff", direct_quote)
    cdek = SimpleNamespace(get_delivery_point_city_code=AsyncMock(side_effect=failure))
    with pytest.raises(HTTPException) as caught:
        await _request_quote(cdek)
    assert caught.value.status_code == expected_status
    assert "internal upstream details" not in caught.value.detail
    cdek.get_delivery_point_city_code.assert_awaited_once_with("TEST", country_code="RU")
    direct_quote.assert_not_awaited()


@pytest.mark.anyio
async def test_pickup_city_is_resolved_from_the_exact_point(monkeypatch):
    quote = {"delivery_sum": 423.55, "tariff_code": 136}
    direct_quote = AsyncMock(return_value=quote)
    monkeypatch.setattr(delivery_quotes, "quote_cdek_tariff", direct_quote)
    cdek = SimpleNamespace(get_delivery_point_city_code=AsyncMock(return_value=274))
    assert await _request_quote(cdek, mode="office") == quote
    cdek.get_delivery_point_city_code.assert_awaited_once_with("TEST", country_code="RU")
    assert direct_quote.await_args.kwargs["destination_city_code"] == 274
    assert direct_quote.await_args.kwargs["package"] == {"weight": 357, "length": 25, "width": 18, "height": 7}


@pytest.mark.anyio
@pytest.mark.parametrize("mode, variant_ids, expected_status", [("door", (1,), 422), ("pickup", (), 409)])
async def test_disabled_method_or_missing_items_do_not_contact_cdek(monkeypatch, mode, variant_ids, expected_status):
    direct_quote = AsyncMock()
    monkeypatch.setattr(delivery_quotes, "quote_cdek_tariff", direct_quote)
    cdek = SimpleNamespace(get_delivery_point_city_code=AsyncMock())
    with pytest.raises(HTTPException) as caught:
        await _request_quote(cdek, mode=mode, variant_ids=variant_ids)
    assert caught.value.status_code == expected_status
    cdek.get_delivery_point_city_code.assert_not_awaited()
    direct_quote.assert_not_awaited()
