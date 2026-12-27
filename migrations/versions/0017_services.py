"""مقصد و نسخه سیاست سفارش‌های ساختگی. اعتبار و نتیجه روی جداول مشترک می‌مانند."""

from alembic import op
from sqlalchemy import text

revision = "0017"
down_revision = "0016"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE shop.service_settings (
            service text NOT NULL CHECK(service IN ('stars','premium','gift','boost','reaction')),
            revision bigint NOT NULL CHECK(revision>0),
            value jsonb NOT NULL CHECK(value->>'provider' IN ('trial-a','trial-b')),
            encrypted_key bytea, actor_id bigint NOT NULL, reason varchar(160) NOT NULL,
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(service,revision)
        )
    """)
    op.execute("""
        CREATE TABLE shop.service_sales (
            order_id uuid PRIMARY KEY, sandbox boolean NOT NULL CHECK(sandbox),
            service text NOT NULL, revision bigint NOT NULL, units bigint NOT NULL CHECK(units>0),
            destination bytea NOT NULL,
            FOREIGN KEY(order_id,sandbox) REFERENCES shop.orders(id,sandbox),
            FOREIGN KEY(service,revision) REFERENCES shop.service_settings(service,revision)
        )
    """)
    op.execute("CREATE INDEX ON shop.service_sales(service,revision)")
    op.execute("""
        CREATE TABLE shop.service_simulated (
            payment_id uuid PRIMARY KEY REFERENCES shop.orders(payment_id),
            receipt bytea NOT NULL UNIQUE CHECK(octet_length(receipt)=32),
            encrypted_response bytea,
            at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    for table in ("service_settings", "service_sales", "service_simulated"):
        op.execute(f"""
            CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE OR TRUNCATE ON shop.{table}
            FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
        """)


def downgrade() -> None:
    if op.get_bind().scalar(text("SELECT EXISTS(SELECT FROM shop.service_settings)")):
        raise RuntimeError("Cannot discard service history or detach orders")
    op.execute(
        "DROP TABLE shop.service_simulated, shop.service_sales, shop.service_settings"
    )
