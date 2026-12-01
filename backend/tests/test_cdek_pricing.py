from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.integrations.delivery.cdek import pricing


PACKAGE = {"weight": 357, "length": 25, "width": 18, "height": 7}


def individual_tariff(total, *, period_max=5):
    return {
        "delivery_sum": "415.00", "total_sum": total, "period_min": 4,
        "period_max": period_max, "currency": "RUB", "weight_calc": 630,
    }


@pytest.mark.anyio
async def test_direct_pricing_uses_full_contract_price_and_selects_eligible_tariff(monkeypatch):
    async def fetch(method, path, *, json):
        if path == "/v2/calculator/tarifflist":
            return {"tariff_codes": [
                {"tariff_code": 368, "delivery_sum": 1},
                {"tariff_code": 234, "errors": [{"code": "unavailable"}]},
                {"tariff_code": 232, "delivery_sum": 400},
                {"tariff_code": 136, "delivery_sum": 415},
            ]}
        assert path == "/v2/calculator/tariff"
        return individual_tariff("352.96", period_max=6 if json["tariff_code"] == 232 else 5)

    request = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(pricing, "get_cdek_pricing_client", lambda: SimpleNamespace(_request=request))
    quote = await pricing.quote_cdek_tariff(
        destination_city_code=274, tariff_codes=(234, 232, 136), package=PACKAGE,
    )

    assert quote == {
        "tariff_code": 136, "delivery_sum": 423.55, "period_min": 4, "period_max": 5,
        "weight_calc": 357, "currency": "RUB",
    }
    body = {
        "type": 1, "currency": 1, "from_location": {"code": "256"}, "to_location": {"code": "274"},
        "packages": [PACKAGE],
    }
    request.assert_any_await("POST", "/v2/calculator/tarifflist", json=body)
    request.assert_any_await("POST", "/v2/calculator/tariff", json={**body, "tariff_code": 232})
    request.assert_any_await("POST", "/v2/calculator/tariff", json={**body, "tariff_code": 136})
    assert request.await_count == 3


@pytest.mark.anyio
@pytest.mark.parametrize("response, status", [
    ({"tariff_codes": [{"tariff_code": 368}, {"tariff_code": 136, "errors": [{"code": "unavailable"}]}]}, 422),
    ({"tariff_codes": [{"tariff_code": 136}]}, 503),
    ({"errors": [{"code": "temporarily_unavailable"}]}, 503),
    (httpx.ReadTimeout("private request details"), 503),
])
async def test_direct_pricing_never_substitutes_a_wrong_tariff(monkeypatch, response, status):
    request = AsyncMock(side_effect=response) if isinstance(response, Exception) else AsyncMock(return_value=response)
    monkeypatch.setattr(pricing, "get_cdek_pricing_client", lambda: SimpleNamespace(_request=request))
    with pytest.raises(HTTPException) as caught:
        await pricing.quote_cdek_tariff(destination_city_code=274, tariff_codes=(136,), package=PACKAGE)
    assert caught.value.status_code == status
    assert "private request details" not in caught.value.detail


@pytest.mark.anyio
async def test_shipping_account_is_never_used_when_pricing_contract_is_missing(monkeypatch):
    monkeypatch.setattr(pricing, "CDEK_PRICING_ACCOUNT", None)
    monkeypatch.setattr(pricing, "CDEK_PRICING_SECURE_PASSWORD", None)
    with pytest.raises(HTTPException, match="позже") as caught:
        await pricing.quote_cdek_tariff(destination_city_code=274, tariff_codes=(136,), package=PACKAGE)
    assert caught.value.status_code == 503
