"""پرداخت تومانی مشتری در تأیید و سند برگشت همان خرید در شکست قطعی."""

from alembic import op
from sqlalchemy import text

revision = "0019"
down_revision = "0018"


def _ledger(prepay: bool) -> None:
    # مسیر تحویل قبلی برای سفارش‌های در حال ارسال پیش از ارتقا هم معتبر است.
    fragment = (
        """
        OR EXISTS (
            SELECT FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
            JOIN shop.order_events e ON e.order_id=o.id AND e.state='reserved'
            WHERE o.user_id=NEW.user_id AND o.sandbox=NEW.sandbox
              AND o.service IN ('fragment_stars','fragment_premium')
              AND e.detail->>'prepaid'='toman' AND (
                (o.id=NEW.order_id AND o.state='reserved' AND o.total=-NEW.amount
                 AND e.detail->>'transaction'=pg_current_xact_id()::text)
                OR (o.id=NEW.refund_order_id AND o.state='failed' AND o.total=NEW.amount
                    AND EXISTS (SELECT FROM shop.order_results WHERE order_id=o.id AND receipt IS NULL))
              )
        )
    """
        if prepay
        else ""
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION shop.guard_journal() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE prev bigint;
        BEGIN
            PERFORM 1 FROM shop.customers WHERE user_id=NEW.user_id FOR UPDATE;
            SELECT balance_after INTO prev FROM shop.journal
                WHERE user_id=NEW.user_id AND sandbox=NEW.sandbox ORDER BY id DESC LIMIT 1;
            IF NOT (EXISTS (SELECT FROM shop.deposits WHERE id=NEW.deposit_id
                        AND state='settled' AND sandbox=NEW.sandbox
                        AND user_id=NEW.user_id AND amount=NEW.amount)
                OR EXISTS (SELECT FROM shop.orders o JOIN shop.order_results r ON o.id=r.order_id
                    WHERE o.id=NEW.order_id AND o.state='delivered' AND o.total=-NEW.amount
                      AND o.user_id=NEW.user_id AND o.sandbox=NEW.sandbox)
                OR EXISTS (SELECT FROM shop.ton_invoices i JOIN shop.ton_incoming t ON t.invoice_id=i.id
                    WHERE i.id=NEW.ton_invoice_id AND t.outcome='credited' AND i.amount=NEW.amount
                      AND i.user_id=NEW.user_id AND i.sandbox=NEW.sandbox)
                {fragment})
               OR NEW.balance_after <> COALESCE(prev,0) + NEW.amount THEN
                RAISE EXCEPTION 'Unbalanced posting' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('shop.fragment_owner_scope') IS NOT NULL")
    ):
        raise RuntimeError("Separate owner database")
    op.execute("""
        ALTER TABLE shop.fragment_sales DROP CONSTRAINT fragment_sales_recipient_check,
            ADD CONSTRAINT fragment_sales_recipient_check CHECK (
                recipient IN ('demo_self','demo_user','demo_channel')
                OR (sandbox AND recipient='customer' AND winners IS NULL))
    """)
    op.execute("""
        ALTER TABLE shop.journal DROP CONSTRAINT signed_source,
            ADD COLUMN refund_order_id uuid UNIQUE REFERENCES shop.journal(order_id),
            ADD CONSTRAINT signed_source CHECK (
              num_nonnulls(deposit_id,order_id,ton_invoice_id,refund_order_id)=1 AND
              CASE WHEN order_id IS NULL THEN amount>0 ELSE amount<0 END)
    """)
    op.execute("""
        CREATE UNIQUE INDEX customer_seqno ON shop.fragment_audit((detail->>'wallet'),(detail->>'seqno'))
        WHERE reason='customer_submit'
    """)
    _ledger(True)
    op.execute("""
        CREATE FUNCTION shop.guard_fragment_payment() RETURNS trigger LANGUAGE plpgsql AS $$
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
                JOIN shop.fragment_audit a ON a.order_id=r.order_id AND a.reason='customer_delivery'
                JOIN shop.fragment_audit c ON c.order_id=r.order_id AND c.reason='customer_chain'
                JOIN shop.fragment_audit b ON b.order_id=r.order_id AND b.reason='customer_submit'
                WHERE r.order_id=NEW.id AND encode(r.receipt,'hex')=a.detail->>'receipt'
                    AND r.fee_units::text=c.detail->>'fee' AND b.id<c.id AND c.id<a.id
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
    op.execute("""
        CREATE CONSTRAINT TRIGGER require_fragment_payment AFTER UPDATE ON shop.orders
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (NEW.service IN ('fragment_stars','fragment_premium')
              AND NEW.state IN ('reserved','unknown','failed','delivered'))
        EXECUTE FUNCTION shop.guard_fragment_payment()
    """)


def downgrade() -> None:
    if op.get_bind().scalar(
        text("""
        SELECT EXISTS (SELECT FROM shop.journal WHERE refund_order_id IS NOT NULL)
            OR EXISTS (SELECT FROM shop.fragment_sales WHERE recipient='customer')
            OR EXISTS (SELECT FROM shop.order_events WHERE state='reserved' AND detail ? 'prepaid')
    """)
    ):
        raise RuntimeError("Older versions cannot represent prepaid orders")
    op.execute("DROP TRIGGER require_fragment_payment ON shop.orders")
    op.execute("DROP FUNCTION shop.guard_fragment_payment()")
    op.execute("DROP INDEX shop.customer_seqno")
    _ledger(False)
    op.execute("""
        ALTER TABLE shop.journal DROP CONSTRAINT signed_source, DROP COLUMN refund_order_id,
            ADD CONSTRAINT signed_source CHECK (
              num_nonnulls(deposit_id,order_id,ton_invoice_id)=1 AND
              CASE WHEN order_id IS NULL THEN amount>0 ELSE amount<0 END)
    """)
    op.execute("""
        ALTER TABLE shop.fragment_sales DROP CONSTRAINT fragment_sales_recipient_check,
            ADD CONSTRAINT fragment_sales_recipient_check CHECK (
                recipient IN ('demo_self','demo_user','demo_channel'))
    """)
