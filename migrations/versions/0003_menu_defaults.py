"""Upgrade only the stored phase-two defaults. No schema changes."""

import json
from typing import Any

from alembic import op
from sqlalchemy import text

revision = "0003"
down_revision = "0002"

# Frozen at this release. Future edits to the catalog must not alter old upgrades.
_MESSAGES = {
    "services": (
        "فعلاً خدمتی برای سفارش نداریم. برای آشنایی با بخش\u200cهای فروشگاه، راهنما رو ببین.",
        "هنوز خدمتی برای سفارش در دسترس نیست.",
    ),
    "orders": (
        "وقتی خرید فعال بشه، فهرست سفارش\u200cها و وضعیت هر کدوم رو اینجا می\u200cبینی.\nفعلاً امکان ثبت سفارش وجود نداره.",
        "هنوز امکان ثبت سفارش وجود نداره. وقتی خرید فعال بشه، سفارش\u200cها و وضعیت هر کدوم رو اینجا می\u200cبینی.",
    ),
    "support": (
        "امکان ارسال درخواست پشتیبانی هنوز فعال نشده.\nبرای آشنایی با منوها، راهنما رو ببین.",
        "امکان ارسال درخواست پشتیبانی هنوز فعال نشده.",
    ),
    "guide": (
        "از «حساب کاربری» می\u200cتونی به افزایش موجودی و سفارش\u200cهات برسی.\nبرای رفتن به بخش دیگه از دکمه\u200cهای پایین استفاده کن. با «بازگشت» هم به صفحهٔ قبل می\u200cرسی.",
        "از «حساب کاربری» می\u200cتونی به افزایش موجودی و سفارش\u200cهات برسی.\nبرای رفتن به بخش دیگه از دکمه\u200cهای پایین استفاده کن. با «بازگشت» هم به صفحه قبل می\u200cرسی.",
    ),
}
_REASON = "به‌روزرسانی متن و رنگ پیش‌فرض منو (0003)"


def refresh(appearance: dict[str, Any]) -> tuple[str, str]:
    before, after = [], []
    for key in ("account", "topup"):
        button = appearance.get("buttons", {}).get(key)
        if button and button["color"] == "default":
            button["color"] = "primary"
            before.append(button["title"] + " · پیش‌فرض")
            after.append(button["title"] + " · آبی")
    for key, (old, new) in _MESSAGES.items():
        messages = appearance.get("messages", {})
        if messages.get(key) == {"plain": old, "html": old}:
            messages[key] = {"plain": new, "html": new}
            before.append(old)
            after.append(new)
    return "\n".join(before), "\n".join(after)


def upgrade() -> None:
    db = op.get_bind()
    row = db.execute(
        text(
            "SELECT revision, appearance FROM shop.settings WHERE singleton FOR UPDATE"
        )
    ).one()
    if db.scalar(
        text(
            "SELECT 1 FROM shop.activity WHERE source='system' AND reason=:reason LIMIT 1"
        ),
        {"reason": _REASON},
    ):
        return
    before, after = refresh(row.appearance)
    if not before:
        return
    db.execute(
        text("""
        UPDATE shop.settings SET appearance=CAST(:value AS jsonb), revision=revision+1
        WHERE singleton
    """),
        {"value": json.dumps(row.appearance)},
    )
    db.execute(
        text("""
        INSERT INTO shop.activity
            (revision, actor, role, source, kind, previous, current_value, reason)
        VALUES (:revision, 'به‌روزرسانی', 'system', 'system', 'appearance', :old, :new, :reason)
    """),
        {"revision": row.revision + 1, "old": before, "new": after, "reason": _REASON},
    )


def downgrade() -> None:
    # The old catalog supports the same fields. Preserve subsequent edits and audit.
    pass
