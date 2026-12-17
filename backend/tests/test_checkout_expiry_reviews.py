import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.app.services.admin import alerts
from src.app.services.orders import manual_review, sbp_retries
from src.database.models.orders.history import STATUS_LABELS_BY_CODE


@pytest.mark.parametrize("hold_minutes", [None, 4])
def test_legacy_sbp_uses_the_review_deadline_as_provider_expiry(monkeypatch, hold_minutes):
    before = datetime.now(timezone.utc)
    hold = before + timedelta(minutes=hold_minutes) if hold_minutes else None
    order = SimpleNamespace(checkout_snapshot={"stock_reservation": {"expires_at": hold.isoformat()}} if hold else {})
    handoff = AsyncMock()
    monkeypatch.setattr(sbp_retries, "_queue_handoff", handoff)

    expires_at, retry_supported = asyncio.run(sbp_retries.start(None, order, order_number="test-order"))

    assert not retry_supported and "attempt" not in sbp_retries.tracking(order)
    assert sbp_retries.provider_reference(order) == "test-order"
    handoff.assert_awaited_once_with(None, order, deadline=expires_at)
    if hold:
        assert expires_at == hold.replace(microsecond=0)
    else:
        assert before + timedelta(minutes=29, seconds=59) <= expires_at <= before + timedelta(minutes=30, seconds=1)


@pytest.mark.parametrize("external_export", [False, True])
def test_expired_identity_review_is_retired_only_for_an_unexported_order(monkeypatch, external_export):
    order = SimpleNamespace(id=18, checkout_snapshot={manual_review.IDENTITY: True, "stock_reservation": {
        "status": "released", "remote_export_attempted": external_export}}, is_paid=False,
        is_canceled=True, is_shipped=False, payment_status="canceled", payment_paid_at=None,
        payment_provider="manager", payment_invoice_id=None, moysklad_customerorder_id=None,
        moysklad_invoiceout_id=None, amocrm_lead_id=None, status="Ожидание ответа")
    resolve = AsyncMock()
    monkeypatch.setattr(alerts, "resolve_admin_alert", resolve)

    closed = asyncio.run(manual_review.finish_expired_identity_review(None, order))

    if external_export:
        assert not closed and manual_review.identity_review(order)
        resolve.assert_not_awaited()
    else:
        assert closed and not manual_review.identity_review(order)
        assert order.status == STATUS_LABELS_BY_CODE["canceled"][0]
        resolve.assert_awaited_once_with(None, fingerprint="order:identity-review:18")
