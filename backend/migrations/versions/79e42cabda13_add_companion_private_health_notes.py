"""Add encrypted medical notes to the companion profile."""

from alembic import op
import sqlalchemy as sa

revision = "79e42cabda13"
down_revision = "78c31dfb9a02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ai_companion_profiles", sa.Column("private_health_notes", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("ai_companion_profiles", "private_health_notes")
