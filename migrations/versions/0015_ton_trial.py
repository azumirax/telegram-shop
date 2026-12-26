"""صف اعلان، سند اجرای شبیه‌ساز و ثبت بررسی بدون تغییر مالی."""

from alembic import op
from sqlalchemy import text

revision = "0015"
down_revision = "0014"
_TABLES = (
    "ton_simulated",
    "ton_reviews",
    "ton_notices",
    "ton_checks",
    "ton_risk",
    "ton_supply",
)


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase4_saved.ton_simulated') IS NOT NULL")
    ):
        for table in _TABLES:
            op.execute(f"ALTER TABLE phase4_saved.{table} SET SCHEMA shop")
        return
    op.execute("""
        CREATE TABLE shop.ton_simulated (
          payment_id uuid PRIMARY KEY REFERENCES shop.orders(payment_id),
          message bytea UNIQUE NOT NULL CHECK(octet_length(message)=32),
          fee bigint NOT NULL CHECK(fee>=0), submitted_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_reviews (
          tx bytea NOT NULL REFERENCES shop.ton_incoming, revision bigint NOT NULL CHECK(revision>0),
          actor bigint NOT NULL, decision text NOT NULL CHECK(decision IN ('pending','rejected')),
          reason text NOT NULL CHECK(length(btrim(reason)) BETWEEN 1 AND 160),
          evidence text NOT NULL CHECK(length(btrim(evidence)) BETWEEN 1 AND 80),
          at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(tx,revision)
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_notices (
          event text PRIMARY KEY, recipient bigint NOT NULL, kind text NOT NULL,
          reference text NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp(),
          available_at timestamptz NOT NULL DEFAULT clock_timestamp(), attempts int NOT NULL DEFAULT 0,
          state text NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','sending','sent','failed','unknown','skipped'))
        )
    """)
    op.execute("""
        CREATE INDEX ton_due ON shop.ton_notices(available_at) WHERE state IN ('queued','sending')
    """)
    op.execute("""
        CREATE TABLE shop.ton_checks (
          at timestamptz PRIMARY KEY DEFAULT clock_timestamp(), matched boolean NOT NULL,
          low_stock boolean NOT NULL, totals jsonb NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_supply (
          source bytea PRIMARY KEY REFERENCES shop.ton_stock(source),
          terms jsonb NOT NULL CHECK(jsonb_typeof(terms)='object')
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_risk (
          revision bigint PRIMARY KEY CHECK(revision>0), actor bigint NOT NULL,
          reason text NOT NULL CHECK(length(btrim(reason)) BETWEEN 1 AND 160),
          at timestamptz NOT NULL DEFAULT clock_timestamp(), value jsonb NOT NULL
        )
    """)
    for table in (
        "ton_simulated",
        "ton_reviews",
        "ton_checks",
        "ton_risk",
        "ton_supply",
    ):
        op.execute(f"""
            CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE OR TRUNCATE ON shop.{table}
            FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
        """)


def downgrade() -> None:
    if op.get_bind().scalar(
        text("""
            SELECT EXISTS(SELECT 1 FROM shop.ton_notices WHERE state IN ('sending','queued'))
                OR EXISTS(SELECT 1 FROM shop.orders WHERE state IN ('reserved','unknown'))
    """)
    ):
        raise RuntimeError("Outstanding TON operations require the active worker")
    op.execute("CREATE SCHEMA IF NOT EXISTS phase4_saved")
    for table in _TABLES:
        op.execute(f"ALTER TABLE shop.{table} SET SCHEMA phase4_saved")
