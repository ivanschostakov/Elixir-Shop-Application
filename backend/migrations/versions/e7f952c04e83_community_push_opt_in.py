"""Require an explicit opt-in for community push notifications."""

import sqlalchemy as sa
from alembic import op

revision = "e7f952c04e83"
down_revision = "c6e841bf3d72"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("community_notification_mutes", sa.Column("muted", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade():
    op.execute("DELETE FROM community_notification_mutes WHERE topic_id IS NULL AND muted IS FALSE")
    op.drop_column("community_notification_mutes", "muted")
