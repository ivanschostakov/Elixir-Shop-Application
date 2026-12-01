"""Schedule deletion of the reaction commands and their bot replies."""

import sqlalchemy as sa
from alembic import op

revision = "8b2ca05fd310"
down_revision = "37ec58d6928a"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "community_telegram_command_cleanup",
        sa.Column("telegram_chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("telegram_message_id", sa.BigInteger(), primary_key=True),
        sa.Column("delete_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index(
        "ix_community_telegram_command_cleanup_delete_at", "community_telegram_command_cleanup", ["delete_at"],
    )


def downgrade():
    op.drop_table("community_telegram_command_cleanup")
