"""Store the customer-facing number of the linked MoySklad order."""

import sqlalchemy as sa
from alembic import op

revision = "46f3d8a7c921"
down_revision = "8b2ca05fd310"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("orders", sa.Column("moysklad_customerorder_number", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("orders", "moysklad_customerorder_number")
