"""مدارک نسخه‌دار فرگمنت. همه گردش‌های مالی روی سفارش و دفترکل موجود هستند."""

from alembic import op
from sqlalchemy import text

revision = "0018"
down_revision = "0017"
_TABLES = ("fragment_intents", "fragment_policy", "fragment_sales", "fragment_audit")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE shop.fragment_intents (
            payment_id uuid NOT NULL, phase text NOT NULL CHECK(phase IN ('requested','identified')),
            customer bigint NOT NULL REFERENCES shop.customers(user_id),
            data bytea NOT NULL, reference bytea UNIQUE, at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(payment_id,phase), CHECK((phase='identified')=(reference IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE TABLE shop.fragment_policy (
            revision bigint PRIMARY KEY CHECK(revision>0), actor bigint NOT NULL,
            value jsonb NOT NULL, paused boolean NOT NULL, cause text NOT NULL,
            action text NOT NULL, reason varchar(160) NOT NULL,
            at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE shop.fragment_sales (
            order_id uuid PRIMARY KEY, sandbox boolean NOT NULL CHECK(sandbox),
            wallet uuid NOT NULL, revision bigint NOT NULL REFERENCES shop.fragment_policy,
            invoice bytea NOT NULL, reference bytea UNIQUE NOT NULL,
            recipient text NOT NULL CHECK(recipient IN ('demo_self','demo_user','demo_channel')),
            amount bigint NOT NULL CHECK(amount>0), winners integer CHECK(winners>0),
            nano bigint NOT NULL CHECK(nano>0), fee_reserve bigint NOT NULL CHECK(fee_reserve>=0),
            fee_estimate bigint NOT NULL CHECK(fee_estimate BETWEEN 0 AND fee_reserve),
            replacement bigint NOT NULL CHECK(replacement>0),
            FOREIGN KEY(order_id,sandbox) REFERENCES shop.orders(id,sandbox)
        )
    """)
    op.execute("CREATE INDEX ON shop.fragment_sales(wallet)")
    op.execute("""
        CREATE TABLE shop.fragment_audit (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, order_id uuid REFERENCES shop.fragment_sales,
            actor bigint NOT NULL, reason text NOT NULL, detail jsonb NOT NULL DEFAULT '{}',
            at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("CREATE INDEX ON shop.fragment_audit(order_id,id)")
    op.execute("""
        CREATE UNIQUE INDEX fragment_decision ON shop.fragment_audit(order_id)
        WHERE reason IN ('approved','declined')
    """)
    op.execute("""
        CREATE UNIQUE INDEX fragment_seqno ON shop.order_events((detail->>'fragment_wallet'), (detail->>'seqno'))
        WHERE state='unknown' AND detail ? 'fragment_wallet'
    """)
    for table in _TABLES:
        op.execute(f"""
            CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE OR TRUNCATE ON shop.{table}
            FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
        """)


def downgrade() -> None:
    for table in _TABLES:
        if op.get_bind().scalar(text(f"SELECT EXISTS(SELECT FROM shop.{table})")):
            raise RuntimeError("Cannot discard fragment history")
    op.execute("DROP INDEX shop.fragment_seqno")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE shop.{table}")
