from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base
from src.database.mixins import IdPkMixin, TimestampMixin


class CheckoutPromotion(Base, IdPkMixin, TimestampMixin):
    __tablename__ = "checkout_promotions"

    title: Mapped[str] = mapped_column(String(120))
    public_text: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    priority: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rules: Mapped[dict[str, Any]] = mapped_column(JSONB)


class CheckoutPromotionUse(Base):
    __tablename__ = "checkout_promotion_uses"

    promotion_id: Mapped[int] = mapped_column(ForeignKey("checkout_promotions.id"), primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    buyer_key: Mapped[str] = mapped_column(String(60), index=True)
    gift_quantity: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    bonus_rubles: Mapped[int] = mapped_column(Integer, server_default=text("0"))
