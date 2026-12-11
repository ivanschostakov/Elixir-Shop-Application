"""Promotions configured by shop administrators."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "78c31dfb9a02"
down_revision = "38a5166ec191"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("order_items", sa.Column("is_promotion_gift", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "checkout_promotions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("public_text", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("starts_at", sa.DateTime(timezone=True)),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("rules", JSONB(), nullable=False),
    )
    op.create_table(
        "checkout_promotion_uses",
        sa.Column("promotion_id", sa.BigInteger(), sa.ForeignKey("checkout_promotions.id"), primary_key=True),
        sa.Column("order_id", sa.BigInteger(), sa.ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("buyer_key", sa.String(60), nullable=False),
        sa.Column("gift_quantity", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("bonus_rubles", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_checkout_promotion_uses_buyer_key", "checkout_promotion_uses", ["buyer_key"])


def downgrade() -> None:
    op.drop_table("checkout_promotion_uses")
    op.drop_table("checkout_promotions")
    op.drop_column("order_items", "is_promotion_gift")
