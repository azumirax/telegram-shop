"""Customer settlement is a shop decision, separate from independent receipt."""

from alembic import op
from sqlalchemy import text

revision = "0021"
down_revision = "0020"

_PREVIOUS = """
                JOIN shop.fragment_audit a ON a.order_id=r.order_id AND a.reason='customer_delivery'
                JOIN shop.fragment_audit c ON c.order_id=r.order_id AND c.reason='customer_chain'
                JOIN shop.fragment_audit b ON b.order_id=r.order_id AND b.reason='customer_submit'
                WHERE r.order_id=NEW.id AND encode(r.receipt,'hex')=a.detail->>'receipt'
                    AND r.fee_units::text=c.detail->>'fee' AND b.id<c.id AND c.id<a.id
"""
_COMPLETION = """
                JOIN shop.fragment_audit b ON b.order_id=r.order_id AND b.reason='customer_submit'
                JOIN shop.fragment_audit c ON c.order_id=r.order_id AND c.reason='customer_chain'
                JOIN shop.fragment_audit i ON i.order_id=r.order_id AND i.reason='report_intent'
                JOIN shop.fragment_audit a ON a.order_id=r.order_id AND a.reason='accepted'
                JOIN shop.fragment_audit f ON f.order_id=r.order_id AND f.reason='customer_completion'
                WHERE r.order_id=NEW.id AND encode(r.receipt,'hex')=f.detail->>'receipt'
                    AND f.detail->>'policy'='chain_and_accepted'
                    AND f.detail->'independent_receipt'='false'::jsonb
                    AND r.fee_units::text=c.detail->>'fee'
                    AND c.detail->>'source' ~ '^[0-9a-f]{64}$'
                    AND c.detail->>'target' ~ '^[0-9a-f]{64}$'
                    AND c.detail->>'source'<>c.detail->>'target'
                    AND b.detail->>'digest' ~ '^[0-9a-f]{64}$'
                    AND b.detail->>'digest'=i.detail->>'digest'
                    AND b.detail->>'digest'=f.detail->>'digest'
                    AND f.detail->>'request' ~ '^[0-9a-f]{64}$'
                    AND ((a.id <= LEGACY_MAX AND a.detail='{}'::jsonb) OR (
                         a.detail->>'digest'=b.detail->>'digest' AND
                         a.detail->>'request'=f.detail->>'request'))
                    AND b.id<c.id AND c.id<i.id AND i.id<a.id AND a.id<f.id
                    AND r.receipt=sha256(convert_to('starino:chain-and-accepted:v1:', 'UTF8')
                        || uuid_send(NEW.payment_id)
                        || decode((f.detail->>'request')||(b.detail->>'digest')
                            ||(c.detail->>'source')||(c.detail->>'target'),'hex'))
"""


def _guard(evidence: str) -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION shop.guard_fragment_payment() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE paid boolean;
        BEGIN
            SELECT EXISTS (
                SELECT FROM shop.journal j JOIN shop.order_events e USING(order_id)
                WHERE j.order_id=NEW.id AND j.user_id=NEW.user_id
                  AND j.sandbox=NEW.sandbox AND j.amount=-NEW.total
                  AND e.state='reserved' AND e.detail->>'prepaid'='toman'
                  AND (NEW.state<>'unknown' OR e.detail->>'transaction'<>pg_current_xact_id()::text)
            ) INTO paid;
            IF NEW.state='delivered' AND EXISTS (
                SELECT FROM shop.fragment_sales WHERE order_id=NEW.id AND recipient='customer'
            ) AND NOT (paid AND EXISTS (
                SELECT FROM shop.order_results r
                {evidence}
            )) THEN
                RAISE EXCEPTION 'Missing delivery evidence' USING ERRCODE='23514';
            END IF;
            IF (NEW.state IN ('reserved','unknown') AND NOT paid)
               OR (NEW.state='failed' AND EXISTS (
                   SELECT FROM shop.fragment_audit WHERE order_id=NEW.id AND reason='customer_submit'
               ))
               OR (NEW.state='failed' AND paid <> EXISTS (
                   SELECT FROM shop.journal WHERE refund_order_id=NEW.id
               )) THEN
                RAISE EXCEPTION 'Missing payment or reversal' USING ERRCODE='23514';
            END IF;
            RETURN NULL;
        END $$
    """)


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('shop.fragment_owner_scope') IS NOT NULL")
    ):
        raise RuntimeError("Separate owner database")
    op.execute("""CREATE UNIQUE INDEX shop_completion ON shop.fragment_audit(order_id)
                  WHERE reason='customer_completion'""")
    # Bound empty historical acceptances to events that already exist.
    # The numeric cutoff travels with the function in database backups.
    cutoff = op.get_bind().scalar(
        text(
            "SELECT COALESCE(max(id),0) FROM shop.fragment_audit WHERE reason='accepted'"
        )
    )
    _guard(_COMPLETION.replace("LEGACY_MAX", str(int(cutoff or 0))))


def downgrade() -> None:
    if op.get_bind().scalar(
        text(
            "SELECT EXISTS(SELECT FROM shop.fragment_audit WHERE reason='customer_completion')"
        )
    ):
        raise RuntimeError("Cannot reinterpret shop settlement as a product receipt")
    _guard(_PREVIOUS)
    op.execute("DROP INDEX shop.shop_completion")
