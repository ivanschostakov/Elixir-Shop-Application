import json
from datetime import datetime, timezone
from unittest import IsolatedAsyncioTestCase
from zoneinfo import ZoneInfo

import httpx

from src.integrations.moysklad.client import MoySkladClient


class MoySkladDocumentMomentTests(IsolatedAsyncioTestCase):
    async def test_new_orders_and_invoices_send_the_creation_time_in_moscow(self):
        client = MoySkladClient(token="test", base_url="https://moysklad.example")
        calls = []

        def capture(request):
            self.assertEqual(request.method, "POST")
            calls.append((request.url.path, json.loads(request.content)["moment"]))
            return httpx.Response(200, json={})

        def ref(kind):
            return client._meta_payload(href=client.entity_href(kind, "test"), entity_type=kind)

        msk = ZoneInfo("Europe/Moscow")
        ufa = ZoneInfo("Asia/Yekaterinburg")
        cases = [
            (datetime(2026, 12, 14, 5, 23, 32, tzinfo=timezone.utc), "2026-12-14 08:23:32"),
            (datetime(2026, 12, 14, 8, 23, 32, tzinfo=msk), "2026-12-14 08:23:32"),
            (datetime(2026, 12, 14, 10, 23, 32, tzinfo=ufa), "2026-12-14 08:23:32"),
            (datetime(2026, 12, 14, 10, 23, 32), "2026-12-14 08:23:32"),
            (datetime(2026, 12, 14, 0, 30, tzinfo=ufa), "2026-12-13 22:30:00"),
        ]
        async with httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(capture)) as http:
            client._client = http
            for moment, expected in cases:
                with self.subTest(moment=moment):
                    arguments = dict(organization=ref("organization"), agent=ref("counterparty"),
                                     positions=[], moment=moment)
                    await client.create_customer_order(client.build_customerorder_payload(**arguments))
                    await client.create_invoiceout(client.build_invoiceout_payload(name="test", **arguments))
                    self.assertEqual(calls[-2:], [("/entity/customerorder", expected), ("/entity/invoiceout", expected)])
