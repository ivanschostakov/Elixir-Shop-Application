"""Configure free delivery above a merchandise subtotal."""

import sqlalchemy as sa
from alembic import op

revision = "847a5edbcb29"
down_revision = "79e42cabda13"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("catalog_settings", sa.Column("free_delivery_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("catalog_settings", sa.Column("free_delivery_minimum", sa.Numeric(9, 2), nullable=False, server_default="20000"))
    op.create_check_constraint(
        "ck_catalog_settings_free_delivery_minimum", "catalog_settings",
        "free_delivery_minimum > 0 AND free_delivery_minimum <= 1000000",
    )
    op.execute("INSERT INTO catalog_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")


def downgrade() -> None:
    op.drop_constraint("ck_catalog_settings_free_delivery_minimum", "catalog_settings", type_="check")
    op.drop_column("catalog_settings", "free_delivery_minimum")
    op.drop_column("catalog_settings", "free_delivery_enabled")
