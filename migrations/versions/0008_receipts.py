"""حذف موعد محلی، نگهداری رسید مستقل از اعلان و حفاظت از تایید شماره."""

import html
import json
import re

from alembic import op
from sqlalchemy import text

revision = "0008"
down_revision = "0007"
_TABLES = (
    "receipts",
    "receipt_history",
    "receipt_delivery",
    "receipt_messages",
    "old_deadlines",
)


def _move(before: str, after: str) -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {before}.{table} SET SCHEMA {after}")


def _guard(old: bool) -> None:
    deadline = ",OLD.expires_at" if old else ""
    op.execute(f"""
        CREATE OR REPLACE FUNCTION shop.check_settlement() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='UPDATE' AND (
                OLD.state IN ('settled','expired','rejected') OR
                (OLD.id,OLD.user_id,OLD.amount,OLD.method,OLD.created_at{deadline},
                 OLD.policy_revision,OLD.daily_limit,OLD.destination)
                IS DISTINCT FROM
                (NEW.id,NEW.user_id,NEW.amount,NEW.method,NEW.created_at{deadline.replace("OLD", "NEW")},
                 NEW.policy_revision,NEW.daily_limit,NEW.destination)
            ) THEN
                RAISE EXCEPTION 'Immutable deposit' USING ERRCODE='23514';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM shop.deposit_events WHERE deposit_id=NEW.id AND state=NEW.state)
            OR (NEW.state='settled' AND NOT EXISTS
                (SELECT 1 FROM shop.journal WHERE deposit_id=NEW.id)) THEN
                RAISE EXCEPTION 'Missing posting' USING ERRCODE='23514';
            END IF;
            RETURN NULL;
        END $$
    """)


_PANEL = {
    "title": "پنل وب فروشگاه",
    "emoji": "",
    "custom_emoji_id": "",
    "color": "default",
    "group": "admin",
    "row": 2,
    "position": 1,
    "visible": True,
}
_LEGACY = (
    "welcome",
    "services",
    "account",
    "topup",
    "orders",
    "support",
    "invite",
    "guide",
    "kyc_intro",
    "kyc_privacy",
    "kyc_card",
    "kyc_pledge",
    "kyc_pledge_text",
    "kyc_proof",
    "kyc_video",
    "kyc_statement",
    "kyc_pan",
    "kyc_review",
    "kyc_received",
    "kyc_ending",
    "kyc_edit",
    "kyc_bad_photo",
    "kyc_bad_video",
    "kyc_bad_pan",
    "kyc_save_error",
    "kyc_resume",
    "kyc_discard",
    "kyc_cancelled",
    "kyc_expired",
    "kyc_pending",
    "kyc_unknown",
    "kyc_correction",
    "kyc_rejected",
    "kyc_approved",
    "kyc_off",
)
_OLD_SUPPORT = "برای پیگیری پرداخت یا تغییر شماره با پشتیبانی در تماس باش."
_SUPPORT = "برای پیگیری پرداخت یا دریافت راهنمایی با پشتیبانی در تماس باش."


def _preferences(restoring: bool) -> None:
    db = op.get_bind()
    data = db.scalar(
        text("SELECT appearance FROM shop.settings WHERE singleton FOR UPDATE")
    )
    if restoring:
        saved = db.execute(text("SELECT * FROM phase3_saved.payment_preferences")).one()
        # Preserve changes made on a prior release. Never reactivate a revoked grant.
        if data.get("buttons"):
            for group in ("buttons", "messages"):
                for key, val in saved.appearance.get(group, {}).items():
                    if data[group].get(key) == saved.compatible.get(group, {}).get(key):
                        data[group][key] = val
        db.execute(
            text("""UPDATE shop.rules SET value=CAST(:data AS jsonb)
             WHERE singleton AND revision=:version"""),
            {"data": json.dumps(saved.rules), "version": saved.version},
        )
        op.execute("DROP TABLE phase3_saved.payment_preferences")
    messages = data.get("messages", {})
    if messages.get("support") == {"plain": _OLD_SUPPORT, "html": _OLD_SUPPORT}:
        messages["support"] = {"plain": _SUPPORT, "html": _SUPPORT}
    buttons = data.get("buttons", {})
    if buttons.get("history", {}).get("title") == "گردش کیف پول":
        buttons["history"]["title"] = "سوابق واریز"
    if buttons.get("panel") == _PANEL and not any(
        (v["group"], v["row"], v["position"]) == ("admin", 5, 1)
        for v in buttons.values()
    ):
        buttons["panel"]["row"] = 5
    db.execute(
        text(
            "UPDATE shop.settings SET appearance=CAST(:data AS jsonb) WHERE singleton"
        ),
        {"data": json.dumps(data)},
    )


def _backup_preferences() -> None:
    db = op.get_bind()
    data = db.scalar(
        text("SELECT appearance FROM shop.settings WHERE singleton FOR UPDATE")
    )
    if "buttons" in data:
        data["buttons"] = {
            k: v
            for k, v in data["buttons"].items()
            if v["group"]
            not in {"editor_tools", "labels", "menus", "finance", "settings"}
            and k not in {"manual_credit", "receipt_queue", "settings", "channel"}
        }
        data["messages"] = {k: v for k, v in data["messages"].items() if k in _LEGACY}
        for m in data["messages"].values():
            if m.pop("custom_plain", False):
                m["plain"] = html.unescape(re.sub("<[^>]*>", "", m["html"]))
    op.execute("""CREATE TABLE phase3_saved.payment_preferences AS
        SELECT s.appearance, s.appearance AS compatible,r.revision AS version,r.value AS rules
        FROM shop.settings s CROSS JOIN shop.rules r WHERE s.singleton AND r.singleton""")
    for stmt in (
        "UPDATE shop.settings SET appearance=",
        "UPDATE phase3_saved.payment_preferences SET compatible=",
    ):
        db.execute(text(stmt + "CAST(:data AS jsonb)"), {"data": json.dumps(data)})


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION shop.protect_verified() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (OLD.verified_at IS NOT NULL AND
                (OLD.user_id,OLD.phone_digest,OLD.phone_encrypted,OLD.phone_suffix,OLD.verified_at)
                IS DISTINCT FROM
                (NEW.user_id,NEW.phone_digest,NEW.phone_encrypted,NEW.phone_suffix,NEW.verified_at))
                OR (OLD.full_at IS NOT NULL AND NEW.full_at IS DISTINCT FROM OLD.full_at)
            THEN RAISE EXCEPTION 'Verified identity is final' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER preserve_identity BEFORE UPDATE ON shop.customers
        FOR EACH ROW EXECUTE FUNCTION shop.protect_verified()
    """)
    restoring = op.get_bind().scalar(
        text("SELECT to_regclass('phase3_saved.receipts') IS NOT NULL")
    )
    if restoring:
        _move("phase3_saved", "shop")
    else:
        op.execute(
            "CREATE TABLE shop.old_deadlines(id uuid PRIMARY KEY, deadline timestamptz NOT NULL)"
        )
    op.execute("""
        INSERT INTO shop.old_deadlines SELECT id,expires_at FROM shop.deposits
        WHERE isfinite(expires_at) ON CONFLICT DO NOTHING
    """)
    _guard(False)
    op.execute("ALTER TABLE shop.deposits DROP COLUMN expires_at")
    op.execute("CREATE INDEX deposits_status ON shop.deposits(state,created_at)")
    op.execute("""
        UPDATE shop.rules SET value=(value-'invoice_minutes'-'notify_owner') ||
          jsonb_build_object('notify_reviewers',COALESCE(value->'notify_reviewers',value->'notify_owner','true'::jsonb))
    """)
    _preferences(bool(restoring))
    if restoring:
        return
    op.execute("""
        CREATE TABLE shop.receipts(
            deposit_id uuid PRIMARY KEY REFERENCES shop.deposits(id),
            file_key bytea UNIQUE CHECK(octet_length(file_key)=32),
            content_key bytea UNIQUE CHECK(octet_length(content_key)=32),
            file_encrypted bytea,
            image bytea,
            received_at timestamptz,
            revision int NOT NULL DEFAULT 1,
            issue boolean NOT NULL DEFAULT false,
            issue_reason varchar(160) NOT NULL DEFAULT '',
            CHECK((file_key IS NULL)=(image IS NULL) AND (file_encrypted IS NULL)=(image IS NULL)
                AND (content_key IS NULL)=(image IS NULL) AND (received_at IS NULL)=(image IS NULL))
        )
    """)
    op.execute("""
        CREATE TABLE shop.receipt_history(
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            deposit_id uuid NOT NULL REFERENCES shop.deposits(id),
            revision int NOT NULL, actor_id bigint NOT NULL,
            event text NOT NULL,reason varchar(160) NOT NULL,
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            related_id uuid REFERENCES shop.deposits(id),bank_amount bigint,bank_ref bytea,
            UNIQUE(deposit_id,revision)
        )
    """)
    op.execute("""
        CREATE TRIGGER protect_receipt_history BEFORE UPDATE OR DELETE OR TRUNCATE
        ON shop.receipt_history FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
    """)
    op.execute("""
        CREATE TABLE shop.receipt_delivery(
            deposit_id uuid NOT NULL REFERENCES shop.deposits(id),
            actor_id bigint NOT NULL,
            state text NOT NULL DEFAULT 'queued',
            available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(deposit_id,actor_id)
        )
    """)
    op.execute("""
        CREATE TABLE shop.receipt_messages(
            deposit_id uuid NOT NULL REFERENCES shop.deposits(id),
            actor_id bigint NOT NULL, message_id bigint NOT NULL,
            revision int NOT NULL, available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(actor_id,message_id)
        )
    """)
    op.execute("CREATE INDEX ON shop.receipt_messages(deposit_id)")
    op.execute(
        "CREATE INDEX ON shop.receipt_delivery(available_at) WHERE state='queued'"
    )


def downgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    _backup_preferences()
    op.execute("DROP TRIGGER preserve_identity ON shop.customers")
    op.execute("DROP FUNCTION shop.protect_verified()")
    op.execute("DROP INDEX shop.deposits_status")
    op.execute(
        "ALTER TABLE shop.deposits ADD COLUMN expires_at timestamptz NOT NULL DEFAULT 'infinity'"
    )
    # Retain the historical deadline only for closed records, never revive a deadline on an open transfer.
    op.execute("ALTER TABLE shop.deposits DISABLE TRIGGER require_posting")
    op.execute("""
        UPDATE shop.deposits d SET expires_at=t.deadline FROM shop.old_deadlines t
        WHERE d.id=t.id AND d.state IN ('expired','rejected','settled')
    """)
    op.execute("ALTER TABLE shop.deposits ENABLE TRIGGER require_posting")
    _guard(True)
    op.execute("""
        UPDATE shop.rules SET value=(value-'notify_reviewers')||
            jsonb_build_object('notify_owner',false,'invoice_minutes',1440,'methods','[]'::jsonb)
    """)
    op.execute("""
        UPDATE shop.settings SET grants=array_remove(array_remove(grants,'receipt.review'),'wallet.credit')
    """)
    _move("shop", "phase3_saved")
