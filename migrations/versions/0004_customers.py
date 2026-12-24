"""ثبت حداقلی حساب و سیاست‌های عضویت و احراز"""

from alembic import op
from sqlalchemy import text

revision = "0004"
down_revision = "0003"

_TABLES = ("customers", "phone_challenges", "rules", "rule_changes", "level_changes")


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase3_saved.customers') IS NOT NULL")
    ):
        for table in _TABLES:
            op.execute(f"ALTER TABLE phase3_saved.{table} SET SCHEMA shop")
        return
    op.execute("""
        CREATE TABLE shop.customers (
            user_id bigint PRIMARY KEY CHECK(user_id BETWEEN 1 AND 4503599627370495),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            phone_digest bytea UNIQUE CHECK(octet_length(phone_digest)=32),
            phone_suffix varchar(4) CHECK(phone_suffix ~ '^[0-9]{4}$'),
            verified_at timestamptz,
            full_at timestamptz,
            CHECK ((phone_digest IS NULL) = (phone_suffix IS NULL)),
            CHECK ((phone_digest IS NULL) = (verified_at IS NULL)),
            CHECK (full_at IS NULL OR (verified_at IS NOT NULL AND full_at >= verified_at))
        )
    """)
    op.execute("""
        CREATE TABLE shop.phone_challenges (
            user_id bigint NOT NULL REFERENCES shop.customers(user_id),
            message_id bigint NOT NULL,
            phone_digest bytea NOT NULL,
            phone_suffix varchar(4) NOT NULL,
            code_digest bytea,
            created_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            resend_at timestamptz NOT NULL,
            attempts_left int NOT NULL CHECK(attempts_left >= 0),
            state text NOT NULL CHECK (state IN
                ('sending','sent','unknown','rejected','closed','verified')),
            PRIMARY KEY (user_id,message_id)
        )
    """)
    op.execute("CREATE INDEX ON shop.phone_challenges (phone_digest,created_at)")
    op.execute("CREATE INDEX ON shop.phone_challenges (user_id,created_at)")
    op.execute("CREATE INDEX ON shop.phone_challenges (created_at)")
    op.execute("""
        CREATE TABLE shop.rules (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            revision bigint NOT NULL DEFAULT 0,
            value jsonb NOT NULL DEFAULT '{}'
        )
    """)
    op.execute("INSERT INTO shop.rules DEFAULT VALUES")
    op.execute("""
        CREATE TABLE shop.rule_changes (
            revision bigint PRIMARY KEY,
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            actor_id bigint NOT NULL,
            reason varchar(160) NOT NULL,
            previous jsonb NOT NULL,
            current_value jsonb NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE shop.level_changes (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id bigint NOT NULL REFERENCES shop.customers(user_id),
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            actor_id bigint NOT NULL,
            reason varchar(160) NOT NULL,
            upgraded boolean NOT NULL
        )
    """)


def downgrade() -> None:
    # Preserve the data across a code rollback, including a downgrade to base.
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    for table in _TABLES:
        op.execute(f"ALTER TABLE shop.{table} SET SCHEMA phase3_saved")
