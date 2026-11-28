"""Frozen order export contracts, independent of PostgreSQL and live providers."""
import asyncio
from decimal import Decimal, ROUND_HALF_UP
from random import Random
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException

from src.integrations.moysklad.client import MoySkladClient
from src.integrations.moysklad.order_sync import service as export
from test_checkout_routes_matrix_providers import Accounting, install_providers, position_kopecks, readback_lines
from test_order_amount_integrity import make_order


@pytest.mark.parametrize("version", [None, 1, 2], ids=["unmarked", "v1", "catalog-v2"])
def test_ep_hvfkclx2_export_and_readback(monkeypatch, version):
    accounting = Accounting(referral=True, spend=Decimal("10"), robot_ready=True)
    ms = install_providers(monkeypatch, accounting).ms
    order = make_order(["690", "2790"], [1, 1], total="2474.10", delivery="352.10", applications=[
        {"source_kind": "app_referral", "discount_percent": "10", "discount_amount": "348.00"},
        {"source_kind": "app_welcome", "discount_amount": "1000.00"},
        {"source_kind": "moysklad_settlement", "discount_amount": "10.00"},
    ])
    order.order_code = "EP-HVFKCLX2"
    order.is_canceled = False
    for item in order.items:
        item.product_id = item.variant_id
    order.checkout_snapshot.update(
        ms_checkout_version=2, order_export_version=1,
        stock_reservation={"status": "held", "quantities": {"1": 1, "2": 1}},
        checkout_data={"items": [
            {"id": i.product_id, "featureId": i.variant_id, "name": i.product_name,
             "qty": i.quantity, "price": str(i.unit_price), "subtotal": str(i.line_total)} for i in order.items
        ]},
        settlement_payment={"version": 1, "mode": "automatic", "counterparty_id": str(accounting.buyer),
                            "gross_rubles": "2484.10", "maximum_balance_rubles": "10.00",
                            "quoted_cash_rubles": "2474.10", "export_started": True},
    )
    order.checkout_snapshot["benefits"]["priced_items"] = [
        {"variant_id": 1, "quantity": 1, "line_total": "621.00"},
        {"variant_id": 2, "quantity": 1, "line_total": "2511.00"},
    ]
    if version is not None:
        order.checkout_snapshot["ms_position_pricing_version"] = version
    refs = {i.variant_id: ("variant", UUID(int=i.variant_id)) for i in order.items}
    monkeypatch.setattr(export, "_load_assortment_refs", AsyncMock(return_value=refs))
    stock = [SimpleNamespace(id=i.variant_id, local_reserved=1) for i in order.items]
    monkeypatch.setattr("src.app.services.orders.stock_reservations._locked_variants", AsyncMock(return_value=stock))
    user = SimpleNamespace(id=1, moysklad_counterparty_id=accounting.buyer)

    async def readback():
        try:
            for _ in range(2):  # A second export must resolve the existing order.
                result = await export.sync_order_to_moysklad(AsyncMock(), user=user, order=order)
                assert result.customerorder.customerorder_id == accounting.oid
            invoice = await ms.get_invoiceout(accounting.iid)
            return accounting.order_readback, invoice
        finally:
            await ms.aclose()

    remote, invoice = asyncio.run(readback())
    assert accounting.writes == {("POST", "/entity/customerorder"): 1}
    assert order.checkout_snapshot["stock_reservation"]["status"] == "exported"
    assert remote["sum"] == 248410
    assert invoice["sum"] == 247410  # The 10 RUB settlement is invoice-only.
    expected = {
        ("variant", str(UUID(int=1))): (1, 69000, Decimal("38.73623188"), 42272),
        ("variant", str(UUID(int=2))): (1, 279000, Decimal("38.73548387"), 170928),
        ("service", str(accounting.delivery_service)): (1, 35210, Decimal("0"), 35210),
    }
    if version != 2:
        expected = {key: (qty, net, Decimal("0"), net) for key, (qty, _, _, net) in expected.items()}
    assert readback_lines(remote) == expected


def test_catalog_qty_preserves_an_indivisible_net_line():
    order = make_order(["1"], [3], total="2", delivery="0")
    order.items[0].product_id = 1
    order.checkout_snapshot["ms_position_pricing_version"] = 2
    rows, missing = export._build_customerorder_positions(
        moysklad_client=MoySkladClient(token="test", base_url="https://ms.invalid"),
        assortment_refs={1: ("variant", UUID(int=1))}, order=order)
    assert not missing
    assert all(r["price"] == 100 for r in rows)
    assert sum(r["quantity"] for r in rows) == 3
    assert sum(map(position_kopecks, rows)) == 200


def test_readback_rounds_each_discounted_position_once():
    # Each line is 7.5 kopecks: rounding the document gives 15, rounding units gives 18.
    rows = [{"price": 5, "quantity": 3, "discount": 50} for _ in range(2)]
    assert [position_kopecks(row) for row in rows] == [8, 8]
    MoySkladClient._validate_document_sum({"sum": 16}, rows)
    for incorrect in (15, 18):
        with pytest.raises(HTTPException) as exc:
            MoySkladClient._validate_document_sum({"sum": incorrect}, rows)
        assert exc.value.status_code == 409


def test_catalog_percentage_preserves_randomized_order_and_cash_totals():
    rng = Random(7304)
    client = MoySkladClient(token="test", base_url="https://ms.invalid")
    def kopecks(value):
        return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    for _ in range(5000):
        count = rng.randint(1, 10)
        catalog = [rng.randint(1, 5000000) for i in range(count)]
        qty = [rng.randint(1, 55) for i in range(count)]
        rates = [rng.choice((0, 0, 5, 10, 15, 33)) for i in range(count)]
        program = rng.choice((0, 3, 5, 10, 17, 25))
        shop = [kopecks(Decimal(u)*(100-c)/100) for u,c in zip(catalog,rates)]
        prior = [kopecks(Decimal(u)*(100-program)/100)*q for u,q in zip(shop,qty)]
        subtotal = sum(u*q for u,q in zip(shop,qty))
        welcome = min(sum(prior)//2, rng.choice((0,1,19,10000,100000)))
        delivery = rng.choice((0,35210,72399))
        gross = sum(prior)-welcome+delivery
        balance = rng.randint(0, sum(prior)-welcome)
        rb = lambda x: Decimal(x)/100
        order = make_order(list(map(rb, shop)), qty, rb(gross-balance), rb(delivery), [
            {"source_kind":"app_referral","discount_percent":program,"discount_amount":rb(subtotal-sum(prior))},
            {"source_kind":"app_welcome","discount_amount":rb(welcome)},
            {"source_kind":"moysklad_settlement","discount_amount":rb(balance)}])
        for item in order.items:
            item.product_id = item.variant_id
        order.checkout_snapshot.update(ms_position_pricing_version=2,
            settlement_payment={"version":1,"gross_rubles":str(rb(gross))},
            checkout_data={"items":[{"featureId":i,"catalog_price":str(rb(p)),"catalog_discount_percent":c}
                                   for i,(p,c) in enumerate(zip(catalog,rates),1)]})
        order.checkout_snapshot["benefits"]["priced_items"] = [
            {"variant_id":i,"quantity":q,"line_total":str(rb(p))} for i,(p,q) in enumerate(zip(prior,qty),1)]
        rows, missing = export._build_customerorder_positions(moysklad_client=client, order=order,
            assortment_refs={i: ("variant",UUID(int=i)) for i in range(1,count+1)})
        assert not missing
        assert all(r["price"] == catalog[UUID(r["assortment"]["meta"]["href"].split("/")[-1]).int-1] for r in rows)
        assert sum(map(position_kopecks, rows)) + delivery - balance == gross - balance
