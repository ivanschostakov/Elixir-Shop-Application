"""Persist authenticated checkout request keys independently of mutable baskets."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c6e841bf3d72"
down_revision = "ab31dc71e920"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "order_checkout_requests",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", sa.BigInteger(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("terms", postgresql.JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "request_id"),
        sa.UniqueConstraint("order_id"),
    )


def downgrade():
    op.drop_table("order_checkout_requests")
