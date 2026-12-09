from uuid import UUID

from sqlalchemy import String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class PersonalPromoClaim(Base):
    __tablename__ = "personal_promo_claims"

    code_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    counterparty_id: Mapped[UUID] = mapped_column(Uuid, nullable=False, unique=True)
