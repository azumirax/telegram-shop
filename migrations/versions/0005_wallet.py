"""واریز، رزرو سقف و اسناد تغییرناپذیر کیف پول"""

from alembic import op
from sqlalchemy import text

revision = "0005"
down_revision = "0004"
_TABLES = ("deposits", "deposit_events", "journal")
_FUNCTIONS = ("immutable", "guard_journal", "check_settlement")


def _move(source: str, target: str) -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {source}.{table} SET SCHEMA {target}")
    for function in _FUNCTIONS:
        op.execute(f"ALTER FUNCTION {source}.{function}() SET SCHEMA {target}")


def _protect(table: str) -> None:
    op.execute(f"""
        CREATE TRIGGER protect_{table}
        BEFORE UPDATE OR DELETE OR TRUNCATE ON shop.{table}
        FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
    """)


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase3_saved.journal') IS NOT NULL")
    ):
        _move("phase3_saved", "shop")
        for table in ("rule_changes", "level_changes"):
            _protect(table)
        return
    op.execute("""
        CREATE TABLE shop.deposits (
            id uuid PRIMARY KEY,
            user_id bigint NOT NULL REFERENCES shop.customers(user_id),
            method text NOT NULL CHECK(method IN ('manual','card','gateway')),
            amount bigint NOT NULL CHECK(amount BETWEEN 1 AND 1000000000000000),
            state text NOT NULL CHECK(state IN
                ('open','review','sending','unknown','settled','rejected','expired')),
            created_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL CHECK(expires_at > created_at),
            policy_revision bigint NOT NULL REFERENCES shop.rule_changes(revision),
            daily_limit bigint NOT NULL CHECK(daily_limit >= amount),
            receipt_message bigint CHECK(receipt_message>0),
            transfer bytea UNIQUE CHECK(octet_length(transfer)=32),
            UNIQUE(user_id,receipt_message),
            CHECK (receipt_message IS NULL OR method='card'),
            CHECK (state <> 'review' OR receipt_message IS NOT NULL),
            CHECK (state NOT IN ('sending','unknown') OR method='gateway'),
            CHECK ((transfer IS NOT NULL) = (state='settled'))
        )
    """)
    op.execute("CREATE INDEX ON shop.deposits (user_id, created_at DESC)")
    op.execute("CREATE INDEX ON shop.deposits (state, expires_at)")
    op.execute("""
        CREATE TABLE shop.deposit_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            deposit_id uuid NOT NULL REFERENCES shop.deposits(id),
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            actor_id bigint,
            state text NOT NULL,
            reason varchar(160) NOT NULL CHECK (length(trim(reason))>0),
            UNIQUE (deposit_id,state)
        )
    """)
    op.execute("""
        CREATE TABLE shop.journal (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            user_id bigint NOT NULL REFERENCES shop.customers(user_id),
            deposit_id uuid NOT NULL UNIQUE REFERENCES shop.deposits(id),
            amount bigint NOT NULL CHECK(amount>0),
            balance_after bigint NOT NULL CHECK(balance_after>=0)
        )
    """)
    op.execute("CREATE INDEX ON shop.journal (user_id, id DESC)")
    op.execute("""
        CREATE FUNCTION shop.immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Immutable record' USING ERRCODE='23514';
        END $$
    """)
    for table in ("deposit_events", "journal", "rule_changes", "level_changes"):
        _protect(table)
    # A signed journal for spending belongs to the order phase. This release
    # accepts exclusively credits backed by a matching, settled deposit.
    op.execute("""
        CREATE FUNCTION shop.guard_journal() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE prev bigint;
        BEGIN
            PERFORM 1 FROM shop.customers WHERE user_id = NEW.user_id FOR UPDATE;
            SELECT balance_after INTO prev FROM shop.journal
                WHERE user_id = NEW.user_id ORDER BY id DESC LIMIT 1;
            IF NOT EXISTS (SELECT 1 FROM shop.deposits
                WHERE id=NEW.deposit_id AND state='settled'
                    AND user_id=NEW.user_id AND amount=NEW.amount)
            OR NEW.balance_after <> COALESCE(prev,0) + NEW.amount THEN
                RAISE EXCEPTION 'Unbalanced credit' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER check_journal BEFORE INSERT ON shop.journal
        FOR EACH ROW EXECUTE FUNCTION shop.guard_journal()
    """)
    op.execute("""
        CREATE FUNCTION shop.check_settlement() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='UPDATE' AND (
                OLD.state IN ('settled','expired','rejected') OR
                (OLD.id,OLD.user_id,OLD.amount,OLD.method,OLD.created_at,OLD.expires_at,
                 OLD.policy_revision,OLD.daily_limit)
                IS DISTINCT FROM
                (NEW.id,NEW.user_id,NEW.amount,NEW.method,NEW.created_at,NEW.expires_at,
                 NEW.policy_revision,NEW.daily_limit)
            ) THEN
                RAISE EXCEPTION 'Immutable deposit' USING ERRCODE='23514';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM shop.deposit_events WHERE deposit_id=NEW.id AND state=NEW.state)
            OR (NEW.state='settled' AND NOT EXISTS
                (SELECT 1 FROM shop.journal WHERE deposit_id=NEW.id)) THEN
                RAISE EXCEPTION 'Missing posting' USING ERRCODE='23514';
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER require_posting AFTER INSERT OR UPDATE ON shop.deposits
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION shop.check_settlement()
    """)


def downgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    for table in ("rule_changes", "level_changes"):
        op.execute(f"DROP TRIGGER protect_{table} ON shop.{table}")
    _move("shop", "phase3_saved")
