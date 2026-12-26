"""تنظیمات نسخه‌دار سرویس‌ها، کلیدهای رمز شده و پیگیری سفارش درگاه."""

from alembic import op
from sqlalchemy import text

revision = "0009"
down_revision = "0008"

_TABLES = (
    "provider_keys",
    "providers",
    "provider_changes",
    "gateway_orders",
    "gateway_checks",
)


def _move(source: str, target: str) -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {source}.{table} SET SCHEMA {target}")


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase3_saved.providers') IS NOT NULL")
    ):
        _move("phase3_saved", "shop")
        return
    op.execute("""
        CREATE TABLE shop.provider_keys (
            id uuid PRIMARY KEY,
            service text NOT NULL CHECK (service IN ('sms','gateway')),
            owner_id bigint NOT NULL,
            encrypted bytea NOT NULL CHECK (octet_length(encrypted)>28),
            UNIQUE(service,id)
        )
    """)
    op.execute("""
        CREATE TABLE shop.providers (
            name text PRIMARY KEY CHECK (name IN ('sms','gateway')),
            revision bigint NOT NULL DEFAULT 0,
            enabled boolean NOT NULL DEFAULT false,
            key_id uuid,
            gateway jsonb NOT NULL DEFAULT '{}',
            last_test_at timestamptz, last_test_result text,
            last_operation_at timestamptz, last_operation_result text,
            last_error text, retry_at timestamptz,
            testing uuid, testing_until timestamptz,
            CHECK (NOT enabled OR key_id IS NOT NULL),
            FOREIGN KEY (name,key_id) REFERENCES shop.provider_keys(service,id)
        )
    """)
    op.execute("INSERT INTO shop.providers(name) VALUES ('sms'),('gateway')")
    op.execute("""
        CREATE TABLE shop.provider_changes (
            service text NOT NULL REFERENCES shop.providers(name),
            revision bigint NOT NULL,
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            actor_id bigint NOT NULL,
            reason varchar(160) NOT NULL,
            key_changed boolean NOT NULL,
            enabled boolean NOT NULL,
            previous jsonb NOT NULL,
            current_value jsonb NOT NULL,
            test_result text,
            PRIMARY KEY(service,revision)
        )
    """)
    op.execute("""
        CREATE TABLE shop.gateway_orders (
            operation uuid PRIMARY KEY REFERENCES shop.deposits(id),
            key_id uuid NOT NULL REFERENCES shop.provider_keys(id),
            revision bigint NOT NULL,
            merchant varchar(64) NOT NULL,
            environment text NOT NULL CHECK (environment IN ('sandbox','live')),
            request bytea NOT NULL,
            idempotency_key uuid NOT NULL UNIQUE,
            order_id varchar(128),
            token_digest bytea UNIQUE,
            token bytea,
            payment_url bytea,
            unique_amount bigint CHECK(unique_amount>0),
            result text NOT NULL,
            next_check timestamptz,
            checking uuid,
            checks bigint NOT NULL DEFAULT 0,
            UNIQUE(merchant,environment,order_id),
            CHECK ((order_id IS NULL) = (token IS NULL) AND (order_id IS NULL) = (token_digest IS NULL)
                AND (order_id IS NULL) = (payment_url IS NULL) AND (order_id IS NULL) = (unique_amount IS NULL))
        )
    """)
    op.execute(
        "CREATE INDEX ON shop.gateway_orders(next_check) WHERE next_check IS NOT NULL"
    )
    op.execute("""
        CREATE TABLE shop.gateway_checks (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            operation uuid NOT NULL REFERENCES shop.gateway_orders(operation),
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            result text NOT NULL
        )
    """)
    for name in ("provider_changes", "gateway_checks"):
        op.execute(f"""
            CREATE TRIGGER protect_{name} BEFORE UPDATE OR DELETE OR TRUNCATE
            ON shop.{name} FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
        """)


def downgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    _move("shop", "phase3_saved")
