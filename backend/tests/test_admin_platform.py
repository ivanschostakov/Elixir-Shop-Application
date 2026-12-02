import asyncio
from datetime import datetime, timezone
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

import src.app.modules.auth.dependencies as auth_dependencies
import src.app.modules.admin.content as admin_content_module
import src.app.modules.products.router as products_router_module
import src.app.services.admin.analytics as admin_analytics
import src.app.services.admin.password_reset as admin_password_reset
import src.app.services.orders.payments as order_payments
from src.app.main import app
from src.app.modules.admin.orders import ALLOWED_TRANSITIONS
from src.app.modules.admin.campaigns import _normalize_utm, _rate
from src.app.modules.admin.integrations import REQUIRED_ADMIN_PERMISSIONS, REQUIRED_ADMIN_ROUTES
from src.app.modules.admin.overview import _catalog_product_path, global_search
from src.app.services.admin.analytics import analytics_csv, percent
from src.app.services.admin.jobs import get_worker_heartbeats, is_retryable_error, parse_job, record_worker_heartbeat, retry_delay_seconds
from src.app.services.admin.exports import _write_csv, _write_xlsx, normalize_export_payload
from src.app.services.admin.audiences import normalize_segment_filters
from src.app.services.admin.automation import default_order_automation_presets, normalize_order_rule_action, normalize_order_rule_conditions, preset_rule_name
from src.app.services.notifications.core import normalize_marketing_automation_settings
from src.app.services.support import SUPPORT_PUBLIC_AUTHOR_NAME, serialize_support_message
from src.app.modules.admin.schemas import AdminExportCreatePayload, CustomerDeletePayload
from src.app.services.admin.permissions import ALL_PERMISSIONS, BASE_ADMIN_PERMISSIONS, build_admin_context
from src.app.services.admin.invitations import admin_invitation_accept_url, generate_admin_invitation_token, hash_admin_invitation_token
import src.app.services.admin.invitations as admin_invitation_service
from src.app.services.admin.role_catalog import SYSTEM_ROLES
from src.app.services.admin.security import (
    create_admin_access_token,
    decode_admin_token,
    decrypt_totp_secret,
    encrypt_totp_secret,
    verify_totp,
)
from src.app.services.security import create_access_token
from src.database import get_db
from src.database.models import Admin, AdminIdentity, AdminSession, User


def test_totp_matches_rfc_vector_and_rejects_invalid_code():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert verify_totp(secret, "287082", timestamp=59, window=0)
    assert not verify_totp(secret, "287083", timestamp=59, window=0)
    assert not verify_totp(secret, "not-a-code", timestamp=59, window=0)


def test_admin_access_token_has_isolated_audience_and_type():
    token = create_admin_access_token(user_id=42, session_id=7)
    payload = decode_admin_token(token, expected_type="admin_access")
    assert payload is not None
    assert payload["aud"] == "admin"
    assert payload["sub"] == "42"
    assert payload["sid"] == "7"
    assert decode_admin_token(token, expected_type="admin_challenge") is None


def test_admin_identity_and_sessions_are_structurally_separate_from_customers():
    admin_identity_fk = next(iter(Admin.__table__.c.user_id.foreign_keys))
    admin_session_fk = next(iter(AdminSession.__table__.c.admin_user_id.foreign_keys))

    assert admin_identity_fk.target_fullname == "admin_identities.id"
    assert admin_session_fk.target_fullname == "admin_identities.id"
    assert "admin" not in User.__mapper__.relationships
    assert AdminIdentity.__table__.c.email.unique is None
    assert any(
        constraint.name == "uq_admin_identities_email"
        for constraint in AdminIdentity.__table__.constraints
    )


def test_totp_secret_encryption_round_trip():
    secret = "JBSWY3DPEHPK3PXP"
    encrypted = encrypt_totp_secret(secret)
    assert encrypted != secret
    assert decrypt_totp_secret(encrypted) == secret
    assert decrypt_totp_secret("invalid") is None


def test_order_transitions_are_explicit_and_terminal():
    assert "paid" in ALLOWED_TRANSITIONS["invoice_sent"]
    assert "delivered" in ALLOWED_TRANSITIONS["sent"]
    assert ALLOWED_TRANSITIONS["canceled"] == frozenset()


def test_admin_job_retry_policy_is_bounded_and_rejects_permanent_errors():
    assert [retry_delay_seconds(attempt) for attempt in (1, 2, 3, 10)] == [5, 10, 20, 300]
    assert is_retryable_error(RuntimeError("network unavailable"))
    assert is_retryable_error(HTTPException(status_code=502, detail="provider unavailable"))
    assert not is_retryable_error(HTTPException(status_code=409, detail="missing order data"))


def test_admin_job_payload_and_recovery_permission_are_explicit():
    assert parse_job('{"run_id":42}') == 42
    assert parse_job('{"run_id":0}') is None
    assert parse_job("invalid") is None
    assert "orders.recover" in ALL_PERMISSIONS
    assert "customers.delete" in ALL_PERMISSIONS
    assert "exports.read" in ALL_PERMISSIONS
    assert {"tasks.read", "tasks.manage", "segments.read", "segments.manage", "campaigns.read", "campaigns.manage", "campaigns.send"}.issubset(ALL_PERMISSIONS)
    assert {"automation.read", "automation.manage", "sla.read", "sla.manage", "alerts.read", "alerts.manage"}.issubset(ALL_PERMISSIONS)


def test_admin_role_catalog_is_complete_and_least_privilege():
    assert BASE_ADMIN_PERMISSIONS == {"support.read", "support.reply", "support.assign"}
    assert [role.code for role in SYSTEM_ROLES] == [
        "superadmin",
        "sales",
        "support",
        "content",
        "marketing",
        "logistics",
        "analyst",
    ]
    assert SYSTEM_ROLES[0].permissions == ("*",)
    known_permissions = set(ALL_PERMISSIONS)
    for role in SYSTEM_ROLES[1:]:
        assert set(role.permissions).issubset(known_permissions)
        assert {"support.read", "support.reply", "support.assign"}.issubset(role.permissions)
        assert "staff.manage" not in role.permissions
        assert "customers.delete" not in role.permissions
    analyst = next(role for role in SYSTEM_ROLES if role.code == "analyst")
    assert not any(
        permission.endswith((".manage", ".send", ".reply", ".assign", ".retry", ".recover", ".transition", ".moderate", ".merchandise"))
        for permission in analyst.permissions
        if permission not in {"support.reply", "support.assign"}
    )


def test_every_admin_context_receives_shared_support_access():
    role = SimpleNamespace(code="custom", permissions=[])
    admin = SimpleNamespace(
        user=SimpleNamespace(id=42),
        role_assignments=[SimpleNamespace(role=role)],
    )
    context = build_admin_context(admin=admin, session=SimpleNamespace(id=7))

    assert BASE_ADMIN_PERMISSIONS.issubset(context.permissions)


def test_support_reply_uses_brand_publicly_and_staff_name_internally():
    admin = SimpleNamespace(
        user=SimpleNamespace(name="Анна", surname="Оператор"),
        role_assignments=[
            SimpleNamespace(role=SimpleNamespace(name_ru="Поддержка", name_en="Support")),
        ],
    )
    message = SimpleNamespace(
        id=1,
        sender_type="admin",
        user=None,
        user_id=None,
        admin=admin,
        admin_user_id=42,
        body="Ответ",
        is_internal=False,
        delivered_at=None,
        read_at=None,
        attachments=[],
        created_at=None,
        updated_at=None,
    )

    customer_view = serialize_support_message(message, admin_view=False)
    admin_view = serialize_support_message(message, admin_view=True)

    assert customer_view["author_name"] == SUPPORT_PUBLIC_AUTHOR_NAME
    assert customer_view["author_role"] is None
    assert customer_view["author_user_id"] is None
    assert admin_view["author_name"] == "Анна Оператор"
    assert admin_view["author_user_id"] == 42


def test_admin_invitation_tokens_are_not_embedded_in_api_paths():
    token = generate_admin_invitation_token()
    token_hash = hash_admin_invitation_token(token)
    assert len(token) >= 32
    assert len(token_hash) == 64
    assert token not in token_hash


def test_analytics_period_includes_complete_calendar_days(monkeypatch):
    now = datetime(2026, 7, 27, 15, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(admin_analytics, "ufa_now", lambda: now)

    start, end = admin_analytics.analytics_period(30)

    assert start == datetime(2026, 6, 28, 0, 0, tzinfo=timezone.utc)
    assert end == now


def test_app_open_trend_query_has_stable_postgresql_grouping_expressions():
    start = datetime(2026, 6, 28, tzinfo=timezone.utc)

    for granularity in ("daily", "monthly"):
        query = admin_analytics._app_open_trend_query(start=start, end=start, granularity=granularity)
        compiled = query.compile(dialect=postgresql.dialect())
        sql = str(compiled)

        assert "'Asia/Yekaterinburg'" in sql
        assert not any("timezone" in key or "date_trunc" in key for key in compiled.params)
        if granularity == "monthly":
            assert sql.count("date_trunc('month'") == 3


def test_admin_password_reset_helpers_keep_token_out_of_storage(monkeypatch):
    token = admin_password_reset.generate_admin_password_reset_token()
    digest = admin_password_reset.hash_admin_password_reset_token(token)
    monkeypatch.setattr(
        admin_password_reset,
        "ADMIN_PUBLIC_HOST",
        "admin.example.test/",
    )

    assert len(token) >= 32
    assert len(digest) == 64
    assert token not in digest
    assert admin_password_reset.admin_password_reset_url(token) == (
        f"https://admin.example.test/reset-password#token={token}"
    )
    url = admin_invitation_accept_url(token)
    assert f"#token={token}" in url
    assert "?token=" not in url


@pytest.mark.anyio
async def test_admin_invitation_email_uses_configured_smtp_and_role_names(monkeypatch: pytest.MonkeyPatch):
    delivered: dict[str, object] = {}

    async def fake_send(message, **kwargs):
        delivered["message"] = message
        delivered["kwargs"] = kwargs

    monkeypatch.setattr(admin_invitation_service, "SMTP_USER", "admin@example.com")
    monkeypatch.setattr(admin_invitation_service, "SMTP_PASSWORD", "secret")
    monkeypatch.setattr(admin_invitation_service, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(admin_invitation_service, "SMTP_PORT", 587)
    monkeypatch.setitem(sys.modules, "aiosmtplib", SimpleNamespace(send=fake_send))

    await admin_invitation_service.send_admin_invitation_email(
        to_email="employee@example.com",
        token="secure-token",
        inviter_name="Elixir Owner",
        role_codes=["support"],
        expires_at=datetime(2026, 7, 26, 12, tzinfo=timezone.utc),
    )

    message = delivered["message"]
    assert message["To"] == "employee@example.com"
    assert "Поддержка" in message.get_body(preferencelist=("plain",)).get_content()
    assert delivered["kwargs"]["hostname"] == "smtp.example.com"
    assert delivered["kwargs"]["start_tls"] is True


def test_customer_segment_filters_are_strict_and_allow_explicit_activity_scope():
    normalized = normalize_segment_filters({"min_orders": 2, "has_push_token": True})
    assert normalized["version"] == 2
    assert {"field": "order_count", "operator": "gte", "value": 2} in normalized["conditions"]
    assert {"field": "push_available", "operator": "eq", "value": True} in normalized["conditions"]
    assert all(item["field"] != "is_active" for item in normalized["conditions"])
    with pytest.raises((ValidationError, ValueError)):
        normalize_segment_filters({"unknown_filter": True})


def test_crm_and_campaign_routes_are_registered():
    paths = {route.path for route in app.routes}
    assert "/api/v1/admin/tasks" in paths
    assert "/api/v1/admin/segments/preview" in paths
    assert "/api/v1/admin/segments/{segment_id}/snapshot" in paths
    assert "/api/v1/admin/segments/{segment_id}/customers" in paths
    assert "/api/v1/admin/segments/{segment_id}/history" in paths
    assert "/api/v1/admin/campaign-templates" in paths
    assert "/api/v1/admin/campaigns/preview" in paths
    assert "/api/v1/admin/campaigns/{campaign_id}/launch" in paths
    assert "/api/v1/admin/campaigns/{campaign_id}/metrics" in paths
    assert "/api/v1/admin/campaigns/{campaign_id}/recipients" in paths
    assert "/api/v1/admin/automations/{automation_id}" in paths
    assert "/api/v1/admin/referrals/summary" in paths
    assert "/api/v1/admin/order-automation-rules/{rule_id}/run" in paths
    assert "/api/v1/admin/order-automation-rules/presets" in paths
    assert "/api/v1/admin/order-automation-rules/{rule_id}/preview" in paths
    assert "/api/v1/admin/sla-summary" in paths
    assert "/api/v1/admin/alerts/{alert_id}/resolve" in paths
    assert "/api/v1/admin/dashboard/preferences" in paths
    assert "/api/v1/admin/integrations/production-readiness" in paths
    assert "/api/v1/admin/analytics" in paths
    assert "/api/v1/admin/analytics/{section}.csv" in paths
    assert "/api/v1/admin/staff/invitations" in paths
    assert "/api/v1/admin/staff/invitations/{invitation_id}/resend" in paths
    assert "/api/v1/admin/staff/invitations/{invitation_id}/revoke" in paths
    assert "/api/v1/admin/auth/invitations/preview" in paths
    assert "/api/v1/admin/auth/invitations/accept" in paths
    assert any(
        route.path == "/api/v1/admin/customers/{customer_id}" and "DELETE" in (route.methods or set())
        for route in app.routes
    )
    assert any(
        route.path == "/api/v1/admin/staff/{user_id}" and "DELETE" in (route.methods or set())
        for route in app.routes
    )
    assert not (REQUIRED_ADMIN_ROUTES - paths)
    assert REQUIRED_ADMIN_PERMISSIONS.issubset(ALL_PERMISSIONS)


def test_global_search_product_path_targets_existing_catalog_page():
    product = SimpleNamespace(sku="SKU 10 & 20")

    assert _catalog_product_path(product) == "/catalog/products?q=SKU+10+%26+20"


def test_global_search_shows_moysklad_order_number_and_labels_system_code():
    rows = [
        SimpleNamespace(id=22, order_code="EP-EXAMPLE", moysklad_customerorder_number="01-P58DS8",
                        status="Создан", grand_total="25.00", currency="RUB"),
        SimpleNamespace(id=23, order_code="EP-PENDING", moysklad_customerorder_number=None,
                        status="Оформляется", grand_total="15.00", currency="RUB"),
    ]
    order_result, empty_result = MagicMock(), MagicMock()
    order_result.scalars.return_value.all.return_value = rows
    empty_result.scalars.return_value.all.return_value = []
    db = SimpleNamespace(execute=AsyncMock(side_effect=[order_result, empty_result, empty_result]))
    result = asyncio.run(global_search(q="EP", db=db, _=None))

    assert [item.title for item in result.items] == ["Заказ 01-P58DS8", "Заказ"]
    assert result.items[0].subtitle.startswith("Системный код: EP-EXAMPLE")
    assert result.items[1].subtitle.startswith("Системный код: EP-PENDING")


def test_customer_hard_delete_requires_explicit_confirmation():
    now = datetime.now(timezone.utc)
    payload = CustomerDeletePayload(confirmation="DELETE", expected_updated_at=now)
    assert payload.confirmation == "DELETE"
    with pytest.raises(ValidationError):
        CustomerDeletePayload(confirmation="delete", expected_updated_at=now)


def test_order_automation_rule_payloads_are_strict_and_safe():
    conditions = normalize_order_rule_conditions({
        "status_codes": ["paid", "packaged"],
        "payment_statuses": [" paid ", "paid"],
        "min_age_minutes": 30,
        "missing_delivery": True,
    })
    assert conditions["status_codes"] == ["paid", "packaged"]
    assert conditions["payment_statuses"] == ["paid"]
    assert conditions["min_age_minutes"] == 30
    with pytest.raises(ValidationError):
        normalize_order_rule_conditions({"min_age_minutes": 1, "unknown": True})
    action = normalize_order_rule_action({"kind": "push_customer", "title": "Order", "body": "Ready", "deep_link": "/orders"})
    assert action["deep_link"] == "/orders"
    with pytest.raises(ValidationError):
        normalize_order_rule_action({"kind": "push_customer", "title": "Order", "body": "Ready", "deep_link": "https://example.com"})


def test_order_automation_presets_are_disabled_task_templates():
    presets = default_order_automation_presets(assignee_user_id=7)
    assert len(presets) >= 4
    assert len({preset["code"] for preset in presets}) == len(presets)
    for preset in presets:
        assert preset_rule_name(preset).startswith("[Preset] ")
        assert preset["action_json"]["kind"] == "create_task"
        assert preset["action_json"]["assignee_user_id"] == 7
        assert normalize_order_rule_conditions(preset["conditions_json"])
        assert normalize_order_rule_action(preset["action_json"])


def test_trigger_campaign_settings_keep_defaults_and_validate_intervals():
    defaults = normalize_marketing_automation_settings("abandoned_cart", {})
    assert defaults["after_hours"] == 24
    assert defaults["cooldown_hours"] == 24
    custom = normalize_marketing_automation_settings("review_reminder", {"after_days": 14})
    assert custom["after_days"] == 14
    assert custom["title"] == "Оставьте отзыв — получите бонусы"
    with pytest.raises(ValidationError):
        normalize_marketing_automation_settings("review_reminder", {"after_days": 0})


def test_campaign_marketing_payload_helpers_are_strict():
    assert _normalize_utm({"SOURCE": " admin ", "campaign": " summer "}) == {"source": "admin", "campaign": "summer"}
    assert str(_rate(1, 4)) == "25.00"
    with pytest.raises(HTTPException):
        _normalize_utm({"redirect": "https://example.com"})


def test_admin_analytics_helpers_escape_csv_and_calculate_percent():
    assert str(percent(1, 3)) == "33.33"
    assert str(percent(1, 0)) == "0.00"
    snapshot = {"sales": {"trend": [{"date": "2026-07-23", "revenue": "=100", "orders": 2}]}}
    csv_payload = analytics_csv("sales", snapshot).decode("utf-8-sig")
    assert "'=100" in csv_payload

    customer_snapshot = {
        "customers": {
            "auth_daily": [{"date": "2026-07-27", "registrations": 1, "logins": 2}],
            "app_opens": {
                "daily": [{"period": "2026-07-27", "opens": 12, "customers": 5}],
            },
        },
    }
    customer_csv = analytics_csv("customers", customer_snapshot).decode("utf-8-sig")
    assert "period,opens,unique_customers" in customer_csv
    assert "2026-07-27,12,5,1,2" in customer_csv

    product_snapshot = {
        "products": {
            "top_products": [{
                "product_id": 7,
                "name": "GHK-CU",
                "sku": "GHK-CU",
                "quantity": 9,
                "revenue": "18000.00",
                "orders": 6,
                "customers": 5,
                "views": 40,
                "viewers": 20,
                "conversion_rate": "25.00",
                "stock": 14,
            }],
        },
    }
    product_csv = analytics_csv("products", product_snapshot).decode("utf-8-sig")
    assert "conversion_rate" in product_csv
    assert "GHK-CU" in product_csv


def test_admin_export_payload_rejects_unknown_columns_and_filters():
    base = {
        "resource": "orders",
        "format": "csv",
        "columns": ["order_code", "status"],
        "filters": {"status_code": "paid"},
        "selected_ids": [4, 4, 9],
        "locale": "ru",
        "idempotency_key": "export-test-1",
    }
    normalized = normalize_export_payload(AdminExportCreatePayload.model_validate(base))
    assert normalized["selected_ids"] == [4, 9]

    with pytest.raises(ValueError, match="Unsupported export columns"):
        normalize_export_payload(AdminExportCreatePayload.model_validate({**base, "columns": ["password"]}))
    with pytest.raises(ValueError, match="Unsupported export filters"):
        normalize_export_payload(AdminExportCreatePayload.model_validate({**base, "filters": {"admin": True}}))


def test_admin_exports_escape_formulas_and_create_valid_xlsx(tmp_path):
    csv_path = tmp_path / "orders.csv"
    _write_csv(csv_path, ["Order"], [["=1+1"], [" safe"]])
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    assert "'=1+1" in csv_text

    xlsx_path = tmp_path / "orders.xlsx"
    _write_xlsx(xlsx_path, ["Order", "Total"], [["A-1", 1250]])
    with ZipFile(xlsx_path) as workbook:
        assert "xl/workbook.xml" in workbook.namelist()
        sheet = workbook.read("xl/worksheets/sheet1.xml").decode()
    assert "A-1" in sheet
    assert "1250" in sheet


def test_admin_worker_supports_cold_import():
    environment = os.environ.copy()
    result = subprocess.run(
        [sys.executable, "-c", "import src.workers.admin_jobs"],
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    automation_result = subprocess.run(
        [sys.executable, "-c", "import src.workers.admin_automation"],
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert automation_result.returncode == 0, automation_result.stderr
    assert callable(record_worker_heartbeat)
    assert callable(get_worker_heartbeats)


@pytest.mark.anyio
async def test_admin_payment_recheck_uses_provider_result(monkeypatch: pytest.MonkeyPatch):
    order = SimpleNamespace(
        id=17,
        is_paid=False,
        payment_status="pending",
        payment_method="sbp",
        payment_invoice_id="invoice-17",
        order_number="EP-TEST17",
        grand_total="150.00",
    )

    class FakeIntellectMoney:
        shop_id = "test-shop"

        async def get_purchase_info(self, *, invoice_id: str):
            assert invoice_id == "invoice-17"
            return {"Result": {"Eshop": {"EshopId": "test-shop"}, "Invoice": {
                "InvoiceId": "invoice-17", "OrderId": "EP-TEST17",
                "InvoicePayerAmount": {"Amount": "150.00", "Currency": "RUB"},
            }}}

        async def get_bank_card_payment_state(self, *, invoice_id: str):
            assert invoice_id == "invoice-17"
            return {"Result": {"PaymentStatus": 5}}

        @staticmethod
        def parse_payment_state(payload):
            return {"payment_step": "OK", "qr_url": None, "qr_image": None}

    async def fake_reconcile(session, current_order=None, **kwargs):
        current_order = current_order or kwargs.pop("order")
        assert current_order is order
        assert kwargs["payment_status_code"] == 5
        current_order.payment_status = "paid"
        current_order.is_paid = True
        return current_order

    monkeypatch.setattr(order_payments, "intellectmoney", FakeIntellectMoney())
    monkeypatch.setattr(order_payments, "reconcile_sbp_payment", fake_reconcile)
    result = await order_payments.recheck_payment_status_for_admin(object(), order=order)
    assert result["previous_payment_status"] == "pending"
    assert result["payment_status"] == "paid"
    assert result["is_paid"] is True


def test_admin_endpoint_requires_admin_bearer_token(client: TestClient):
    response = client.get("/api/v1/admin/dashboard")
    assert response.status_code == 401


@pytest.mark.anyio
async def test_mobile_access_token_cannot_use_admin_session(monkeypatch: pytest.MonkeyPatch):
    async def fake_get_session(*args, **kwargs):
        return SimpleNamespace(
            id=7,
            user_id=42,
            purpose="admin",
            revoked_at=None,
            expires_at=datetime(2100, 1, 1, tzinfo=timezone.utc),
        )

    monkeypatch.setattr(auth_dependencies, "get_user_session_by_id", fake_get_session)
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer",
        credentials=create_access_token(user_id=42, session_id=7),
    )
    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(credentials=credentials, db=object())
    assert error.value.status_code == 401


def test_guest_can_submit_review_for_moderation(monkeypatch: pytest.MonkeyPatch):
    now = datetime.now(timezone.utc)
    delivered_review_ids: list[int] = []

    class FakeDb:
        async def scalar(self, statement):
            return 91

        async def commit(self):
            return None

        async def rollback(self):
            return None

    async def fake_get_db():
        yield FakeDb()

    async def fake_get_product_by_id(*args, **kwargs):
        return object()

    async def fake_create_product_review(*args, user_id, product_id, data, **kwargs):
        assert user_id is None
        assert product_id == 91
        assert data.guest_name == "Гость"
        return type("CreatedReview", (), {"id": 501})()

    async def fake_get_review_by_id(*args, **kwargs):
        return object()

    async def fake_rate_limit(*args, **kwargs):
        return None

    async def fake_bump_review_cache_namespaces():
        return None

    async def fake_push_review_to_website_safely(*args, review_id, **kwargs):
        delivered_review_ids.append(review_id)
        return True

    async def fake_analyze_review_submission(*args, **kwargs):
        return {
            "submitter_ip": "127.0.0.1",
            "duplicate_group_key": "guest-review-key",
            "spam_score": 0,
            "profanity_flag": False,
            "duplicate_flag": False,
            "suspicious_ip_flag": False,
            "moderation_flags": {},
        }

    def fake_serialize_review(*args, **kwargs):
        return {
            "id": 501,
            "author_username": "Гость",
            "product_id": 91,
            "value": 5,
            "text": "Отличный товар",
            "answer": None,
            "attachments": [],
            "likes": 0,
            "dislikes": 0,
            "moderated": False,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }

    app.dependency_overrides[get_db] = fake_get_db
    monkeypatch.setattr(products_router_module, "get_product_by_id", fake_get_product_by_id)
    monkeypatch.setattr(products_router_module, "create_product_review", fake_create_product_review)
    monkeypatch.setattr(products_router_module, "get_review_by_id", fake_get_review_by_id)
    monkeypatch.setattr(products_router_module, "enforce_rate_limit", fake_rate_limit)
    monkeypatch.setattr(products_router_module, "analyze_review_submission", fake_analyze_review_submission)
    monkeypatch.setattr(products_router_module, "_bump_review_cache_namespaces", fake_bump_review_cache_namespaces)
    monkeypatch.setattr(products_router_module, "push_review_to_website_safely", fake_push_review_to_website_safely)
    monkeypatch.setattr(products_router_module, "serialize_review", fake_serialize_review)

    try:
        with TestClient(app) as test_client:
            response = test_client.post(
                "/api/v1/products/91/reviews",
                data={"value": "5", "text": "Отличный товар"},
            )
        assert response.status_code == 201, response.text
        assert response.json()["moderated"] is False
        assert delivered_review_ids == [501]
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_crm_review_moderation_is_read_only():
    with pytest.raises(HTTPException) as error:
        admin_content_module._raise_bitrix_review_moderation_authority()
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "bitrix_review_moderation_authority"
    assert "Bitrix" in error.value.detail["message_ru"]
    assert "Bitrix" in error.value.detail["message_en"]
