"""In-memory external systems. No fake implements the application's checkout decision."""
import json
from collections import Counter
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

import config
from src.app.services.benefits import moysklad_bonus, settlement
from src.app.services.orders import crm, payments, settlement_payment
from src.integrations.moysklad.client import MoySkladClient
from src.integrations.moysklad.order_sync import service as export
from src.integrations.moysklad.settlement_checkout import (
    INVOICE_PROCESSED_ATTRIBUTE, INVOICE_SPENT_ATTRIBUTE, ORDER_SPENT_ATTRIBUTE,
)


def ref(kind, key):
    return {"meta": {"type": kind, "href": f"https://ms.invalid/entity/{kind}/{key}",
                     "mediaType": "application/json"}}


def position_kopecks(row):
    # MS applies the discount to the extended price and rounds each position,
    # not each unit and not the combined document total.
    extended = Decimal(str(row["price"])) * Decimal(str(row["quantity"]))
    percent = Decimal(str(row.get("discount", 0)))
    return int((extended * (100 - percent) / 100).to_integral_value(rounding=ROUND_HALF_UP))


def readback_lines(document):
    lines = {}
    for row in document["positions"]["rows"]:
        meta = row["assortment"]["meta"]
        key = meta["type"], meta["href"].rsplit("/", 1)[-1]
        assert key not in lines, f"unexpected split or duplicate position {key}"
        lines[key] = row["quantity"], row["price"], Decimal(str(row["discount"])), position_kopecks(row)
    return lines


class Accounting:
    def __init__(self, referral, spend, robot_ready):
        self.buyer, self.org, self.oid, self.iid, self.currency = (uuid4() for _ in range(5))
        self.delivery_service = uuid4()
        self.balance = spend
        self.robot_ready = robot_ready
        self.available_stock = 5
        self.omit_rate_value = False
        self.stock_read_overrides = {}
        self.reads = Counter()
        self.writes = Counter()
        self.order = self.invoice = self.order_readback = self.invoice_readback = None
        self.card = {"id": str(self.buyer), "salesAmount": 0, "attributes": [
            {"id": settlement.PROGRAM_ATTRIBUTE_ID, "value": {"name": "Реферальная" if referral else "Бонусная"}},
            {"id": settlement.DISCOUNT_ATTRIBUTE_ID, "value": "10" if referral else "0"},
        ]}
        self.report = {"counterparty": {"id": str(self.buyer)}, "balance": int(spend * 100)}

    def publish_robot_invoice(self):
        assert self.order and self.invoice is None
        displayed = int(self.balance.to_integral_value(rounding="ROUND_CEILING"))
        self.order["attributes"].append({"id": ORDER_SPENT_ATTRIBUTE, "value": displayed})
        self.invoice = {**{k: deepcopy(self.order[k]) for k in ("organization", "agent", "rate")},
                        "id": str(self.iid), "applicable": True, "payedSum": 0,
                        "customerOrder": ref("customerorder", self.oid),
                        "sum": self.order["sum"] - int(self.balance * 100),
                        "attributes": [{"id": INVOICE_PROCESSED_ATTRIBUTE, "value": True},
                                       {"id": INVOICE_SPENT_ATTRIBUTE, "value": displayed}]}
        self.order["invoicesOut"] = [ref("invoiceout", self.iid)]

    def respond(self, request):
        path = request.url.path
        if request.method != "GET":
            self.writes[request.method, path] += 1
        if request.method == "POST" and path == "/entity/customerorder":
            assert self.order is None, "duplicate MS customer order POST"
            body = json.loads(request.content)
            rows = body["positions"]
            for row in rows:
                row["stock"] = {"quantity": self.available_stock, "reserve": row.get("reserve", 0)}
            self.order = {**body, "id": str(self.oid), "name": "08-3N6A24", "sum": sum(map(position_kopecks, rows)),
                          "rate": {"value": 1, "currency": ref("currency", self.currency)},
                          "payedSum": 0, "shippedSum": 0, "applicable": True, "invoicesOut": [],
                          "positions": {"rows": rows, "meta": {"size": len(rows)}}}
            if self.omit_rate_value:
                self.order["rate"].pop("value")
            if self.robot_ready:
                self.publish_robot_invoice()
            return httpx.Response(200, json=self.order)
        assert request.method == "GET", f"Unexpected write: {request.method} {path}"
        rows = {
            f"/entity/counterparty/{self.buyer}": self.card,
            f"/report/counterparty/{self.buyer}": self.report,
            f"/entity/currency/{self.currency}": {"id": str(self.currency), "isoCode": "RUB", "code": "643"},
            "/entity/service": {"rows": [{"id": str(self.delivery_service), "name": "Доставка заказа"}]},
            "/entity/customerorder": {"rows": [self.order] if self.order else []},
            "/entity/invoiceout": {"rows": [self.invoice] if self.invoice else []},
            f"/entity/customerorder/{self.oid}": self.order,
            f"/entity/invoiceout/{self.iid}": self.invoice,
        }
        assert path in rows, f"Unexpected MoySklad request: {path}"
        fields = request.url.params.get("fields")
        self.reads[path, fields] += 1
        if path == f"/entity/customerorder/{self.oid}" and self.order and fields == "stock":
            rows[path] = {**self.order, **self.stock_read_overrides}
        if path == f"/entity/customerorder/{self.oid}" and self.order and (
            "positions.assortment" in request.url.params.get("expand", "").split(",")
        ):
            self.order_readback = deepcopy(rows[path])
        if path == f"/entity/invoiceout/{self.iid}" and self.invoice:
            self.invoice_readback = deepcopy(self.invoice)
        return httpx.Response(200 if rows[path] is not None else 404, json=rows[path])


def install_providers(patch, accounting):
    ms = MoySkladClient(token="matrix", base_url="https://ms.invalid")
    ms._client = httpx.AsyncClient(base_url=ms.base_url, transport=httpx.MockTransport(accounting.respond))
    for target in (export, settlement_payment, moysklad_bonus):
        patch.setattr(target, "get_moysklad_client", lambda: ms)
    patch.setattr("src.integrations.moysklad.client.get_moysklad_client", lambda: ms)
    # Directory lookups do not determine invoice ownership, prices, reserve or payment.
    patch.setattr(export, "_resolve_organization_id", AsyncMock(return_value=accounting.org))
    patch.setattr(export, "_resolve_customerorder_refs", AsyncMock(return_value={
        "store": ref("store", uuid4()), "state": ref("state", uuid4()), "sales_channel": ref("saleschannel", uuid4())}))
    patch.setattr(export, "_moysklad_custom_attr_refs", AsyncMock(return_value={
        k: ref("customentity", uuid4())["meta"]["href"] for k in ("delivery_method", "payment_method")}))
    patch.setattr(export, "_shipment_address_full", AsyncMock(return_value=None))
    patch.setattr(settlement, "get_account_settlement", AsyncMock(return_value=settlement.parse_settlement(
        accounting.card, accounting.report, expected_id=accounting.buyer, now=0)))
    for target in (export, payments, config):
        patch.setattr(target, "MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    for target in (config, moysklad_bonus):
        patch.setattr(target, "LOYALTY_SETTLEMENT_CHECKOUT_ENABLED", True)
    for target in (config, moysklad_bonus):
        patch.setattr(target, "LOYALTY_USE_SETTLEMENT_BALANCE", True)
    patch.setattr("src.app.services.benefits.service.LOYALTY_USE_SETTLEMENT_BALANCE", True)
    patch.setattr("src.app.services.referrals.program.LOYALTY_USE_SETTLEMENT_BALANCE", True)
    patch.setattr("src.app.services.admin.jobs.enqueue_integration_run", AsyncMock())
    patch.setattr("src.app.services.orders.creation.delivery._enrich_selected_delivery_address_payload", AsyncMock())

    lead = {"fields": {}}
    crm_events = []
    async def create(**kwargs):
        assert "id" not in lead, "duplicate CRM lead"
        lead.update(id=91301, price=kwargs["price"], status=kwargs["status_id"],
                    fields=deepcopy(kwargs["order_fields"]), tags=set(kwargs.get("extra_tags", ())))
        return {"id": lead["id"]}

    async def update(lead_id, fields, *, price=None, add_tag=None):
        assert lead_id == lead["id"]
        if price is not None:
            lead["price"] = price
        if add_tag:
            lead["tags"].add(add_tag)
            crm_events.append(("tag", lead_id, add_tag))
        lead["fields"].update({k: deepcopy(v) for k, v in fields.items() if v is not None})
        return {"id": lead_id}

    async def read(lead_id):
        assert lead_id == lead["id"]
        crm_events.append(("read", lead_id, frozenset(lead["tags"])))
        return {"id": lead_id, "price": lead["price"], "status_id": lead["status"],
                "_embedded": {"tags": [{"name": t} for t in lead["tags"]]}, "custom_fields_values": [
                    {"field_id": k, "values": [{"enum_id": v.enum_id} if getattr(v, "enum_id", None)
                                               else {"value": v}]} for k, v in lead["fields"].items() if v is not None]}

    create_lead, patch_fields, note = AsyncMock(side_effect=create), AsyncMock(side_effect=update), AsyncMock()
    get_lead = AsyncMock(side_effect=read)
    for key, mock in (("create_lead_with_contact_and_note", create_lead), ("get_lead", get_lead),
                      ("update_lead_order_fields", patch_fields), ("add_lead_note", note)):
        patch.setattr(crm.amocrm_client, key, mock, raising=False)

    qr_url = "https://bank.invalid/matrix"
    gateway = payments.intellectmoney
    invoice_id = str(uuid4())
    invoice = AsyncMock(return_value={"Result": {"InvoiceId": invoice_id}})
    state = {"Result": {"PaymentStep": "Created", "Form3DS": json.dumps({"SbpQrCodeUrl": qr_url})}}
    sbp = AsyncMock(return_value=state)
    patch.setattr(gateway, "create_invoice", invoice)
    patch.setattr(gateway, "sbp_payment", sbp)
    bank_state = AsyncMock(return_value=state)
    patch.setattr(gateway, "get_bank_card_payment_state", bank_state)
    async def purchase(*, invoice_id):
        args = invoice.await_args.kwargs
        return {"Result": {"Invoice": {"InvoiceId": invoice_id, "OrderId": args["order_id"],
                "TotalAmount": {"Currency": "RUB", "Amount": str(args["amount_rub"])}},
                "Eshop": {"EshopId": gateway.shop_id}}}
    purchase_info = AsyncMock(side_effect=purchase)
    patch.setattr(gateway, "get_purchase_info", purchase_info)
    return SimpleNamespace(ms=ms, lead=lead, create_lead=create_lead, patch_fields=patch_fields, note=note,
                           get_lead=get_lead, crm_events=crm_events, invoice=invoice, sbp=sbp, bank_state=bank_state,
                           purchase_info=purchase_info, qr_url=qr_url, invoice_id=invoice_id)
