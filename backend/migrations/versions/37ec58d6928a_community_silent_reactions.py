"""Let Telegram authors suppress notifications for reactions from the app."""

import sqlalchemy as sa
from alembic import op

revision = "37ec58d6928a"
down_revision = "e7f952c04e83"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "community_authors",
        sa.Column("app_reactions_disabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade():
    op.drop_column("community_authors", "app_reactions_disabled")
