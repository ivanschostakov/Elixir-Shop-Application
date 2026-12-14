import asyncio
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo
import httpx
from fastapi import HTTPException
from config import MOY_SKLAD_BASE_URL, MOY_SKLAD_INCLUDED_PRODUCT_IDS, MOY_SKLAD_TIMEOUT_SECONDS, MOY_SKLAD_TOKEN, REDIS_URL, UFA_TZ
from src.normalize import coerce_uuid, optional_str
from ..identity import AmbiguousCounterpartyCode
from .common import MOY_SKLAD_API_BASE_URL, logger
from .rate_limit import PacedMoySkladClient
from .reference_cache import ReferenceCache, reference_rows
from .utils import moysklad_money


_REFERENCE_LISTS = frozenset({"/entity/organization", "/entity/store", "/entity/country", "/entity/region"})
_DELIVERY_NAME = "Доставка заказа"
_MOYSKLAD_TZ = ZoneInfo("Europe/Moscow")


class TransportMixin:
    def __init__(self, token: str | None = MOY_SKLAD_TOKEN, base_url: str | None = MOY_SKLAD_BASE_URL, timeout: int = MOY_SKLAD_TIMEOUT_SECONDS, included_product_ids: list[str] | tuple[str, ...] | None = None,) -> None:
        self._token = optional_str(token) or ""
        self._base_url = (optional_str(base_url) or MOY_SKLAD_API_BASE_URL).rstrip("/")
        self._timeout = max(int(timeout), 1)
        configured_product_ids = (MOY_SKLAD_INCLUDED_PRODUCT_IDS if included_product_ids is None else included_product_ids)
        self._included_product_ids = {product_id for value in configured_product_ids if (product_id := coerce_uuid(value)) is not None}
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._references = ReferenceCache()


    def is_configured(self) -> bool: return bool(self._token and self._base_url)


    @property
    def base_url(self) -> str:
        return self._base_url.rstrip("/")


    def entity_href(self, entity_type: str, entity_id: UUID | str) -> str:
        return f"{self.base_url}/entity/{entity_type}/{entity_id}"


    @staticmethod
    def _meta_payload(*, href: str, entity_type: str) -> dict[str, Any]:
        return {"meta": {"href": href, "type": entity_type, "mediaType": "application/json"}}


    @staticmethod
    def _money_to_minor(value: Decimal) -> int:
        return moysklad_money(value)


    @staticmethod
    def _format_moment(moment: datetime) -> str:
        # Preserve the interpretation of legacy naive timestamps; the API expects MSK.
        normalized = moment if moment.utcoffset() is not None else moment.replace(tzinfo=UFA_TZ)
        return normalized.astimezone(_MOYSKLAD_TZ).strftime("%Y-%m-%d %H:%M:%S")


    async def client(self) -> httpx.AsyncClient:
        if not self.is_configured(): raise RuntimeError("MoySklad integration is not configured")
        if self._client and not self._client.is_closed: return self._client

        async with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = PacedMoySkladClient(credential=self._token, redis_url=REDIS_URL, base_url=self._base_url, timeout=httpx.Timeout(self._timeout), limits=httpx.Limits(max_connections=2, max_keepalive_connections=2), headers={
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json;charset=utf-8",
                    "Content-Type": "application/json;charset=utf-8",
                    "Accept-Encoding": "gzip",
                })
            return self._client


    async def get_page(self, path: str, *, limit: int = 100, offset: int = 0, **params: Any) -> dict[str, Any]:
        client = await self.client()
        response = await client.get(path, params={**params, "limit": limit, "offset": offset})
        response.raise_for_status()
        return response.json()


    async def _reference_pages(self, path: str, **params: Any) -> list[dict[str, Any]]:
        rows = []
        size = None
        next_expected = False
        while True:
            offset = len(rows)
            page = await self.get_page(path, offset=offset, **params)
            batch = reference_rows(page)
            if next_expected and not batch:
                raise ValueError("Incomplete MoySklad reference pages")
            meta = page.get("meta", {})
            if not isinstance(meta, dict) or meta.get("offset", offset) != offset:
                raise ValueError("Invalid MoySklad reference page offset")
            rows.extend(batch)
            if "size" in meta:
                if type(meta["size"]) is not int or (size is not None and meta["size"] != size):
                    raise ValueError("Invalid MoySklad reference page size")
                size = meta["size"]
            if size is not None and size < len(rows):
                raise ValueError("Inconsistent MoySklad reference page size")
            next_expected = bool(meta.get("nextHref")) or (size is not None and len(rows) < size)
            if not next_expected and (size is not None or len(batch) < 100):
                return rows
            if not batch:
                raise ValueError("Incomplete MoySklad reference pages")


    async def get_all(self, path: str, **params: Any) -> list[dict[str, Any]]:
        delivery = path == "/entity/service" and params == {"filter": f"name={_DELIVERY_NAME};archived=false"}
        if delivery or (not params and path in _REFERENCE_LISTS):
            async def load():
                rows = await self._reference_pages(path, **params)
                if delivery and any(row.get("name") != _DELIVERY_NAME or row.get("archived")
                                    or coerce_uuid(row.get("id")) is None for row in rows):
                    raise ValueError("Invalid MoySklad delivery service")
                return rows

            return await self._references.read(("list", path), load,
                                               cacheable=lambda rows: len(rows) == 1 if delivery else bool(rows))

        # Only the attribute resolver may cache custom dictionaries, after checking their binding.
        if not params and path.startswith("/entity/customentity/") and coerce_uuid(path.removeprefix("/entity/customentity/")):
            return await self._reference_pages(path)

        rows, offset = [], 0
        while True:
            data = await self.get_page(path, offset=offset, **params)
            batch = data.get("rows", [])
            if not isinstance(batch, list): break
            rows.extend(row for row in batch if isinstance(row, dict))
            if len(batch) < 100: break
            offset += 100
        return rows


    async def _get_entity_by_id(self, entity_type: str, entity_id: UUID) -> dict[str, Any] | None:
        http_client = await self.client()
        try:
            response = await http_client.get(f"/entity/{entity_type}/{entity_id}")
            response.raise_for_status()

        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404: return None
            raise

        data = response.json()
        return data if isinstance(data, dict) else None


    async def _find_entity_by_external_code(self, entity_type: str, external_code: str) -> dict[str, Any] | None:
        async def lookup(**params):
            page = await self.get_page(f"/entity/{entity_type}", limit=100, **params)
            rows = page.get("rows") if isinstance(page, dict) else None
            meta = page.get("meta", {}) if isinstance(page, dict) else None
            if (not isinstance(rows, list) or "errors" in page
                    or any(not isinstance(row, dict) or not row.get("id") or "errors" in row for row in rows)
                    or not isinstance(meta, dict)):
                raise HTTPException(503, f"Invalid MoySklad {entity_type} lookup response")
            size = meta.get("size", len(rows))
            if type(size) is not int or size < len(rows) or meta.get("offset", 0) != 0:
                raise HTTPException(503, f"Invalid MoySklad {entity_type} lookup pagination")
            matches = [row for row in rows if optional_str(row.get("externalCode")) == external_code]
            if (len(rows) >= 100 or size > len(rows) or meta.get("nextHref")
                    or len({row.get("id") for row in matches}) > 1):
                if entity_type == "counterparty":
                    raise AmbiguousCounterpartyCode(matches)
                raise HTTPException(409, f"Ambiguous MoySklad {entity_type} external code; manual review required")
            return matches

        try:
            matches = await lookup(filter=f"externalCode={external_code}")
        except httpx.HTTPStatusError as exc:
            if entity_type == "counterparty" or exc.response.status_code != 400: raise
            logger.debug("MoySklad %s filter lookup failed: %s", entity_type, exc)
            matches = []

        if not matches:
            matches = await lookup(search=external_code)
        if matches: return matches[0]
        return None


    async def _create_entity(self, entity_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        http_client = await self.client()
        response = await http_client.post(f"/entity/{entity_type}", json=payload)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict): raise RuntimeError(f"MoySklad returned invalid {entity_type} create response")
        return data


    async def _update_entity(self, entity_type: str, entity_id: UUID, payload: dict[str, Any]) -> dict[str, Any]:
        http_client = await self.client()
        response = await http_client.put(f"/entity/{entity_type}/{entity_id}", json=payload)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict): raise RuntimeError(f"MoySklad returned invalid {entity_type} update response")
        return data


    async def aclose(self) -> None:
        async with self._lock:
            if self._client and not self._client.is_closed: await self._client.aclose()
            self._client = None
            self._references = ReferenceCache()
