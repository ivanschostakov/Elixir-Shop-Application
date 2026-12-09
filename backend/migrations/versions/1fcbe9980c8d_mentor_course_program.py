"""Persist the mentor course questionnaire separately from shared AI context."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "1fcbe9980c8d"
down_revision = "ab490df11702"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ai_companion_profiles", sa.Column("course_program", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True))


def downgrade():
    op.drop_column("ai_companion_profiles", "course_program")
