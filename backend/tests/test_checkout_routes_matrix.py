"""Authenticated mobile API -> PostgreSQL worker -> fake accounting, CRM and payment providers."""
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import config
from src.app.services.admin import jobs
from src.app.services.orders import payment_attempt
from src.database.models import IntegrationRun, LoyaltyBonusCredit, Order, OrderBenefitApplication, User, Variant
from src.integrations.amocrm.constants import CF, STATUS_IDS, STATUS_WORDS
from src.integrations.moysklad.client.common import CUSTOMER_ORDER_ATTR_IDS
from test_checkout_routes_matrix_providers import Accounting, install_providers, readback_lines
from test_orders_api import _create_ready_draft, _get_order, registered_user, stub_amocrm, sync_engine, variant_factory

URL = "/api/v1/users/me/orders"
SPEND = Decimal("37.42")  # The robot displays 38; payment must use the exact kopecks.
# Catalog: 2 x 345 and 1 x 2790. Each pair is (exported %, payable line kopecks).
# The 1000 RUB welcome award leaves a different rounded percent on each product.
EXPECTED_LINES = {
    (False, False): (("0", 69000), ("0", 279000)),
    (True, False): (("10", 62100), ("10", 251100)),
    (False, True): (("28.73623188", 49172), ("28.73548387", 198828)),
    (True, True): (("38.73623188", 42272), ("38.73548387", 170928)),
}


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    url = sync_engine.url
    assert url.host in {"localhost", "127.0.0.1", "::1"} and (
        "test" in url.database.casefold() or url.database.startswith("shop_checkout_api_")), (
        "Use a dedicated loopback PostgreSQL test database")
    def unexpected(*args, **kwargs):
        pytest.fail("A provider attempted real HTTP in the checkout matrix")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unexpected)
    monkeypatch.setattr(payment_attempt, "_local_deadlines", OrderedDict())


@pytest.fixture
def advance_payment_wait(monkeypatch):
    # The worker's queue deadline and the payment cooldown use different clocks.
    # Use the real in-process backoff with a private clock for fast-forwarded retries.
    now = 0.0
    monkeypatch.setattr(payment_attempt, "get_cache_service", lambda: SimpleNamespace(client=None))
    monkeypatch.setattr(payment_attempt, "monotonic", lambda: now)

    def advance(order_id, method):
        nonlocal now
        deadline = payment_attempt._local_deadlines[f"ms:payment:wait:v1:{order_id}:{method}"]
        assert deadline > now
        now = deadline
    return advance


def job(order_id, prefix="app:complete-checkout:"):
    with Session(sync_engine) as db:
        return db.scalars(select(IntegrationRun).where(
            IntegrationRun.idempotency_key == f"{prefix}{order_id}")).one()


def run_now(client, run):
    # Advance the persisted queue deadline, not the worker decision or its output.
    with Session(sync_engine) as db:
        db.get(IntegrationRun, run.id).next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    client.portal.call(jobs.execute_integration_run, run.id)


def make_pre_deadline_sbp(order_id):
    # Historical in-flight SBP orders predate both the frozen deadline and its watchdog.
    with Session(sync_engine) as db:
        order = db.get(Order, order_id)
        run = db.scalars(select(IntegrationRun).where(
            IntegrationRun.idempotency_key == f"app:complete-checkout:{order_id}")).one()
        assert order.payment_method == "sbp" and run.status == "queued"
        order.checkout_snapshot = {k: v for k, v in order.checkout_snapshot.items() if k != "sbp_deadline_v1"}
        run.input_json = {k: v for k, v in run.input_json.items() if k != "sbp_deadline_v1"}
        watch = db.scalars(select(IntegrationRun).where(
            IntegrationRun.idempotency_key == f"app:sbp-deadline:{order_id}")).one()
        db.delete(watch)
        db.commit()


@pytest.fixture
def submit(client, registered_user, variant_factory, stub_amocrm, monkeypatch):
    providers = []
    def start(referral, spend, welcome, method, *, delayed=False, shared=False, legacy_manager=False, direct_balance=False):
        if legacy_manager:
            # Emulate the historical snapshot writer, before the outbox freezes its terms.
            from src.app.services.orders.creation import draft as draft_creation
            build_snapshot = draft_creation._build_checkout_snapshot

            def build_unmarked(*args, **kwargs):
                snapshot = build_snapshot(*args, **kwargs)
                snapshot.pop("manager_order_handoff", None)
                return snapshot

            assert method == "later"
            monkeypatch.setattr(draft_creation, "_build_checkout_snapshot", build_unmarked)
        direct = spend == 0 and not shared
        accounting = Accounting(referral, spend, robot_ready=not direct and not delayed and not direct_balance)
        remote = install_providers(monkeypatch, accounting)
        providers.append(remote.ms)
        monkeypatch.setattr(config, "MOY_SKLAD_APP_INVOICE_CHANNEL_ID", str(uuid4()) if direct else None)
        monkeypatch.setattr(config, "MOY_SKLAD_APP_BALANCE_CHANNEL_ID", str(uuid4()) if direct_balance else None)
        small = variant_factory(price=Decimal("345"))["variant_id"]
        large = variant_factory(price=Decimal("2790"))["variant_id"]
        small_ref, large_ref = uuid4(), uuid4()
        uid = registered_user["user_id"]
        with Session(sync_engine) as db:
            db.get(User, uid).moysklad_counterparty_id = accounting.buyer
            db.get(Variant, small).system_id = small_ref
            db.get(Variant, large).system_id = large_ref
            key = f"welcome:user:{uid}"
            credit = db.scalar(select(LoyaltyBonusCredit).where(LoyaltyBonusCredit.idempotency_key == key))
            now = datetime.now(timezone.utc)
            if welcome:
                if credit is None:
                    credit = LoyaltyBonusCredit(user_id=uid, idempotency_key=key, points=1000,
                                                earned_at=now, available_at=now)
                    db.add(credit)
                credit.source_kind, credit.status, credit.expires_at = "app_welcome", "local", now + timedelta(days=2)
            elif credit:
                credit.expires_at = now - timedelta(days=1)
            db.commit()

        headers = {**registered_user["headers"], "X-App-Platform": "android"}
        added = client.post("/api/v1/users/me/basket/items", headers=headers, json={"variant_id": large, "quantity": 1})
        assert added.status_code == 200, added.text
        draft = _create_ready_draft(client, headers, small)
        goods = Decimal("3132") if referral else Decimal("3480")
        promo = Decimal("1000") if welcome else Decimal("0")
        gross = goods - promo + Decimal("199")
        cash = gross - spend
        preview = client.post("/api/v1/users/me/benefits/check", headers=headers, json={"draft_id": draft["id"]})
        assert preview.status_code == 200, preview.text
        assert Decimal(preview.json()["cash_total"]) == cash
        body = {"draft_id": draft["id"], "payment_method": method, "automatic_checkout": True,
                "checkout_request_id": str(uuid4()), "expected_total_kopecks": int(cash * 100)}
        result = client.post(URL, json=body, headers=headers)
        assert result.status_code == 202, result.text
        oid = result.json()["id"]
        snapshot = result.json()["checkout_snapshot"]
        if method == "sbp" or legacy_manager:
            assert "manager_order_handoff" not in snapshot
        assert snapshot["ms_position_pricing_version"] == 2
        assert snapshot["benefits"]["reward_program"] == ("partner" if referral else "bonus")
        if direct:
            assert "settlement_payment" not in snapshot
            terms = snapshot["direct_zero_checkout"]
            assert terms["mode"] == "automatic" and terms["method"] == method
            assert Decimal(terms["spend_rubles"]) == 0 and Decimal(terms["cash_rubles"]) == cash
            assert terms["buyer_id"] == str(accounting.buyer)
        else:
            assert "direct_zero_checkout" not in snapshot
            assert snapshot["settlement_payment"]["mode"] == "automatic"
            assert Decimal(str(snapshot["settlement_payment"]["maximum_balance_rubles"])) == spend
            if direct_balance:
                assert Decimal(snapshot["direct_balance_checkout"]["cash_rubles"]) == cash
        assert not accounting.writes
        remote.create_lead.assert_not_awaited()
        remote.invoice.assert_not_awaited()
        return SimpleNamespace(oid=oid, uid=uid, body=body, headers=headers, accounting=accounting, remote=remote,
                               cash=cash, gross=gross, promo=promo, referral=referral, spend=spend, method=method,
                               small_ref=str(small_ref), large_ref=str(large_ref))
    yield start
    for ms in providers:
        client.portal.call(ms.aclose)


def assert_export_readback(c):
    remote = c.accounting.order_readback
    assert remote is not None, "worker never read back the expanded customer order"
    small, large = EXPECTED_LINES[c.referral, bool(c.promo)]
    expected = {
        ("variant", c.small_ref): (2, 34500, Decimal(small[0]), small[1]),
        ("variant", c.large_ref): (1, 279000, Decimal(large[0]), large[1]),
        ("service", str(c.accounting.delivery_service)): (1, 19900, Decimal("0"), 19900),
    }
    assert readback_lines(remote) == expected
    assert remote["sum"] == sum(v[3] for v in expected.values()) == c.gross * 100


def application_ids(c):
    with Session(sync_engine) as db:
        return set(db.scalars(select(OrderBenefitApplication.id).where(OrderBenefitApplication.order_id == c.oid)))


def assert_once(c):
    with Session(sync_engine) as db:
        assert db.scalars(select(Order.id).where(Order.user_id == c.uid)).all() == [c.oid]
        records = db.scalars(select(OrderBenefitApplication).where(OrderBenefitApplication.order_id == c.oid)).all()
        expected = {"moysklad_settlement": c.spend}
        if c.referral:
            expected["app_referral"] = Decimal("348")
        if c.promo:
            expected["app_welcome"] = c.promo
        assert Counter((r.source_kind, r.discount_amount) for r in records) == Counter(expected.items())
    c.remote.create_lead.assert_awaited_once()
    assert c.accounting.writes == {("POST", "/entity/customerorder"): 1}
    assert_export_readback(c)
    order = _get_order(c.oid)
    assert order.grand_total == c.cash and not order.is_paid
    assert order.amocrm_lead_id == c.remote.lead["id"]
    assert order.moysklad_customerorder_id == c.accounting.oid
    assert order.checkout_snapshot["stock_reservation"]["status"] == "exported"
    return order


def replay(client, c, *, check_payment=None):
    original_ids = application_ids(c)
    repeat = client.post(URL, headers=c.headers, json=c.body)
    assert repeat.is_success and repeat.json()["id"] == c.oid, repeat.text
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    payload = {"order_id": c.oid, "automatic_checkout": True}
    # A mobile retry can still carry the originally selected SBP method after a handoff.
    ack = client.post("/api/v1/payments/create", headers=c.headers, json={**payload, "payment_method": c.method})
    assert ack.is_success and ack.json()["order_id"] == c.oid, ack.text
    if check_payment is not None:
        check_payment(ack.json())
    status = client.get("/api/v1/payments/status", headers=c.headers, params=payload)
    assert status.is_success, status.text
    assert status.json()["order_id"] == c.oid and not status.json()["is_paid"]
    assert application_ids(c) == original_ids, "replay must reuse the original benefit applications"
    return status.json()


@pytest.mark.parametrize("referral", [False, True], ids=["cumulative", "referral"])
@pytest.mark.parametrize("welcome", [False, True], ids=["no-welcome", "welcome"])
@pytest.mark.parametrize("spend", [Decimal("0"), SPEND], ids=["zero", "positive"])
@pytest.mark.parametrize("method", ["sbp", "later"], ids=["sbp", "legacy-manager"])
def test_checkout_routes_matrix(client, submit, referral, spend, welcome, method):
    c = submit(referral, spend, welcome, method, legacy_manager=method == "later")
    run = job(c.oid)
    client.portal.call(jobs.execute_integration_run, run.id)
    result = job(c.oid)
    assert result.status == "success", (result.status, result.error)
    status = replay(client, c)
    order = assert_once(c)
    assert order.payment_method == method
    assert Decimal(str(status["amount_rubles"])) == c.cash
    assert c.remote.lead["fields"][CF["ms_order_id"]] == str(c.accounting.oid)
    if method == "sbp":
        assert status["qr_url"] == c.remote.qr_url
        assert order.payment_invoice_id == status["invoice_id"] == c.remote.invoice_id
        assert order.payment_provider == "intellectmoney"
        c.remote.invoice.assert_awaited_once()
        assert c.remote.invoice.await_args.kwargs["amount_rub"] == c.cash
        assert c.remote.invoice.await_args.kwargs["order_id"] == c.accounting.order["name"]
        c.remote.sbp.assert_awaited_once()
    else:
        assert order.payment_provider == "manager" and order.payment_invoice_id is None
        assert not status.get("qr_url") and status["payment_status"] == "pending"
        c.remote.invoice.assert_not_awaited()
        c.remote.sbp.assert_not_awaited()
    if spend:
        assert c.accounting.invoice_readback is not None
        assert c.accounting.invoice_readback["sum"] == c.cash * 100
        assert (c.accounting.order_readback["sum"] - c.accounting.invoice_readback["sum"]) == spend * 100
        assert order.moysklad_invoiceout_id == c.accounting.iid
        assert Decimal(order.checkout_snapshot["settlement_payment"]["balance_rubles"]) == spend
        assert c.remote.lead["fields"][CF["ms_invoice_id"]] == str(c.accounting.iid)
        assert Decimal(str(c.remote.lead["fields"][CF["cash_due"]])) == c.cash
        assert c.remote.lead["fields"][CF["balance_spent"]] == 38
        assert sum(CF["cash_due"] in call.args[1] for call in c.remote.patch_fields.await_args_list) == 1
        with Session(sync_engine) as db:
            balance = db.scalars(select(OrderBenefitApplication).where(
                OrderBenefitApplication.order_id == c.oid,
                OrderBenefitApplication.source_kind == "moysklad_settlement")).one()
            assert balance.status == "applied" and balance.external_reference == str(c.accounting.iid)
            assert Decimal(balance.calculation_snapshot["exact_balance_rubles"]) == spend
    else:
        assert c.accounting.invoice is None and order.moysklad_invoiceout_id is None
        with Session(sync_engine) as db:
            balance = db.scalars(select(OrderBenefitApplication).where(
                OrderBenefitApplication.order_id == c.oid,
                OrderBenefitApplication.source_kind == "moysklad_settlement")).one()
            assert balance.status == "applied" and not balance.external_reference
            assert Decimal(balance.calculation_snapshot["exact_balance_rubles"]) == 0


@pytest.mark.parametrize("spend", [Decimal("0"), SPEND], ids=["zero", "positive"])
def test_amgroup_sbp_does_not_wait_for_crm(client, submit, monkeypatch, advance_payment_wait, spend):
    monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", True)
    c = submit(True, spend, True, "sbp", delayed=True)
    run = job(c.oid)
    client.portal.call(jobs.execute_integration_run, run.id)
    order = _get_order(c.oid)
    assert order.moysklad_customerorder_id == c.accounting.oid
    assert order.amocrm_lead_id is None
    assert order.checkout_snapshot["client_platform"] == "android"
    attributes = {row["meta"]["href"].rsplit("/", 1)[-1]: row["value"] for row in c.accounting.order["attributes"]}
    assert attributes[CUSTOMER_ORDER_ATTR_IDS["created_by_widget"]] is False
    assert CUSTOMER_ORDER_ATTR_IDS["deal_link"] not in attributes

    if spend:
        waiting = job(c.oid)
        assert waiting.status == "retrying", waiting.error
        c.remote.invoice.assert_not_awaited()
        c.remote.sbp.assert_not_awaited()
        assert c.accounting.invoice is None and order.moysklad_invoiceout_id is None
        c.accounting.publish_robot_invoice()
        advance_payment_wait(c.oid, "sbp")
        run_now(client, waiting)

    finished = job(c.oid)
    assert finished.status == "success", finished.error
    status = replay(client, c)
    assert status["qr_url"] == c.remote.qr_url
    assert Decimal(str(status["amount_rubles"])) == c.cash
    assert _get_order(c.oid).moysklad_invoiceout_id == (c.accounting.iid if spend else None)
    assert c.accounting.writes == {("POST", "/entity/customerorder"): 1}
    c.remote.invoice.assert_awaited_once()
    c.remote.sbp.assert_awaited_once()
    c.remote.create_lead.assert_not_awaited()
    c.remote.get_lead.assert_not_awaited()
    c.remote.patch_fields.assert_not_awaited()


def test_amgroup_manager_waits_for_link_without_issuing_payment(client, submit, monkeypatch):
    monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", True)
    c = submit(False, Decimal("0"), False, "later")
    run = job(c.oid)
    client.portal.call(jobs.execute_integration_run, run.id)

    waiting = job(c.oid)
    assert waiting.status == "retrying", waiting.error
    order = _get_order(c.oid)
    assert order.moysklad_customerorder_id == c.accounting.oid
    assert order.amocrm_lead_id is None and order.payment_provider is None
    status = replay(client, c)
    assert status["checkout_progress"] == "processing"
    assert not status.get("invoice_id") and not status.get("qr_url")
    assert c.accounting.writes == {("POST", "/entity/customerorder"): 1}
    c.remote.create_lead.assert_not_awaited()
    c.remote.invoice.assert_not_awaited()
    c.remote.sbp.assert_not_awaited()


@pytest.mark.parametrize("referral", [False, True], ids=["cumulative", "referral"])
@pytest.mark.parametrize("welcome", [False, True], ids=["no-welcome", "welcome"])
@pytest.mark.parametrize("spend", [Decimal("0"), SPEND], ids=["zero", "positive"])
@pytest.mark.parametrize("omit_rate_value", [False, True], ids=["explicit-rate", "default-ruble-rate"])
def test_intellectmoney_qr_without_moysklad_invoice(client, submit, monkeypatch, referral, welcome, spend, omit_rate_value):
    monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", True)
    c = submit(referral, spend, welcome, "sbp", direct_balance=bool(spend))
    c.accounting.omit_rate_value = omit_rate_value
    run = job(c.oid)
    client.portal.call(jobs.execute_integration_run, run.id)

    completed = job(c.oid)
    assert completed.status == "success", completed.error
    assert completed.input_json["qr_ready_at"] < completed.input_json["sbp_deadline_v1"]["deadline_at"]
    status = replay(client, c)
    assert status["qr_url"] == c.remote.qr_url
    assert status["invoice_id"] == c.remote.invoice_id
    assert Decimal(str(status["amount_rubles"])) == c.cash
    assert_export_readback(c)
    assert c.accounting.writes == {("POST", "/entity/customerorder"): 1}
    assert c.accounting.invoice is None
    c.remote.create_lead.assert_not_awaited()
    c.remote.invoice.assert_awaited_once()
    assert c.remote.invoice.await_args.kwargs["amount_rub"] == c.cash
    c.remote.sbp.assert_awaited_once()
    with Session(sync_engine) as db:
        app = db.scalar(select(OrderBenefitApplication).where(
            OrderBenefitApplication.order_id == c.oid,
            OrderBenefitApplication.source_kind == "moysklad_settlement"))
        assert app.status == ("sbp_reserved" if spend else "applied")
        assert len(db.scalars(select(Order.id).where(Order.user_id == c.uid)).all()) == 1
        assert not db.scalar(select(IntegrationRun).where(
            IntegrationRun.idempotency_key == f"ms:prepare-robot-invoice:{c.oid}"))


def test_debt_is_zero_spend_for_sbp(client, submit, monkeypatch):
    monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", True)
    c = submit(False, Decimal("0"), True, "sbp")
    c.accounting.report["balance"] = -100000
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    assert job(c.oid).status == "success", job(c.oid).error
    assert replay(client, c)["qr_url"] == c.remote.qr_url
    assert c.remote.invoice.await_args.kwargs["amount_rub"] == c.cash
    assert c.accounting.invoice is None


def test_bonus_marker_after_qr_routes_same_order_to_manager_without_leaking_conflict(client, submit, monkeypatch):
    from src.app.services.orders import manager_delivery
    from src.database.models import AdminAlert
    from src.integrations.moysklad.settlement_checkout import ORDER_SPENT_ATTRIBUTE

    monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", True)
    c = submit(False, SPEND, False, "sbp", direct_balance=True)
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    assert job(c.oid).status == "success", job(c.oid).error
    assert replay(client, c)["qr_url"] == c.remote.qr_url
    with Session(sync_engine) as db:
        db.get(Order, c.oid).amocrm_lead_id = 73124
        db.commit()
    before = _get_order(c.oid)
    original_applications = application_ids(c)
    c.accounting.order["attributes"].append({"id": ORDER_SPENT_ATTRIBUTE, "value": 38})

    def payment_status():
        status = client.get("/api/v1/payments/status", headers=c.headers, params={"order_id": c.oid})
        assert status.status_code == 200, status.text
        return status.json()

    for _ in range(2):
        pending = payment_status()
        assert pending["order_id"] == c.oid and not pending["is_paid"]
        assert pending["manager_review"] and pending["manager_handoff_confirmed"] is False
        assert pending["checkout_progress"] == "processing"
        assert not (pending["can_retry"] or pending["qr_url"] or pending["qr_image"] or pending["invoice_id"])
    assert client.get(f"{URL}/{c.oid}", headers=c.headers).json()["manager_handoff_confirmed"] is False
    with Session(sync_engine) as db:
        immediate = db.scalars(select(IntegrationRun).where(
            IntegrationRun.idempotency_key == f"app:sbp-retry-handoff:{c.oid}:payment_failed",
        )).one()
        assert immediate.status == "queued" and immediate.next_attempt_at <= datetime.now(timezone.utc)
        alert = db.scalars(select(AdminAlert).where(AdminAlert.fingerprint == f"sbp-retry-handoff:{c.oid}")).one()
        assert alert.title_ru == "Счёт СБП и документы МойСклада не сошлись"
        assert "списание бонусов" in alert.message
        manager_job = immediate.id

    ack = AsyncMock()
    monkeypatch.setattr(manager_delivery, "_ack_existing", ack)
    monkeypatch.setattr(manager_delivery, "_read_existing", AsyncMock())
    client.portal.call(jobs.execute_integration_run, manager_job)
    accepted = payment_status()
    assert accepted["manager_handoff_confirmed"] is True
    assert accepted["manager_handoff_reason"] == "payment_reconciliation"
    assert not accepted["is_paid"] and not accepted["can_retry"] and not accepted["invoice_id"]
    assert client.get(f"{URL}/{c.oid}", headers=c.headers).json()["manager_handoff_confirmed"] is True
    ack.assert_awaited_once()
    saved = _get_order(c.oid)
    assert saved.payment_invoice_id == before.payment_invoice_id and saved.grand_total == before.grand_total
    assert saved.moysklad_customerorder_id == before.moysklad_customerorder_id
    assert saved.checkout_snapshot["settlement_payment"]["status"] == "reserved"
    assert application_ids(c) == original_applications
    assert c.accounting.writes == {("POST", "/entity/customerorder"): 1}
    c.remote.invoice.assert_awaited_once()
    c.remote.sbp.assert_awaited_once()


def test_checkout_fully_covered_by_balance_keeps_balance_only_path(monkeypatch):
    from src.integrations.moysklad.app_invoice import freeze_balance_checkout

    monkeypatch.setattr(config, "MOY_SKLAD_APP_BALANCE_CHANNEL_ID", str(uuid4()))
    snapshot = {"payment_method": "sbp", "crm_order_owner": "amgroup", "settlement_payment": {
        "maximum_balance_rubles": "120.45", "quoted_cash_rubles": "0.00"}}
    freeze_balance_checkout(snapshot, currency="RUB", automatic=True)
    assert "direct_balance_checkout" not in snapshot


def test_changed_balance_stops_sbp_before_bank_submission(client, submit, monkeypatch):
    monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", True)
    c = submit(False, SPEND, False, "sbp", direct_balance=True)
    c.accounting.report["balance"] = 0
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    assert job(c.oid).status == "error"
    assert "Баланс изменился" in job(c.oid).error
    c.remote.invoice.assert_not_awaited()
    c.remote.sbp.assert_not_awaited()
    with Session(sync_engine) as db:
        app = db.scalar(select(OrderBenefitApplication).where(
            OrderBenefitApplication.order_id == c.oid,
            OrderBenefitApplication.source_kind == "moysklad_settlement"))
        assert app.status == "pending"


@pytest.mark.parametrize("outcome", ["canceled", "paid", "review"])
def test_sbp_balance_reservation_until_cancellation_or_accounting(client, submit, monkeypatch, outcome):
    from src.app.modules.webhooks import router
    from src.app.services.orders import balance_checkout
    from src.app.services.orders.payment_rejection import PaymentRejected
    from src.database import SessionLocal

    monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", True)
    monkeypatch.setattr(router.intellectmoney, "shop_id", "matrix-shop")
    monkeypatch.setattr(router.intellectmoney, "verify_webhook_hash", lambda payload: True)
    sync_ms = AsyncMock()
    monkeypatch.setattr("src.integrations.moysklad.order_sync.sync_moysklad_customerorder_state", sync_ms)
    c = submit(False, SPEND, False, "sbp", direct_balance=True)
    monkeypatch.setattr(balance_checkout, "get_moysklad_client", lambda: c.remote.ms)
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    assert job(c.oid).status == "success", job(c.oid).error

    async def check_other_app_checkout():
        async with SessionLocal() as db:
            await balance_checkout.require_unreserved_balance(db, c.accounting.buyer)
            await db.commit()

    with pytest.raises(PaymentRejected, match="Баланс уже используется"):
        client.portal.call(check_other_app_checkout)
    order = _get_order(c.oid)
    spend_status = 4 if outcome == "canceled" else 5
    if outcome == "review":
        c.accounting.report["balance"] = 0
    callback = {"EshopId": "matrix-shop", "OrderId": c.remote.invoice.await_args.kwargs["order_id"],
                "PaymentId": order.payment_invoice_id,
                "RecipientAmount": str(c.cash), "RecipientCurrency": "RUB", "PaymentStatus": str(spend_status)}
    for _ in range(2):
        response = client.post("/api/v1/webhooks/intellectmoney", data=callback)
        assert response.status_code == 200 and response.text == "OK", response.text

    stored = _get_order(c.oid)
    assert stored.is_paid == (outcome != "canceled")
    assert stored.grand_total == c.cash
    assert stored.checkout_snapshot["settlement_payment"]["status"] == {
        "canceled": "released", "paid": "ready_for_accounting", "review": "review"}[outcome]
    if outcome == "canceled":
        client.portal.call(check_other_app_checkout)
        sync_ms.assert_not_awaited()
    else:
        with pytest.raises(PaymentRejected, match="Баланс уже используется"):
            client.portal.call(check_other_app_checkout)
        if outcome == "paid":
            sync_ms.assert_awaited_once()
            c.accounting.order.update(shippedSum=int(c.gross * 100), payedSum=int(c.cash * 100))
            client.portal.call(check_other_app_checkout)
        else:
            sync_ms.assert_not_awaited()
            details = client.get(f"{URL}/{c.oid}", headers=c.headers)
            assert details.json()["status_code"] == "waiting_response", details.text
    c.remote.invoice.assert_awaited_once()
    c.remote.sbp.assert_awaited_once()


@pytest.mark.parametrize("code,initial,expected,payment_status", [
    (5, None, "paid", "paid"),
    (4, None, "waiting_response", "pending"),
    (8, None, "refund_declined", "refunded"),
    (8, "packaged", "packaged", "refunded"),
    (5, "canceled", "canceled", "paid"),
], ids=["paid", "canceled", "refunded", "refund-after-packing", "paid-after-cancel"])
def test_amgroup_bank_result_is_visible_before_crm(client, submit, monkeypatch, code, initial, expected, payment_status):
    from src.app.modules.webhooks import router

    monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", True)
    monkeypatch.setattr(router.intellectmoney, "shop_id", "matrix-shop")
    monkeypatch.setattr(router.intellectmoney, "verify_webhook_hash", lambda payload: True)
    monkeypatch.setattr("src.integrations.moysklad.order_sync.sync_moysklad_customerorder_state", AsyncMock())
    c = submit(False, Decimal("0"), False, "sbp")
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    assert job(c.oid).status == "success"
    if initial:
        with Session(sync_engine) as db:
            order = db.get(Order, c.oid)
            order.status = STATUS_WORDS[STATUS_IDS[initial]]
            if initial == "canceled":
                order.is_canceled, order.is_active = True, False
            db.commit()

    order = _get_order(c.oid)
    result = client.post("/api/v1/webhooks/intellectmoney", data={
        "EshopId": "matrix-shop", "OrderId": c.remote.invoice.await_args.kwargs["order_id"],
        "PaymentId": order.payment_invoice_id,
        "RecipientAmount": str(c.cash), "RecipientCurrency": "RUB", "PaymentStatus": str(code),
    })
    assert result.status_code == 200 and result.text == "OK", result.text
    details = client.get(f"{URL}/{c.oid}", headers=c.headers)
    assert details.json()["status_code"] == expected, details.text
    if code == 4:
        assert details.json()["manager_handoff_reason"] == "payment_reconciliation"
        assert not details.json()["is_canceled"]
        assert _get_order(c.oid).payment_status == "error"
    assert _get_order(c.oid).amocrm_lead_id is None
    params = {"order_id": c.oid, "automatic_checkout": True, "check_invoice": True}
    payment = client.get("/api/v1/payments/status", headers=c.headers, params=params)
    assert payment.json()["payment_status"] == payment_status, payment.text
    c.remote.create_lead.assert_not_awaited()
    c.remote.get_lead.assert_not_awaited()
    c.remote.patch_fields.assert_not_awaited()


@pytest.mark.parametrize("referral", [False, True], ids=["cumulative", "referral"])
@pytest.mark.parametrize("welcome", [False, True], ids=["no-welcome", "welcome"])
@pytest.mark.parametrize("method", ["sbp", "later"], ids=["legacy-sbp", "legacy-manager"])
def test_delayed_robot_handoff_survives_late_invoice_and_replay(client, submit, monkeypatch, referral, welcome, method, advance_payment_wait):
    from src.app.services.orders import robot_handoff
    monkeypatch.setattr(robot_handoff, "GRACE", timedelta(0))
    c = submit(referral, SPEND, welcome, method, delayed=True, legacy_manager=method == "later")
    if method == "sbp":
        make_pre_deadline_sbp(c.oid)
    run = job(c.oid)
    client.portal.call(jobs.execute_integration_run, run.id)
    waiting = job(c.oid)
    assert waiting.status == "retrying", waiting.error
    c.remote.invoice.assert_not_awaited()
    first = _get_order(c.oid)
    pending_ids = application_ids(c)
    assert first.amocrm_lead_id == c.remote.lead["id"] and first.moysklad_customerorder_id == c.accounting.oid
    advance_payment_wait(c.oid, method)
    run_now(client, waiting)
    finished = job(c.oid)
    assert finished.status == "success", (finished.status, finished.error)
    for late_invoice in (False, True):
        if late_invoice:
            c.accounting.publish_robot_invoice()
            run_now(client, job(c.oid, "ms:prepare-robot-invoice:"))
            preparation = job(c.oid, "ms:prepare-robot-invoice:")
            assert preparation.status == "success", preparation.error
        status = replay(client, c)
        assert status["manager_review"] and status["payment_method"] == "later"
        assert status["amount_rubles"] is None and status["payment_status"] == "pending"
        assert status["status_code"] not in {"processing", "preparing", "checkout_failed"}
        assert not status.get("invoice_id") and not status.get("qr_url")
        order = assert_once(c)
        assert application_ids(c) == pending_ids
        assert (order.payment_method, order.payment_provider, order.payment_invoice_id) == ("later", "manager", None)
        assert order.moysklad_invoiceout_id is None
        state = order.checkout_snapshot["settlement_payment"]
        assert state["status"] == "awaiting_invoice" and "balance_rubles" not in state
        with Session(sync_engine) as db:
            balance = db.scalars(select(OrderBenefitApplication).where(
                OrderBenefitApplication.order_id == c.oid,
                OrderBenefitApplication.source_kind == "moysklad_settlement")).one()
            assert balance.status == "pending" and balance.external_reference is None
        receipt = order.checkout_snapshot["robot_manager_handoff"]
        assert receipt["state"] == "confirmed" and receipt["method"] == method
        assert (receipt["order"], receipt["lead"]) == (str(first.moysklad_customerorder_id), str(first.amocrm_lead_id))
        assert len([call for call in c.remote.patch_fields.await_args_list if call.kwargs.get("add_tag")]) == 1
        c.remote.invoice.assert_not_awaited()
        c.remote.sbp.assert_not_awaited()


@pytest.mark.parametrize("method", ["sbp", "later"], ids=["sbp", "legacy-manager"])
def test_shared_channel_zero_does_not_bypass_invoice(client, submit, method, advance_payment_wait):
    c = submit(True, Decimal("0"), True, method, delayed=True, shared=True, legacy_manager=method == "later")
    run = job(c.oid)
    client.portal.call(jobs.execute_integration_run, run.id)
    waiting = job(c.oid)
    assert waiting.status == "retrying", waiting.error
    status = replay(client, c)
    assert status["checkout_progress"] == "processing" and status["amount_rubles"] is None
    assert not status.get("qr_url")
    assert not _get_order(c.oid).payment_provider
    c.remote.invoice.assert_not_awaited()
    c.remote.sbp.assert_not_awaited()
    c.accounting.publish_robot_invoice()
    advance_payment_wait(c.oid, method)
    run_now(client, waiting)
    finished = job(c.oid)
    assert finished.status == "success", finished.error
    status = replay(client, c)
    assert Decimal(str(status["amount_rubles"])) == c.cash
    assert assert_once(c).moysklad_invoiceout_id == c.accounting.iid
    assert c.remote.invoice.await_count == c.remote.sbp.await_count == int(method == "sbp")
