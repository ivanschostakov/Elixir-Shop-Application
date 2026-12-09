"""Reserve personal promo codes before writing them to MoySklad."""

import sqlalchemy as sa
from alembic import op

revision = "38a5166ec191"
down_revision = "1fcbe9980c8d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "personal_promo_claims",
        sa.Column("code_key", sa.String(32), primary_key=True),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("counterparty_id", sa.Uuid(), nullable=False, unique=True),
    )


def downgrade() -> None:
    op.drop_table("personal_promo_claims")
