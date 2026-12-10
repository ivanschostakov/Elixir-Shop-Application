import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.app.modules.admin.schemas.core.integrations import IntegrationRunRead
from src.app.services.admin import jobs
from src.database.models import IntegrationRun, Order


@pytest.mark.parametrize(("status", "counters", "expected"), [
    ("success", {"skipped": "manager_owns_collection"}, "skipped"),
    ("success", {"skipped": True}, "skipped"),
    ("success", {"skipped": 3}, "success"),
    ("success", {"customerorder": {"id": "existing-order"}}, "success"),
    ("retrying", {"skipped": "identity_review"}, "retrying"),
    ("error", {"skipped": "identity_review"}, "error"),
])
def test_admin_run_status_reports_outcome_without_changing_the_worker_state(status, counters, expected):
    run = IntegrationRun(id=1, provider="moysklad", operation="moysklad_order_sync", status=status,
        counters_json=counters, attempts=1, max_attempts=3, started_at=datetime.now(timezone.utc))
    assert IntegrationRunRead.model_validate(run).model_dump()["status"] == expected
    assert run.status == status


@pytest.mark.parametrize(("canceled", "expected"), [(True, "closed"), (False, "identity_review")])
def test_order_export_records_blocking_reason_without_sending_a_request(monkeypatch, canceled, expected):
    order = Order(id=1, is_canceled=canceled, payment_status="canceled" if canceled else "draft",
        checkout_snapshot={"counterparty_order_review": True})
    monkeypatch.setattr(jobs, "SessionLocal", MagicMock())
    monkeypatch.setattr(jobs, "get_order_by_id", AsyncMock(return_value=order))
    send = AsyncMock()
    monkeypatch.setattr(jobs, "sync_order_to_moysklad", send)

    assert asyncio.run(jobs._run_order_operation("moysklad_order_sync", "1")) == {"skipped": expected}
    send.assert_not_awaited()
