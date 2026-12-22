from decimal import Decimal

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.services.stock_visibility import CATALOG_SETTINGS_ID
from src.database.models import CatalogSettings


class FreeDeliverySettings(BaseModel):
    enabled: bool = True
    minimum_subtotal: Decimal = Field(default=Decimal("20000"), gt=0, le=1_000_000, decimal_places=2)

    @classmethod
    def from_row(cls, row: CatalogSettings | None) -> "FreeDeliverySettings":
        if row is None:
            return cls()
        return cls(enabled=row.free_delivery_enabled, minimum_subtotal=row.free_delivery_minimum)

    def applies(self, subtotal: Decimal, currency: str) -> bool:
        return self.enabled and currency == "RUB" and subtotal >= self.minimum_subtotal


async def get_free_delivery_settings(db: AsyncSession) -> FreeDeliverySettings:
    return FreeDeliverySettings.from_row(await db.get(CatalogSettings, CATALOG_SETTINGS_ID))


async def free_delivery_applies(db: AsyncSession, subtotal: Decimal, currency: str) -> bool:
    if currency != "RUB" or subtotal <= 0:
        return False
    return (await get_free_delivery_settings(db)).applies(subtotal, currency)
