-- فقط پایگاه اختصاصی اتصال. روی ارتقای عادی فروشگاه اجرا نمی‌شود.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog;
DO $$
BEGIN
 IF (SELECT version_num FROM public.alembic_version) IS DISTINCT FROM '0018'
   OR EXISTS (SELECT FROM shop.ton_stock WHERE wallet='21878eed-c693-507f-a2b0-d9026f3a9663')
   OR EXISTS (SELECT FROM shop.ton_sales WHERE wallet='21878eed-c693-507f-a2b0-d9026f3a9663')
   OR EXISTS (SELECT FROM shop.fragment_sales WHERE wallet='21878eed-c693-507f-a2b0-d9026f3a9663')
   OR EXISTS (SELECT FROM shop.orders WHERE service='fragment_owner_50')
   OR (SELECT count(*) FROM shop.customers)<>1
 THEN RAISE EXCEPTION 'incompatible_schema'; END IF;
END $$;

CREATE TABLE shop.fragment_owner_scope (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    actor bigint NOT NULL REFERENCES shop.customers(user_id) CHECK(actor>0),
    wallet uuid NOT NULL UNIQUE CHECK(wallet='21878eed-c693-507f-a2b0-d9026f3a9663'),
    fee_cap bigint NOT NULL CHECK(fee_cap>0),
    stopped boolean NOT NULL DEFAULT false
);
REVOKE ALL ON shop.fragment_owner_scope FROM PUBLIC;
CREATE TRIGGER protect_fragment_owner_scope BEFORE UPDATE OF singleton,actor,wallet,fee_cap OR DELETE OR TRUNCATE
    ON shop.fragment_owner_scope FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable();

-- صفر فقط به معنی نبود فروش تومانی برای هزینه مالک است.
ALTER TABLE shop.orders DROP CONSTRAINT orders_total_check,
    ADD CONSTRAINT order_charge CHECK (
       (service='fragment_owner_50' AND NOT sandbox AND total=0) OR
       (service<>'fragment_owner_50' AND total>0));
CREATE UNIQUE INDEX one_fragment_owner_purchase ON shop.orders ((true))
    WHERE service='fragment_owner_50' AND state IN ('quoted','reserved','unknown','delivered');
ALTER TABLE shop.ton_stock DROP CONSTRAINT ton_stock_sandbox_check,
    DROP CONSTRAINT ton_stock_cost_check, DROP CONSTRAINT ton_stock_nano_check,
    ADD CONSTRAINT owner_stock CHECK (
      (sandbox AND wallet<>'21878eed-c693-507f-a2b0-d9026f3a9663' AND cost>0 AND nano>0)
      OR (NOT sandbox AND wallet='21878eed-c693-507f-a2b0-d9026f3a9663' AND cost=0 AND nano<>0));
ALTER TABLE shop.ton_sales ADD CONSTRAINT no_owner_wallet CHECK(wallet<>'21878eed-c693-507f-a2b0-d9026f3a9663');
ALTER TABLE shop.fragment_sales DROP CONSTRAINT fragment_sales_sandbox_check,
    DROP CONSTRAINT fragment_sales_recipient_check, DROP CONSTRAINT fragment_sales_replacement_check,
    ALTER COLUMN revision DROP NOT NULL,
    ADD CONSTRAINT owner_sale CHECK (
        (sandbox AND wallet<>'21878eed-c693-507f-a2b0-d9026f3a9663'
         AND replacement>0 AND revision IS NOT NULL AND recipient IN ('demo_self','demo_user','demo_channel'))
        OR (NOT sandbox AND wallet='21878eed-c693-507f-a2b0-d9026f3a9663'
            AND replacement=0 AND revision IS NULL AND recipient='verified_self' AND amount=50
            AND winners IS NULL AND fee_estimate>0 AND octet_length(reference)=32));

CREATE FUNCTION shop.check_fragment_scope() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE s shop.fragment_owner_scope;
BEGIN
    SELECT * INTO s FROM shop.fragment_owner_scope WHERE singleton;
    IF NOT FOUND OR s.stopped THEN RAISE EXCEPTION 'owner_scope_closed'; END IF;
    IF TG_TABLE_NAME='orders' THEN
        IF NEW.user_id=s.actor AND NEW.service='fragment_owner_50' AND NEW.state='quoted'
           AND NEW.id<>NEW.payment_id AND NEW.expires_at>clock_timestamp() THEN RETURN NEW; END IF;
    ELSIF TG_TABLE_NAME='ton_stock' THEN
        IF NEW.wallet=s.wallet AND NEW.actor_id=s.actor AND NOT EXISTS
          (SELECT FROM shop.orders WHERE service='fragment_owner_50' AND state IN ('reserved','unknown','delivered'))
          THEN RETURN NEW; END IF;
    ELSIF TG_TABLE_NAME='fragment_sales' THEN
        IF NEW.wallet=s.wallet AND NEW.fee_reserve<=s.fee_cap AND EXISTS (
             SELECT FROM shop.orders o JOIN shop.fragment_intents i USING(payment_id)
             WHERE o.id=NEW.order_id AND o.service='fragment_owner_50' AND o.user_id=s.actor
                AND o.state='quoted' AND i.customer=s.actor AND i.phase='identified' AND i.reference=NEW.reference
          ) THEN RETURN NEW; END IF;
    END IF;
    RAISE EXCEPTION 'owner_scope_mismatch';
END $$;
CREATE TRIGGER scope_stock BEFORE INSERT ON shop.ton_stock FOR EACH ROW WHEN (NOT NEW.sandbox)
    EXECUTE FUNCTION shop.check_fragment_scope();
CREATE TRIGGER scope_orders BEFORE INSERT ON shop.orders FOR EACH ROW
    WHEN (NOT NEW.sandbox AND NEW.service LIKE 'fragment%') EXECUTE FUNCTION shop.check_fragment_scope();
CREATE TRIGGER scope_sales BEFORE INSERT ON shop.fragment_sales FOR EACH ROW WHEN (NOT NEW.sandbox)
    EXECUTE FUNCTION shop.check_fragment_scope();

CREATE UNIQUE INDEX owner_paid_once ON shop.fragment_audit ((true)) WHERE reason='owner_submit';
CREATE UNIQUE INDEX owner_once_per_step ON shop.fragment_audit(order_id,reason)
    WHERE reason IN ('owner_confirmed','owner_signed','owner_submit','owner_sent','owner_chain',
        'owner_receipt','owner_reported','owner_done','owner_unknown');
CREATE UNIQUE INDEX owner_evidence_once ON shop.fragment_audit ((detail->>'proof'))
    WHERE reason IN ('owner_chain','owner_receipt');
CREATE FUNCTION shop.protect_owner_audit() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
 IF NEW.reason LIKE 'owner%' AND (current_user='monitor' OR NOT EXISTS (
   SELECT FROM shop.orders WHERE id=NEW.order_id AND user_id=NEW.actor AND service='fragment_owner_50'
 )) THEN RAISE EXCEPTION 'owner_audit_denied'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER owner_audit_guard BEFORE INSERT ON shop.fragment_audit FOR EACH ROW
    EXECUTE FUNCTION shop.protect_owner_audit();

-- نگهبان اصلی برای تمام خدمات دیگر عینا باقی می‌ماند.
DROP TRIGGER require_order_event ON shop.orders;
CREATE CONSTRAINT TRIGGER require_order_event AFTER INSERT OR UPDATE ON shop.orders
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.service<>'fragment_owner_50')
    EXECUTE FUNCTION shop.guard_order();
CREATE FUNCTION shop.guard_fragment_owner_order() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE approval jsonb;
BEGIN
 IF NOT EXISTS(SELECT FROM shop.order_events WHERE order_id=NEW.id AND state=NEW.state)
   OR NOT EXISTS(SELECT FROM shop.fragment_sales WHERE order_id=NEW.id AND NOT sandbox)
   OR (TG_OP='INSERT' AND NEW.state<>'quoted')
   OR (TG_OP='UPDATE' AND NOT (
      (OLD.state='quoted' AND NEW.state IN ('cancelled','expired','reserved')) OR
      (OLD.state='reserved' AND NEW.state IN ('unknown','failed')) OR
      (OLD.state='unknown' AND NEW.state='delivered')))
 THEN RAISE EXCEPTION 'owner_state'; END IF;
 IF NEW.state IN ('reserved','unknown') THEN
    SELECT a.detail INTO approval FROM shop.fragment_audit a
     JOIN shop.fragment_owner_scope p ON p.actor=a.actor AND NOT p.stopped
     WHERE a.order_id=NEW.id AND a.actor=NEW.user_id AND a.reason='owner_confirmed'
       AND a.detail->>'decision' ~ '^[0-9a-f]{64}$' AND a.detail->>'payment'=NEW.payment_id::text
       AND a.at<=clock_timestamp() AND a.at>clock_timestamp()-interval '60 seconds'
       AND NEW.expires_at>clock_timestamp();
    IF approval IS NULL OR (NEW.state='unknown' AND NOT EXISTS (
      SELECT FROM shop.order_events e WHERE e.order_id=NEW.id AND e.state='unknown'
        AND e.detail->>'decision'=approval->>'decision' AND e.detail->>'seqno'=approval->>'seqno'
        AND e.detail->>'fragment_wallet'='21878eed-c693-507f-a2b0-d9026f3a9663'
        AND encode(e.reference,'hex')=approval->>'digest'
    )) THEN RAISE EXCEPTION 'owner_confirmation_required'; END IF;
 END IF;
 IF NEW.state='failed' AND (EXISTS (SELECT FROM shop.fragment_audit WHERE order_id=NEW.id
   AND reason IN ('owner_signed','owner_submit')) OR NOT EXISTS(SELECT FROM shop.order_results
   WHERE order_id=NEW.id AND receipt IS NULL AND cost=0 AND fee=0 AND fee_units=0 AND profit=0))
 THEN RAISE EXCEPTION 'reconcile_only'; END IF;
 IF NEW.state='delivered' AND NOT EXISTS (
   SELECT FROM shop.fragment_audit c JOIN shop.fragment_audit r USING(order_id)
    JOIN shop.fragment_audit t USING(order_id) JOIN shop.fragment_audit sig USING(order_id)
    JOIN shop.fragment_audit a USING(order_id) JOIN shop.order_results x USING(order_id)
    JOIN shop.fragment_sales f USING(order_id)
    WHERE c.order_id=NEW.id AND c.reason='owner_chain' AND r.reason='owner_receipt'
     AND t.reason='owner_submit' AND sig.reason='owner_signed' AND a.reason='owner_confirmed'
     AND a.detail->>'decision'=t.detail->>'decision' AND t.detail->>'decision'=r.detail->>'decision'
     AND t.detail->>'decision'=c.detail->>'decision' AND t.detail=sig.detail
     AND c.detail->>'attempt'=t.detail->>'attempt' AND r.detail->>'attempt'=t.detail->>'attempt'
     AND c.detail->>'signed'=t.detail->>'signed' AND c.detail->>'proof' ~ '^[0-9a-f]{64}$'
     AND c.detail->>'destination_tx' ~ '^[0-9a-f]{64}$' AND c.at<=r.at
     AND (c.detail->>'amount')::bigint=f.nano AND (c.detail->>'fee')::bigint=x.fee_units
     AND r.detail->>'proof'=encode(x.receipt,'hex') AND x.cost=0 AND x.fee=0 AND x.profit=0
 ) THEN RAISE EXCEPTION 'dual_proof_required'; END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER require_owner_event AFTER INSERT OR UPDATE ON shop.orders
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.service='fragment_owner_50')
    EXECUTE FUNCTION shop.guard_fragment_owner_order();
COMMIT;
