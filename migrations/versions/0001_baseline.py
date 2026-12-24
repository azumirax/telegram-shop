"""ثبت نقطه آغاز طرح پیش از افزودن جدول‌های محصول."""

from alembic import op
from sqlalchemy.schema import CreateSchema, DropSchema

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute(CreateSchema("shop"))


def downgrade() -> None:
    op.execute(DropSchema("shop"))
