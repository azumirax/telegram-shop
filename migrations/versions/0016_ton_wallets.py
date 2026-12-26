"""Versioned public Testnet addresses. The existing receiver stays in place."""

from alembic import op
from sqlalchemy import text

revision = "0016"
down_revision = "0015"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE shop.ton_wallets (
            id uuid PRIMARY KEY, role text NOT NULL CHECK(role IN ('receive','sale')),
            address text NOT NULL CHECK(length(address)=48),
            account bytea UNIQUE NOT NULL CHECK(octet_length(account)=32),
            network integer NOT NULL DEFAULT -3 CHECK(network=-3)
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_proposals (
            id uuid PRIMARY KEY, actor bigint NOT NULL, revision bigint NOT NULL,
            role text NOT NULL CHECK(role IN ('receive','sale')),
            address text NOT NULL CHECK(length(address)=48), previous text,
            reason varchar(160) NOT NULL, challenge text NOT NULL UNIQUE,
            expires_at timestamptz NOT NULL, evidence jsonb
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_wallet_changes (
            revision bigint PRIMARY KEY CHECK(revision>0), proposal uuid NOT NULL UNIQUE,
            wallet uuid NOT NULL REFERENCES shop.ton_wallets, actor bigint NOT NULL,
            reason varchar(160) NOT NULL, previous text,
            challenge text NOT NULL, evidence jsonb NOT NULL,
            at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_observations (
            wallet uuid PRIMARY KEY REFERENCES shop.ton_wallets,
            checked_at timestamptz NOT NULL, failed boolean NOT NULL
        )
    """)
    op.execute("CREATE INDEX ton_wallet_invoices ON shop.ton_invoices(wallet,account)")
    for table in ("ton_wallets", "ton_wallet_changes"):
        op.execute(f"""
            CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE OR TRUNCATE ON shop.{table}
            FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
        """)


def downgrade() -> None:
    if op.get_bind().scalar(text("SELECT EXISTS(SELECT FROM shop.ton_wallet_changes)")):
        raise RuntimeError("Cannot drop wallet history or detach previous destinations")
    op.execute("DROP INDEX shop.ton_wallet_invoices")
    op.execute(
        "DROP TABLE shop.ton_observations, shop.ton_wallet_changes, shop.ton_proposals, shop.ton_wallets"
    )
