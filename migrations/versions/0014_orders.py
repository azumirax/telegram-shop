"""موتور سفارش، دارایی فروشگاه و منابع مستقل اسناد کیف پول."""

from alembic import op
from sqlalchemy import text

revision = "0014"
down_revision = "0013"
_TABLES = (
    "ton_settings",
    "orders",
    "order_events",
    "order_results",
    "ton_stock",
    "ton_sales",
    "ton_invoices",
    "ton_incoming",
    "ton_cursors",
)


def _ledger(extended: bool) -> None:
    sources = (
        """
        OR EXISTS (SELECT 1 FROM shop.orders o JOIN shop.order_results r ON o.id=r.order_id
            WHERE o.id=NEW.order_id AND o.state='delivered' AND o.total=-NEW.amount
              AND o.user_id=NEW.user_id AND o.sandbox=NEW.sandbox)
        OR EXISTS (SELECT 1 FROM shop.ton_invoices i JOIN shop.ton_incoming t ON t.invoice_id=i.id
            WHERE i.id=NEW.ton_invoice_id AND t.outcome='credited' AND i.amount=NEW.amount
              AND i.user_id=NEW.user_id AND i.sandbox=NEW.sandbox)
    """
        if extended
        else ""
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION shop.guard_journal() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE prev bigint;
        BEGIN
            PERFORM 1 FROM shop.customers WHERE user_id=NEW.user_id FOR UPDATE;
            SELECT balance_after INTO prev FROM shop.journal
                WHERE user_id=NEW.user_id AND sandbox=NEW.sandbox ORDER BY id DESC LIMIT 1;
            IF NOT (EXISTS (SELECT 1 FROM shop.deposits WHERE id=NEW.deposit_id
                  AND state='settled' AND sandbox=NEW.sandbox
                  AND user_id=NEW.user_id AND amount=NEW.amount)
                  {sources})
               OR NEW.balance_after <> COALESCE(prev,0) + NEW.amount THEN
                RAISE EXCEPTION 'Unbalanced posting' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)


def _tables() -> None:
    op.execute("""
        CREATE TABLE shop.ton_settings (
            revision bigint PRIMARY KEY CHECK(revision>0), actor_id bigint NOT NULL,
            actor_role varchar(8) NOT NULL CHECK(actor_role IN ('owner','manager')),
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            reason varchar(160) NOT NULL CHECK(length(btrim(reason))>0), value jsonb NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE shop.orders (
            id uuid PRIMARY KEY, user_id bigint NOT NULL REFERENCES shop.customers(user_id),
            sandbox boolean NOT NULL, service text NOT NULL, total bigint NOT NULL CHECK(total>0),
            payment_id uuid NOT NULL UNIQUE, created_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL CHECK(expires_at>created_at),
            state text NOT NULL DEFAULT 'quoted' CHECK(state IN
                ('quoted','reserved','unknown','delivered','failed','cancelled','expired')),
            UNIQUE(id,sandbox)
        )
    """)
    op.execute("CREATE INDEX ON shop.orders(user_id,sandbox,state)")
    op.execute(
        "CREATE INDEX ON shop.orders(state,created_at) WHERE state IN ('reserved','unknown')"
    )
    op.execute("""
        CREATE TABLE shop.order_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, order_id uuid NOT NULL REFERENCES shop.orders,
            at timestamptz NOT NULL DEFAULT clock_timestamp(), state text NOT NULL,
            reason varchar(80) NOT NULL, reference bytea UNIQUE, detail jsonb NOT NULL DEFAULT '{}',
            UNIQUE(order_id,state)
        )
    """)
    op.execute("""
        CREATE TABLE shop.order_results (
            order_id uuid PRIMARY KEY REFERENCES shop.orders, receipt bytea UNIQUE,
            cost bigint NOT NULL CHECK(cost>=0), fee bigint NOT NULL CHECK(fee>=0),
            profit bigint NOT NULL, fee_units bigint NOT NULL CHECK(fee_units>=0),
            at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_stock (
            source bytea PRIMARY KEY CHECK(octet_length(source)=32),
            wallet uuid NOT NULL, sandbox boolean NOT NULL CHECK(sandbox),
            nano bigint NOT NULL CHECK(nano>0), cost bigint NOT NULL CHECK(cost>0),
            actor_id bigint NOT NULL, reason varchar(160) NOT NULL CHECK(length(btrim(reason))>0),
            at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_sales (
            order_id uuid PRIMARY KEY, sandbox boolean NOT NULL CHECK(sandbox),
            wallet uuid NOT NULL, revision bigint NOT NULL REFERENCES shop.ton_settings,
            nano bigint NOT NULL CHECK(nano>0), fee_reserve bigint NOT NULL CHECK(fee_reserve>=0),
            destination bytea NOT NULL CHECK(octet_length(destination)>28), quote jsonb NOT NULL,
            FOREIGN KEY(order_id,sandbox) REFERENCES shop.orders(id,sandbox)
        )
    """)
    op.execute("""
        CREATE TABLE shop.ton_invoices (
            id uuid PRIMARY KEY, sandbox boolean NOT NULL CHECK(sandbox),
            user_id bigint NOT NULL REFERENCES shop.customers(user_id),
            wallet uuid NOT NULL, revision bigint NOT NULL REFERENCES shop.ton_settings,
            memo varchar(40) NOT NULL UNIQUE, account bytea NOT NULL CHECK(octet_length(account)=32),
            nano bigint NOT NULL CHECK(nano>0), amount bigint NOT NULL CHECK(amount>0),
            created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL CHECK(expires_at>created_at),
            rates jsonb NOT NULL
        )
    """)
    op.execute("CREATE INDEX ON shop.ton_invoices(user_id,created_at DESC)")
    op.execute("""
        CREATE TABLE shop.ton_incoming (
            tx bytea PRIMARY KEY CHECK(octet_length(tx)=32), wallet uuid NOT NULL,
            position bigint NOT NULL CHECK(position>0), UNIQUE(wallet,position),
            invoice_id uuid REFERENCES shop.ton_invoices, nano bigint NOT NULL CHECK(nano>0),
            received_at timestamptz NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp(),
            outcome text NOT NULL CHECK(outcome IN
                ('credited','memo','amount','late','early','destination','duplicate','invalid')),
            CHECK(outcome<>'credited' OR invoice_id IS NOT NULL)
        )
    """)
    op.execute(
        "CREATE UNIQUE INDEX single_credit ON shop.ton_incoming(invoice_id) WHERE outcome='credited'"
    )
    op.execute(
        "CREATE INDEX ON shop.ton_incoming(invoice_id) WHERE invoice_id IS NOT NULL"
    )
    op.execute("""
        CREATE TABLE shop.ton_cursors (
            tx bytea NOT NULL REFERENCES shop.ton_incoming(tx),
            wallet uuid PRIMARY KEY, position bigint NOT NULL CHECK(position>0)
        )
    """)
    for table in _TABLES:
        if table in {"orders", "ton_cursors"}:
            continue
        op.execute(f"""
            CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE OR TRUNCATE ON shop.{table}
            FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
        """)
    op.execute("""
        CREATE TRIGGER protect_orders BEFORE DELETE OR TRUNCATE ON shop.orders
        FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
    """)
    op.execute("""
        CREATE TRIGGER lock_terms BEFORE UPDATE OF id,user_id,sandbox,service,total,payment_id,
        created_at,expires_at ON shop.orders FOR EACH ROW EXECUTE FUNCTION shop.immutable()
    """)


def _guards() -> None:
    op.execute("""
        CREATE FUNCTION shop.guard_order() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (TG_OP='INSERT' AND NEW.state<>'quoted')
            OR (TG_OP='UPDATE' AND NOT (
                (OLD.state='quoted' AND NEW.state IN ('cancelled','expired','reserved')) OR
                (OLD.state='reserved' AND NEW.state IN ('unknown','failed')) OR
                (OLD.state='unknown' AND NEW.state IN ('delivered','failed'))
            ))
            OR NOT EXISTS (SELECT 1 FROM shop.order_events WHERE order_id=NEW.id AND state=NEW.state)
            OR (NEW.state IN ('delivered','failed') AND NOT EXISTS (
                SELECT 1 FROM shop.order_results r WHERE r.order_id=NEW.id AND
                CASE WHEN NEW.state='delivered'
                THEN r.receipt IS NOT NULL AND r.profit=NEW.total-r.cost-r.fee
                  AND EXISTS (SELECT 1 FROM shop.journal WHERE order_id=NEW.id)
                ELSE r.cost=0 AND r.profit=-r.fee END
            )) THEN
                RAISE EXCEPTION 'Invalid order transition' USING ERRCODE='23514';
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER require_order_event AFTER INSERT OR UPDATE ON shop.orders
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION shop.guard_order()
    """)
    op.execute("""
        CREATE FUNCTION shop.guard_incoming() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.outcome='credited' AND NOT EXISTS (
                SELECT 1 FROM shop.ton_invoices i JOIN shop.journal j ON j.ton_invoice_id=i.id
                WHERE i.id=NEW.invoice_id AND i.nano=NEW.nano AND i.wallet=NEW.wallet
                    AND NEW.received_at>=i.created_at AND NEW.received_at<i.expires_at
            ) THEN
                RAISE EXCEPTION 'Invalid TON credit' USING ERRCODE='23514';
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER require_credit AFTER INSERT ON shop.ton_incoming
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION shop.guard_incoming()
    """)


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase4_saved.orders') IS NOT NULL")
    ):
        for table in _TABLES:
            op.execute(f"ALTER TABLE phase4_saved.{table} SET SCHEMA shop")
    else:
        _tables()
    op.execute("""
        ALTER TABLE shop.journal DROP CONSTRAINT journal_amount_check,
            ALTER COLUMN deposit_id DROP NOT NULL,
            ADD COLUMN order_id uuid UNIQUE REFERENCES shop.orders,
            ADD COLUMN ton_invoice_id uuid UNIQUE REFERENCES shop.ton_invoices,
            ADD CONSTRAINT signed_source CHECK (
              num_nonnulls(deposit_id,order_id,ton_invoice_id)=1 AND
              CASE WHEN order_id IS NULL THEN amount>0 ELSE amount<0 END)
    """)
    _ledger(True)
    _guards()


def downgrade() -> None:
    if op.get_bind().scalar(
        text("""
        SELECT EXISTS(SELECT 1 FROM shop.orders WHERE state IN ('reserved','unknown','delivered'))
        OR EXISTS(SELECT 1 FROM shop.ton_invoices)
        OR EXISTS(SELECT 1 FROM shop.ton_incoming)
    """)
    ):
        raise RuntimeError(
            "Older versions cannot represent TON obligations or postings"
        )
    _ledger(False)
    op.execute("""
        ALTER TABLE shop.journal DROP CONSTRAINT signed_source,
            DROP COLUMN order_id, DROP COLUMN ton_invoice_id,
            ALTER COLUMN deposit_id SET NOT NULL,
            ADD CONSTRAINT journal_amount_check CHECK(amount>0)
    """)
    op.execute("DROP TRIGGER require_order_event ON shop.orders")
    op.execute("DROP TRIGGER require_credit ON shop.ton_incoming")
    op.execute("DROP FUNCTION shop.guard_order()")
    op.execute("DROP FUNCTION shop.guard_incoming()")
    op.execute("CREATE SCHEMA IF NOT EXISTS phase4_saved")
    for table in _TABLES:
        op.execute(f"ALTER TABLE shop.{table} SET SCHEMA phase4_saved")
