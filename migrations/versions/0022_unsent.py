"""Release an expired customer packet only if the broker never claimed broadcast."""

from alembic import op
from sqlalchemy import text

revision = "0022"
down_revision = "0021"

_SUBMITTED = (
    "SELECT FROM shop.fragment_audit WHERE order_id=NEW.id AND reason='customer_submit'"
)
_UNRESOLVED = """SELECT FROM shop.fragment_audit s
                   WHERE s.order_id=NEW.id AND s.reason='customer_submit'
                     AND (NEW.sandbox OR NOT EXISTS (
                         SELECT FROM shop.fragment_audit v
                         WHERE v.order_id=s.order_id AND v.reason='customer_void'
                           AND v.detail->>'digest'=s.detail->>'digest' AND v.id>s.id
                     ) OR EXISTS (
                         SELECT FROM shop.fragment_audit a WHERE a.order_id=s.order_id
                         AND a.reason IN ('customer_broadcast','customer_chain','transfer',
                                          'report_intent','accepted','customer_completion')
                     ))"""


def _replace(before: str, after: str) -> None:
    # Keep the exact 0021 cutoff for historical acceptances, even on downgrade.
    db = op.get_bind()
    if db.scalar(text("SELECT to_regclass('shop.fragment_owner_scope') IS NOT NULL")):
        raise RuntimeError("Separate owner database")
    definition = db.scalar(
        text("SELECT pg_get_functiondef('shop.guard_fragment_payment()'::regprocedure)")
    )
    if not isinstance(definition, str) or definition.count(before) != 1:
        raise RuntimeError("Unexpected payment guard")
    db.exec_driver_sql(definition.replace(before, after))


def upgrade() -> None:
    _replace(_SUBMITTED, _UNRESOLVED)
    # A previous packet is never modified or deleted. Only a committed reversal
    # creates a new slot for the same seqno. Concurrent submissions share one slot.
    op.execute("DROP INDEX shop.customer_seqno")
    op.execute("""
        CREATE UNIQUE INDEX customer_seqno ON shop.fragment_audit
            ((detail->>'wallet'),(detail->>'seqno'),(coalesce(detail->>'replaces','')))
        WHERE reason='customer_submit'
    """)
    op.execute("""
        CREATE UNIQUE INDEX submit_once ON shop.fragment_audit(order_id)
        WHERE reason='customer_submit'
    """)
    op.execute("""
        CREATE UNIQUE INDEX broadcast_or_void ON shop.fragment_audit(order_id)
        WHERE reason IN ('customer_broadcast','customer_void')
    """)
    op.execute("""
        CREATE FUNCTION shop.guard_customer_packet() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE prior bigint;
        BEGIN
            PERFORM 1 FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
            WHERE o.id=NEW.order_id AND o.state='unknown' AND s.recipient='customer'
            FOR UPDATE OF o;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Inactive customer packet' USING ERRCODE='23514';
            END IF;
            IF NEW.reason='customer_submit' THEN
                SELECT max(a.id) INTO prior FROM shop.fragment_audit a
                JOIN shop.orders o ON o.id=a.order_id
                WHERE a.reason='customer_submit' AND o.state='failed'
                  AND a.detail->>'wallet'=NEW.detail->>'wallet'
                  AND a.detail->>'seqno'=NEW.detail->>'seqno';
                IF NEW.detail ? 'replaces' OR NOT EXISTS (
                    SELECT FROM shop.order_events e WHERE e.order_id=NEW.order_id
                    AND e.state='unknown' AND e.detail->'customer_seqno'=NEW.detail->'seqno'
                    AND e.detail->>'fragment_wallet'=NEW.detail->>'wallet'
                    AND NEW.detail->>'digest' ~ '^[0-9a-f]{64}$'
                ) THEN
                    RAISE EXCEPTION 'Invalid packet binding' USING ERRCODE='23514';
                END IF;
                IF prior IS NOT NULL THEN
                    NEW.detail := NEW.detail || jsonb_build_object('replaces',prior);
                END IF;
            ELSIF NOT EXISTS (
                SELECT FROM shop.fragment_audit s JOIN shop.order_events e USING(order_id)
                JOIN shop.fragment_sales f USING(order_id)
                WHERE s.order_id=NEW.order_id AND s.reason='customer_submit'
                  AND s.actor=NEW.actor AND s.detail->>'digest'=NEW.detail->>'digest'
                  AND e.state='unknown' AND NOT f.sandbox AND
                  CASE WHEN NEW.reason='customer_void' THEN
                    (e.detail->>'customer_valid_until')::bigint <= extract(epoch FROM clock_timestamp())
                  ELSE
                    (e.detail->>'customer_valid_until')::bigint > extract(epoch FROM clock_timestamp())
                  END
            ) THEN
                RAISE EXCEPTION 'Missing or invalid broadcast proof' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER customer_packet BEFORE INSERT ON shop.fragment_audit
        FOR EACH ROW WHEN (NEW.reason IN ('customer_submit','customer_broadcast','customer_void'))
        EXECUTE FUNCTION shop.guard_customer_packet()
    """)


def downgrade() -> None:
    if op.get_bind().scalar(
        text(
            "SELECT EXISTS(SELECT FROM shop.fragment_audit WHERE reason='customer_void')"
        )
    ):
        raise RuntimeError("Cannot discard evidence of expired unbroadcast packets")
    _replace(_UNRESOLVED, _SUBMITTED)
    op.execute("DROP TRIGGER customer_packet ON shop.fragment_audit")
    op.execute("DROP FUNCTION shop.guard_customer_packet()")
    op.execute(
        "DROP INDEX shop.broadcast_or_void, shop.submit_once, shop.customer_seqno"
    )
    op.execute("""
        CREATE UNIQUE INDEX customer_seqno ON shop.fragment_audit((detail->>'wallet'),(detail->>'seqno'))
        WHERE reason='customer_submit'
    """)
