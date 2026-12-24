"""پیش‌فرض پیام‌های فاز سوم و صف پایدار اطلاع‌رسانی"""

import json
from typing import Any

from alembic import op
from sqlalchemy import text

revision = "0006"
down_revision = "0005"

_MESSAGES = {
    "guide": (
        "از «حساب کاربری» می‌تونی به افزایش موجودی و سفارش‌هات برسی.\nبرای رفتن به بخش دیگه از دکمه‌های پایین استفاده کن. با «بازگشت» هم به صفحه قبل می‌رسی.",
        "برای شارژ کیف پول، از کیبورد پایین «افزایش موجودی» رو بزن.\nبرای رفتن به بخش دیگه از دکمه‌های پایین استفاده کن. با «بازگشت» هم به صفحه قبل می‌رسی.",
    ),
    "account": (
        "نمایش اطلاعات حساب و موجودی هنوز فعال نیست.\nبرای دیدن وضعیت هر بخش، روی دکمه‌اش بزن.",
        "👤 حساب کاربری",
    ),
    "support": (
        "امکان ارسال درخواست پشتیبانی هنوز فعال نشده.",
        "برای پیگیری پرداخت یا تغییر شماره با پشتیبانی در تماس باش.",
    ),
}
_REASON = "به‌روزرسانی پیش‌فرض حساب و راهنما (0006)"


def defaults(data: dict[str, Any]) -> tuple[str, str]:
    before, after = [], []
    for key, (old, new) in _MESSAGES.items():
        messages = data.get("messages", {})
        if messages.get(key) == {"plain": old, "html": old}:
            messages[key] = {"plain": new, "html": new}
            before.append(old)
            after.append(new)
    return "\n".join(before), "\n".join(after)


def upgrade() -> None:
    db = op.get_bind()
    for table in ("customers", "phone_challenges"):
        op.execute(
            f"ALTER TABLE shop.{table} ADD COLUMN IF NOT EXISTS phone_encrypted bytea"
        )
    op.execute("""
        UPDATE shop.rules SET value = value - 'phone_limit'
        WHERE value->'phone_limit' = 'null'::jsonb
    """)
    op.execute("""
        UPDATE shop.rules SET value = value - 'full_limit'
        WHERE value->'full_limit' = 'null'::jsonb
    """)
    if db.scalar(text("SELECT to_regclass('phase3_saved.notifications') IS NOT NULL")):
        op.execute("ALTER TABLE phase3_saved.notifications SET SCHEMA shop")
        # Restore only the new groups. Do not lose edits made while running phase two.
        op.execute("""
            UPDATE shop.settings SET appearance=jsonb_set(appearance,'{buttons}',
                (appearance->'buttons') || (SELECT data FROM phase3_saved.buttons))
            WHERE singleton AND appearance ? 'buttons'
        """)
        op.execute("DROP TABLE phase3_saved.buttons")
        return
    op.execute("""
        CREATE TABLE shop.notifications (
            event_id bigint PRIMARY KEY REFERENCES shop.deposit_events(id),
            state text NOT NULL DEFAULT 'queued'
                CHECK(state IN ('queued','sending','sent','failed','unknown','skipped')),
            available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            attempts int NOT NULL DEFAULT 0
        )
    """)
    op.execute("CREATE INDEX ON shop.notifications (available_at) WHERE state='queued'")
    row = db.execute(
        text("SELECT revision,appearance FROM shop.settings WHERE singleton FOR UPDATE")
    ).one()
    before, after = defaults(row.appearance)
    if not before:
        return
    db.execute(
        text("""
        UPDATE shop.settings SET appearance=CAST(:data AS jsonb),revision=revision+1
        WHERE singleton
    """),
        {"data": json.dumps(row.appearance)},
    )
    db.execute(
        text("""
        INSERT INTO shop.activity(revision,actor,role,source,kind,previous,current_value,reason)
        VALUES (:revision,'استقرار','system','system','appearance',:old,:new,:reason)
    """),
        {"revision": row.revision + 1, "old": before, "new": after, "reason": _REASON},
    )


def downgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    op.execute("ALTER TABLE shop.notifications SET SCHEMA phase3_saved")
    op.execute("""
        CREATE TABLE phase3_saved.buttons AS SELECT
            COALESCE(jsonb_object_agg(key,value),'{}'::jsonb) AS data
        FROM shop.settings, jsonb_each(appearance->'buttons')
        WHERE value->>'group' IN ('identity','payments')
    """)
    op.execute("""
        UPDATE shop.settings SET appearance=jsonb_set(appearance,'{buttons}',
            (appearance->'buttons') - ARRAY(SELECT jsonb_object_keys(data) FROM phase3_saved.buttons))
        WHERE singleton AND appearance ? 'buttons'
    """)
