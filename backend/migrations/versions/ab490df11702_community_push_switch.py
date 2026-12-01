"""Expose the global community push switch, initially off."""

from alembic import op
import sqlalchemy as sa

revision = "ab490df11702"
down_revision = "46f3d8a7c921"
branch_labels = None
depends_on = None


def upgrade():
    op.get_bind().execute(
        sa.text("""
            INSERT INTO admin_marketing_automations (code, name_ru, name_en, is_enabled)
            VALUES (:code, :name_ru, :name_en, FALSE)
            ON CONFLICT (code) DO NOTHING
        """),
        {"code": "community_push", "name_ru": "Уведомления из «Нашей группы»", "name_en": "Community notifications"},
    )


def downgrade():
    op.execute("DELETE FROM admin_marketing_automations WHERE code = 'community_push'")
