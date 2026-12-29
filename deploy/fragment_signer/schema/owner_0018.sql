-- فقط پایگاه خصوصی و مجزا. این افزونه در ارتقای عادی فروشگاه اعمال نمی‌شود.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog;
DO $$
BEGIN
    IF (SELECT version_num FROM public.alembic_version) IS DISTINCT FROM '0018'
       OR EXISTS (SELECT FROM shop.ton_stock WHERE wallet='21878eed-c693-507f-a2b0-d9026f3a9663')
       OR EXISTS (SELECT FROM shop.fragment_sales WHERE wallet='21878eed-c693-507f-a2b0-d9026f3a9663')
       OR EXISTS (SELECT FROM shop.ton_sales WHERE wallet='21878eed-c693-507f-a2b0-d9026f3a9663')
    THEN RAISE EXCEPTION 'incompatible_schema'; END IF;
END $$;

-- بدون پیکربندی مدیریت پایگاه، حتی اولین سفارش واقعی پذیرفته نمی‌شود.
CREATE TABLE shop.fragment_owner_scope (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    actor bigint NOT NULL REFERENCES shop.customers(user_id) CHECK(actor>0),
    order_id uuid NOT NULL UNIQUE, payment_id uuid NOT NULL UNIQUE,
    wallet uuid NOT NULL UNIQUE CHECK(wallet='21878eed-c693-507f-a2b0-d9026f3a9663'),
    sender_hash bytea NOT NULL CHECK(octet_length(sender_hash)=32),
    identity_hash bytea NOT NULL CHECK(octet_length(identity_hash)=32),
    destination_hash bytea NOT NULL CHECK(octet_length(destination_hash)=32),
    cap bigint NOT NULL CHECK(cap>0), fee_cap bigint NOT NULL CHECK(fee_cap>0 AND fee_cap<cap),
    CHECK(order_id<>payment_id AND order_id<>'00000000-0000-0000-0000-000000000000'
          AND payment_id<>'00000000-0000-0000-0000-000000000000')
);
REVOKE ALL ON shop.fragment_owner_scope FROM PUBLIC;
CREATE TRIGGER protect_fragment_owner_scope BEFORE UPDATE OR DELETE OR TRUNCATE
    ON shop.fragment_owner_scope FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable();

ALTER TABLE shop.ton_stock DROP CONSTRAINT ton_stock_sandbox_check,
    ADD CONSTRAINT owner_stock CHECK (sandbox=(wallet<>'21878eed-c693-507f-a2b0-d9026f3a9663'));
ALTER TABLE shop.ton_sales ADD CONSTRAINT no_owner_wallet CHECK(wallet<>'21878eed-c693-507f-a2b0-d9026f3a9663');
ALTER TABLE shop.fragment_sales DROP CONSTRAINT fragment_sales_sandbox_check,
    DROP CONSTRAINT fragment_sales_recipient_check,
    ADD CONSTRAINT owner_sale CHECK (
        (sandbox AND wallet<>'21878eed-c693-507f-a2b0-d9026f3a9663'
         AND recipient IN ('demo_self','demo_user','demo_channel'))
        OR (NOT sandbox AND wallet='21878eed-c693-507f-a2b0-d9026f3a9663'
            AND recipient='verified_self' AND amount=50 AND winners IS NULL
            AND fee_estimate>0 AND octet_length(reference)=32)
    );

CREATE FUNCTION shop.check_fragment_scope() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog AS $$
DECLARE scope shop.fragment_owner_scope;
BEGIN
    IF NEW.sandbox THEN RETURN NEW; END IF;
    SELECT * INTO scope FROM shop.fragment_owner_scope WHERE singleton;
    IF NOT FOUND OR NOT EXISTS (SELECT FROM shop.customers WHERE user_id=scope.actor AND verified_at IS NOT NULL)
    THEN RAISE EXCEPTION 'owner_scope_missing'; END IF;
    IF TG_TABLE_NAME='ton_stock' THEN
        IF NEW.actor_id=scope.actor AND NEW.wallet=scope.wallet THEN RETURN NEW; END IF;
    ELSIF TG_TABLE_NAME='orders' THEN
        IF NEW.id=scope.order_id AND NEW.payment_id=scope.payment_id
            AND NEW.service='fragment_stars' AND NEW.user_id=scope.actor AND NEW.state='quoted'
            THEN RETURN NEW; END IF;
    ELSIF TG_TABLE_NAME='fragment_sales' THEN
        IF NEW.order_id=scope.order_id AND NEW.wallet=scope.wallet
            AND NEW.fee_reserve=scope.fee_cap AND NEW.nano<=scope.cap-NEW.fee_reserve
            AND EXISTS (
                SELECT FROM shop.orders o JOIN shop.fragment_intents i USING(payment_id)
                WHERE o.id=NEW.order_id AND o.user_id=scope.actor AND o.service='fragment_stars'
                  AND o.payment_id=scope.payment_id AND NOT o.sandbox AND o.state='quoted'
                  AND i.customer=scope.actor AND i.phase='identified' AND i.reference=NEW.reference
            ) THEN RETURN NEW; END IF;
    END IF;
    RAISE EXCEPTION 'owner_scope_mismatch';
END $$;
CREATE TRIGGER scope_stock BEFORE INSERT ON shop.ton_stock
    FOR EACH ROW EXECUTE FUNCTION shop.check_fragment_scope();
CREATE TRIGGER scope_orders BEFORE INSERT ON shop.orders
    FOR EACH ROW WHEN (NOT NEW.sandbox AND NEW.service LIKE 'fragment_%')
    EXECUTE FUNCTION shop.check_fragment_scope();
CREATE TRIGGER scope_sales BEFORE INSERT ON shop.fragment_sales
    FOR EACH ROW EXECUTE FUNCTION shop.check_fragment_scope();

CREATE UNIQUE INDEX fragment_owner_proof ON shop.fragment_audit ((detail->>'proof'))
    WHERE reason IN ('owner_chain','owner_receipt');
CREATE UNIQUE INDEX fragment_owner_step ON shop.fragment_audit (order_id,reason)
    WHERE reason IN ('owner_passkey','owner_signed','owner_submit','owner_chain','owner_receipt');

CREATE FUNCTION shop.guard_fragment_owner_order() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog AS $$
BEGIN
    IF (NEW.state='unknown' AND OLD.state<>'reserved')
       OR (NEW.state='delivered' AND OLD.state<>'unknown')
    THEN RAISE EXCEPTION 'owner_state'; END IF;
    IF NEW.state='unknown' AND NOT EXISTS (
        SELECT FROM shop.fragment_audit a JOIN shop.fragment_sales s USING(order_id)
        JOIN shop.fragment_policy p ON p.revision=s.revision
        WHERE a.order_id=NEW.id AND a.actor=NEW.user_id AND a.reason='owner_passkey'
          AND a.detail->>'decision' ~ '^[0-9a-f]{64}$'
          AND a.at<=clock_timestamp() AND a.at>clock_timestamp()-interval '60 seconds'
          AND NEW.expires_at>clock_timestamp() AND NOT p.paused
          AND p.revision=(SELECT max(revision) FROM shop.fragment_policy)
    ) THEN RAISE EXCEPTION 'fresh_passkey_required'; END IF;
    IF OLD.state='unknown' AND (NEW.state<>'delivered' OR NOT EXISTS (
        SELECT FROM shop.fragment_audit a JOIN shop.fragment_audit b USING(order_id)
        JOIN shop.fragment_audit c USING(order_id) JOIN shop.order_results r USING(order_id)
        JOIN shop.fragment_audit signed USING(order_id) JOIN shop.fragment_audit allowed USING(order_id)
        WHERE a.order_id=OLD.id AND a.reason='owner_chain' AND b.reason='owner_receipt'
          AND c.reason='owner_submit' AND c.actor=OLD.user_id AND a.actor=c.actor AND b.actor=c.actor
          AND signed.reason='owner_signed' AND signed.actor=c.actor AND signed.detail=c.detail
          AND allowed.reason='owner_passkey' AND allowed.actor=c.actor
          AND allowed.detail->>'decision'=c.detail->>'decision'
          AND a.detail->>'decision'=c.detail->>'decision' AND b.detail->>'decision'=c.detail->>'decision'
          AND b.at>=a.at AND b.at<=clock_timestamp() AND b.at>clock_timestamp()-interval '60 seconds'
          AND a.detail->>'attempt'=b.detail->>'attempt' AND a.detail->>'attempt'=c.detail->>'attempt'
          AND a.detail->>'signed'=c.detail->>'signed'
          AND a.detail->>'proof' ~ '^[0-9a-f]{64}$'
          AND b.detail->>'proof'=encode(r.receipt,'hex') AND (a.detail->>'fee')::bigint=r.fee_units
    )) THEN RAISE EXCEPTION 'reconcile_only'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER protect_owner_order BEFORE UPDATE OF state ON shop.orders
    FOR EACH ROW WHEN (NOT OLD.sandbox AND OLD.service='fragment_stars' AND OLD.state<>NEW.state)
    EXECUTE FUNCTION shop.guard_fragment_owner_order();
COMMIT;
