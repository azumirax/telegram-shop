"""پرداخت رسمی آزمایشی با رزرو، دفترکل و کلیدهای نسخه‌دار."""

from alembic import op
from sqlalchemy import text

revision = "0010"
down_revision = "0009"
_TABLES = ("signing_keys", "payments", "payment_checks", "payment_events")


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase3_saved.payments') IS NOT NULL")
    ):
        for table in _TABLES:
            op.execute(f"ALTER TABLE phase3_saved.{table} SET SCHEMA shop")
        for table in ("journal", "deposits"):
            op.execute(f"DROP POLICY real_only ON shop.{table}")
            op.execute(f"ALTER TABLE shop.{table} NO FORCE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE shop.{table} DISABLE ROW LEVEL SECURITY")
        return
    op.execute("""
        CREATE TABLE shop.signing_keys (
            id uuid PRIMARY KEY, kind text NOT NULL CHECK(kind IN ('return','webhook')),
            owner_id bigint NOT NULL, encrypted bytea NOT NULL CHECK(octet_length(encrypted)>28)
        )
    """)
    op.execute("""
        ALTER TABLE shop.providers
            ADD COLUMN return_id uuid REFERENCES shop.signing_keys(id),
            ADD COLUMN webhook_id uuid REFERENCES shop.signing_keys(id),
            ADD COLUMN template_count integer
    """)
    op.execute("""
        ALTER TABLE shop.deposits ADD COLUMN sandbox boolean NOT NULL DEFAULT false
        CHECK (NOT sandbox OR method='gateway')
    """)
    op.execute(
        "ALTER TABLE shop.journal ADD COLUMN sandbox boolean NOT NULL DEFAULT false"
    )
    op.execute("""
        CREATE TRIGGER permanent_mode BEFORE UPDATE OF sandbox ON shop.deposits
        FOR EACH ROW WHEN (OLD.sandbox IS DISTINCT FROM NEW.sandbox) EXECUTE FUNCTION shop.immutable()
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION shop.guard_journal() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE prev bigint;
        BEGIN
            PERFORM 1 FROM shop.customers WHERE user_id = NEW.user_id FOR UPDATE;
            SELECT balance_after INTO prev FROM shop.journal
                WHERE user_id = NEW.user_id AND sandbox = NEW.sandbox ORDER BY id DESC LIMIT 1;
            IF NOT EXISTS (SELECT 1 FROM shop.deposits
                WHERE id=NEW.deposit_id AND state='settled' AND sandbox=NEW.sandbox
                    AND user_id=NEW.user_id AND amount=NEW.amount)
            OR NEW.balance_after <> COALESCE(prev,0) + NEW.amount THEN
                RAISE EXCEPTION 'Unbalanced credit' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TABLE shop.payments (
            operation uuid PRIMARY KEY REFERENCES shop.deposits(id),
            key_id uuid NOT NULL REFERENCES shop.provider_keys(id),
            return_id uuid NOT NULL REFERENCES shop.signing_keys(id),
            webhook_id uuid NOT NULL REFERENCES shop.signing_keys(id),
            revision bigint NOT NULL, merchant varchar(64) NOT NULL,
            environment text NOT NULL CHECK(environment='sandbox'),
            path text NOT NULL, api_version text NOT NULL,
            request bytea NOT NULL, idempotency_key uuid NOT NULL UNIQUE,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            payment_id varchar(128) UNIQUE, checkout bytea,
            expected_rial bigint, received_rial bigint, remaining_rial bigint, expires_at timestamptz,
            result text NOT NULL DEFAULT 'unknown', flagged boolean NOT NULL DEFAULT false,
            checking uuid, lease_until timestamptz, retry_at timestamptz, checks bigint NOT NULL DEFAULT 0,
            next_check timestamptz DEFAULT clock_timestamp(),
            CHECK ((payment_id IS NULL) = (checkout IS NULL))
        )
    """)
    op.execute("CREATE INDEX ON shop.payments(next_check) WHERE next_check IS NOT NULL")
    op.execute("""
        CREATE TABLE shop.payment_checks (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            operation uuid NOT NULL REFERENCES shop.payments(operation),
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            result text NOT NULL, request_id varchar(255), expected_rial bigint, received_rial bigint
        )
    """)
    op.execute("""
        CREATE TABLE shop.payment_events (
            event_id varchar(160) PRIMARY KEY, kind varchar(96) NOT NULL,
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            signing_key uuid NOT NULL REFERENCES shop.signing_keys(id), digest bytea NOT NULL,
            payment_id varchar(128)
        )
    """)
    for table in ("payment_checks", "payment_events"):
        op.execute(f"""
            CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE OR TRUNCATE
            ON shop.{table} FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
        """)


def downgrade() -> None:
    # Older app versions don't filter sandbox entries. Hide them even from the
    # table owner (the application role is deliberately not a superuser).
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    for table in ("journal", "deposits"):
        op.execute(f"ALTER TABLE shop.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE shop.{table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY real_only ON shop.{table} USING (NOT sandbox)")
    for table in _TABLES:
        op.execute(f"ALTER TABLE shop.{table} SET SCHEMA phase3_saved")
