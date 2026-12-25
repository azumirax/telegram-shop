"""تفکیک داده و تنظیمات درگاه آزمایشی و عملیاتی، با حفظ اتصال سفارش‌های قبلی."""

from alembic import op
from sqlalchemy import text

revision = "0011"
down_revision = "0010"

# Keep one active row for backwards compatibility with the 0010 API.
# A switch never enables an environment. The caller serializes writes to the
# active row and increments the shared optimistic-lock revision in the same tx.
_FIELDS = """
    key_id,gateway,return_id,webhook_id,config_revision,last_test_at,last_test_result,
    last_error,last_operation_at,last_operation_result,retry_at
"""


def _swap_function() -> None:
    op.execute(f"""
        CREATE FUNCTION shop.switch_gateway() RETURNS void LANGUAGE plpgsql AS $$
        DECLARE prev shop.providers%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT prev FROM shop.providers WHERE name='gateway' FOR UPDATE;
            UPDATE shop.providers SET enabled=false, testing=NULL, testing_until=NULL,
                ({_FIELDS})=(SELECT {_FIELDS} FROM shop.gateway_standby WHERE name='gateway')
            WHERE name='gateway';
            UPDATE shop.gateway_standby SET revision=prev.revision,
                ({_FIELDS})=({",".join("prev." + k.strip() for k in _FIELDS.split(","))})
            WHERE name='gateway';
        END $$
    """)


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase3_saved.gateway_standby') IS NOT NULL")
    ):
        op.execute("ALTER TABLE phase3_saved.gateway_standby SET SCHEMA shop")
        for table in ("payments", "payment_events"):
            op.execute(f"DROP POLICY sandbox_only ON shop.{table}")
            op.execute(f"ALTER TABLE shop.{table} NO FORCE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE shop.{table} DISABLE ROW LEVEL SECURITY")
        _swap_function()
        return

    op.execute("""
        ALTER TABLE shop.providers ADD COLUMN config_revision bigint NOT NULL DEFAULT 0
    """)
    op.execute("UPDATE shop.providers SET config_revision=revision")
    op.execute("""
        CREATE TABLE shop.gateway_standby (
            LIKE shop.providers INCLUDING DEFAULTS INCLUDING CONSTRAINTS,
            PRIMARY KEY(name), CHECK(name='gateway' AND NOT enabled),
            FOREIGN KEY(name,key_id) REFERENCES shop.provider_keys(service,id),
            FOREIGN KEY(return_id) REFERENCES shop.signing_keys(id),
            FOREIGN KEY(webhook_id) REFERENCES shop.signing_keys(id)
        )
    """)
    op.execute("""
        INSERT INTO shop.gateway_standby(name,gateway)
        VALUES ('gateway',jsonb_build_object('environment','production'))
    """)
    _swap_function()
    for table in ("provider_keys", "signing_keys"):
        op.execute(f"""
            ALTER TABLE shop.{table} ADD COLUMN environment text NOT NULL DEFAULT 'sandbox'
            CHECK(environment IN ('sandbox','production')), ADD UNIQUE(id,environment)
        """)
    op.execute("ALTER TABLE shop.deposits ADD UNIQUE(id,sandbox)")
    op.execute("""
        ALTER TABLE shop.payments
            DROP CONSTRAINT payments_environment_check,
            DROP CONSTRAINT payments_payment_id_key,
            ADD CHECK(environment IN ('sandbox','production')),
            ADD UNIQUE(environment,payment_id),
            ADD COLUMN sandbox boolean GENERATED ALWAYS AS (environment='sandbox') STORED,
            ADD FOREIGN KEY (operation,sandbox) REFERENCES shop.deposits(id,sandbox),
            ADD FOREIGN KEY (key_id,environment) REFERENCES shop.provider_keys(id,environment),
            ADD FOREIGN KEY (return_id,environment) REFERENCES shop.signing_keys(id,environment),
            ADD FOREIGN KEY (webhook_id,environment) REFERENCES shop.signing_keys(id,environment)
    """)
    op.execute("""
        CREATE TRIGGER permanent_binding BEFORE UPDATE OF operation,key_id,return_id,webhook_id,
            revision,merchant,environment,path,api_version,request,idempotency_key ON shop.payments
        FOR EACH ROW EXECUTE FUNCTION shop.immutable()
    """)
    # Keep the old ON CONFLICT(event_id) contract functional while downgraded.
    # Production IDs are namespaced with a colon outside the provider alphabet.
    op.execute("""
        ALTER TABLE shop.payment_events
            ALTER COLUMN event_id TYPE varchar(180),
            ADD COLUMN environment text NOT NULL DEFAULT 'sandbox'
                CHECK(environment IN ('sandbox','production')),
            ADD CHECK((environment='production')=(event_id LIKE 'production:%')),
            ADD FOREIGN KEY(signing_key,environment) REFERENCES shop.signing_keys(id,environment)
    """)


def downgrade() -> None:
    # The old worker has no way to resolve live orders. Don't strand any.
    if op.get_bind().scalar(
        text("""
        SELECT EXISTS(SELECT 1 FROM shop.payments p
            JOIN shop.deposits d ON d.id=p.operation
            WHERE p.environment='production' AND
                (d.state IN ('open','sending','unknown','review') OR p.checking IS NOT NULL))
    """)
    ):
        raise RuntimeError("Resolve production payments before downgrading")
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    op.execute("""
        SELECT shop.switch_gateway() WHERE EXISTS(
            SELECT 1 FROM shop.providers WHERE name='gateway' AND gateway->>'environment'='production'
        )
    """)
    op.execute("DROP FUNCTION shop.switch_gateway()")
    op.execute("ALTER TABLE shop.gateway_standby SET SCHEMA phase3_saved")
    for table in ("payments", "payment_events"):
        op.execute(f"ALTER TABLE shop.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE shop.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY sandbox_only ON shop.{table} USING (environment='sandbox')"
        )
