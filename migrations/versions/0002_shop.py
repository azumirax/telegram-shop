"""تنظیمات مشترک و تاریخچهٔ مدیریت"""

from alembic import op
from sqlalchemy import text

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    db = op.get_bind()
    if db.scalar(text("SELECT to_regclass('phase2_saved.settings') IS NOT NULL")):
        for table in ("settings", "activity"):
            op.execute(f"ALTER TABLE phase2_saved.{table} SET SCHEMA shop")
        op.execute("DROP SCHEMA phase2_saved")
        return
    op.execute("""
        CREATE TABLE shop.settings (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
            shop_name varchar(40) NOT NULL CHECK (length(shop_name) >= 2),
            manager_id bigint, grants text[] NOT NULL DEFAULT '{}',
            appearance jsonb NOT NULL DEFAULT '{}'
        )
    """)
    op.execute("INSERT INTO shop.settings (shop_name) VALUES ('هما')")
    op.execute("""
        CREATE TABLE shop.activity (
            revision bigint PRIMARY KEY,
            at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            actor varchar(64) NOT NULL, role text NOT NULL,
            source text NOT NULL, kind text NOT NULL,
            previous text NOT NULL, current_value text NOT NULL,
            reason varchar(160) NOT NULL
        )
    """)


def downgrade() -> None:
    # نسخهٔ پایه به جدول‌ها نیاز ندارد. دادهٔ واقعی تا ارتقای مجدد محفوظ می‌ماند.
    if op.get_bind().scalar(text("SELECT revision FROM shop.settings")):
        op.execute("CREATE SCHEMA phase2_saved")
        for table in ("settings", "activity"):
            op.execute(f"ALTER TABLE shop.{table} SET SCHEMA phase2_saved")
    else:
        op.execute("DROP TABLE shop.activity, shop.settings")
