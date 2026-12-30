"""سیاست سرور و جداسازی مدارک خرید. سوابق ۰۰۱۸ و ۰۰۱۹ در دامنه اولیه می‌مانند."""

from alembic import op
from sqlalchemy import text

revision = "0020"
down_revision = "0019"
_TEST = "af916ba5-62d6-49f2-a64b-1906b01bcb53"
_LIVE = "0008cdf2-ffe1-4d80-bc34-448900f3ad9c"


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('shop.fragment_owner_scope') IS NOT NULL")
    ):
        raise RuntimeError("Separate owner database")
    op.execute("""
        CREATE TABLE shop.sales_control (
          singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
          mode text NOT NULL DEFAULT 'test' CHECK(mode IN ('test','stopped','limited','public')),
          revision bigint NOT NULL DEFAULT 1 CHECK(revision>0),
          manager_id bigint CHECK(manager_id>0 AND manager_id<4503599627370496),
          audience bigint[] NOT NULL DEFAULT '{}',
          quarantine boolean NOT NULL DEFAULT false,
          CHECK (manager_id IS NULL OR mode='test'),
          CHECK ((mode='limited')=(cardinality(audience)>0)),
          CHECK (array_position(audience,NULL) IS NULL AND 0<ALL(audience)
              AND 4503599627370496>ALL(audience) AND cardinality(audience)<=100),
          CHECK (NOT quarantine OR mode='stopped')
        )
    """)
    op.execute("INSERT INTO shop.sales_control DEFAULT VALUES")
    op.execute(
        "ALTER TABLE shop.payments ADD COLUMN sales_revision bigint CHECK(sales_revision>0)"
    )
    op.execute("""
        CREATE TABLE shop.sales_history (
          revision bigint PRIMARY KEY, mode text NOT NULL, granted boolean NOT NULL,
          members integer NOT NULL, quarantine boolean NOT NULL,
          at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE FUNCTION shop.sales_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.revision<>OLD.revision+1 THEN RAISE EXCEPTION 'Stale revision'; END IF;
          INSERT INTO shop.sales_history(revision,mode,granted,members,quarantine)
            VALUES(NEW.revision,NEW.mode,NEW.manager_id IS NOT NULL,cardinality(NEW.audience),NEW.quarantine);
          RETURN NEW;
        END $$
    """)
    op.execute("""CREATE TRIGGER sales_change BEFORE UPDATE ON shop.sales_control
        FOR EACH ROW EXECUTE FUNCTION shop.sales_change()""")
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase5_saved.control') IS NOT NULL")
    ):
        op.execute("ALTER TABLE shop.sales_control DISABLE TRIGGER sales_change")
        op.execute(
            "UPDATE shop.sales_control SET revision=(SELECT revision FROM phase5_saved.control)"
        )
        op.execute("ALTER TABLE shop.sales_control ENABLE TRIGGER sales_change")
        op.execute("INSERT INTO shop.sales_history SELECT * FROM phase5_saved.history")
        op.execute("""UPDATE shop.payments p SET sales_revision=s.sales_revision
            FROM phase5_saved.payments s WHERE p.operation=s.operation""")
        op.execute(
            "DROP TABLE phase5_saved.payments,phase5_saved.history,phase5_saved.control"
        )
        op.execute("DROP SCHEMA phase5_saved")
    op.execute("""CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE OR TRUNCATE ON shop.sales_history
        FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()""")
    op.execute(
        "ALTER TABLE shop.fragment_policy ADD COLUMN sandbox boolean NOT NULL DEFAULT true, ADD UNIQUE (revision,sandbox)"
    )
    op.execute(f"""
        ALTER TABLE shop.fragment_sales DROP CONSTRAINT fragment_sales_recipient_check,
          DROP CONSTRAINT fragment_sales_sandbox_check,
          ADD COLUMN sales_revision bigint CHECK(sales_revision>0),
          ADD CONSTRAINT scoped_policy FOREIGN KEY (revision,sandbox) REFERENCES shop.fragment_policy(revision,sandbox),
          ADD CONSTRAINT scoped_recipient CHECK (
            (sandbox AND wallet='{_TEST}' OR NOT sandbox AND wallet='{_LIVE}' AND sales_revision IS NOT NULL)
            AND (sandbox AND recipient IN ('demo_self','demo_user','demo_channel') OR
                 recipient='customer' AND winners IS NULL))
    """)
    op.execute(f"""ALTER TABLE shop.ton_stock DROP CONSTRAINT ton_stock_sandbox_check,
        ADD CONSTRAINT scoped_stock CHECK(sandbox=(wallet<>'{_LIVE}'))""")
    op.execute("""CREATE UNIQUE INDEX signing_once ON shop.fragment_audit(order_id,reason)
        WHERE reason IN ('customer_sign','customer_broadcast')""")
    op.execute("""
        CREATE FUNCTION shop.sale_scope() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT EXISTS(SELECT FROM shop.sales_control c JOIN shop.orders o ON o.id=NEW.order_id
              WHERE c.revision=NEW.sales_revision AND NOT c.quarantine
                AND o.sandbox=NEW.sandbox AND o.state='quoted'
                AND o.service IN ('fragment_stars','fragment_premium')
                AND (NEW.sandbox AND c.mode='test' OR NOT NEW.sandbox AND
                  (c.mode='public' OR c.mode='limited' AND o.user_id=ANY(c.audience))) FOR SHARE OF c)
          THEN RAISE EXCEPTION 'Sale scope mismatch' USING ERRCODE='23514'; END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""CREATE TRIGGER sale_scope BEFORE INSERT ON shop.fragment_sales
        FOR EACH ROW WHEN (NEW.recipient='customer') EXECUTE FUNCTION shop.sale_scope()""")


def downgrade() -> None:
    if op.get_bind().scalar(
        text("""SELECT EXISTS(SELECT FROM shop.sales_control WHERE mode<>'test' OR manager_id IS NOT NULL OR quarantine)
        OR EXISTS(SELECT FROM shop.fragment_policy WHERE NOT sandbox)
        OR EXISTS(SELECT FROM shop.fragment_sales WHERE sales_revision IS NOT NULL)
        OR EXISTS(SELECT FROM shop.ton_stock WHERE NOT sandbox)""")
    ):
        raise RuntimeError("Cannot discard sales controls or history")
    op.execute("DROP TRIGGER sale_scope ON shop.fragment_sales")
    op.execute("DROP FUNCTION shop.sale_scope()")
    op.execute("DROP INDEX shop.signing_once")
    op.execute("""ALTER TABLE shop.ton_stock DROP CONSTRAINT scoped_stock,
        ADD CONSTRAINT ton_stock_sandbox_check CHECK(sandbox)""")
    op.execute("""ALTER TABLE shop.fragment_sales DROP CONSTRAINT scoped_recipient,
        DROP CONSTRAINT scoped_policy, DROP COLUMN sales_revision,
        ADD CONSTRAINT fragment_sales_sandbox_check CHECK(sandbox),
        ADD CONSTRAINT fragment_sales_recipient_check CHECK (
          recipient IN ('demo_self','demo_user','demo_channel')
          OR (sandbox AND recipient='customer' AND winners IS NULL))""")
    op.execute("ALTER TABLE shop.fragment_policy DROP COLUMN sandbox")
    op.execute("CREATE SCHEMA phase5_saved")
    op.execute(
        "CREATE TABLE phase5_saved.control AS SELECT revision FROM shop.sales_control"
    )
    op.execute("CREATE TABLE phase5_saved.history AS SELECT * FROM shop.sales_history")
    op.execute(
        "CREATE TABLE phase5_saved.payments AS SELECT operation,sales_revision FROM shop.payments WHERE sales_revision IS NOT NULL"
    )
    op.execute("ALTER TABLE shop.payments DROP COLUMN sales_revision")
    op.execute("DROP TABLE shop.sales_control")
    op.execute("DROP FUNCTION shop.sales_change()")
    op.execute("DROP TABLE shop.sales_history")
