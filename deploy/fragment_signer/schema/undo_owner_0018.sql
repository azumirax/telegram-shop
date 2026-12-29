-- فقط پیش از هر هزینه و درخواست مرتبط
BEGIN;
SET LOCAL lock_timeout='5s';
LOCK TABLE shop.fragment_owner_scope,shop.orders,shop.fragment_sales,shop.ton_stock IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
 IF EXISTS(SELECT FROM shop.fragment_owner_scope) OR EXISTS(SELECT FROM shop.ton_stock WHERE NOT sandbox)
 OR EXISTS(SELECT FROM shop.fragment_sales WHERE NOT sandbox) OR EXISTS(SELECT FROM shop.orders WHERE service='fragment_owner_50')
 THEN RAISE EXCEPTION 'owner_data_present'; END IF;
END $$;
DROP TRIGGER require_owner_event ON shop.orders;
DROP FUNCTION shop.guard_fragment_owner_order();
DROP TRIGGER require_order_event ON shop.orders;
CREATE CONSTRAINT TRIGGER require_order_event AFTER INSERT OR UPDATE ON shop.orders
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION shop.guard_order();
DROP TRIGGER owner_audit_guard ON shop.fragment_audit;
DROP FUNCTION shop.protect_owner_audit();
DROP INDEX shop.owner_paid_once,shop.owner_once_per_step,shop.owner_evidence_once;
DROP TRIGGER scope_stock ON shop.ton_stock;
DROP TRIGGER scope_sales ON shop.fragment_sales;
DROP TRIGGER scope_orders ON shop.orders;
DROP FUNCTION shop.check_fragment_scope();
ALTER TABLE shop.fragment_sales DROP CONSTRAINT owner_sale, ALTER COLUMN revision SET NOT NULL,
 ADD CONSTRAINT fragment_sales_sandbox_check CHECK(sandbox),
 ADD CONSTRAINT fragment_sales_replacement_check CHECK(replacement>0),
 ADD CONSTRAINT fragment_sales_recipient_check CHECK(recipient IN ('demo_self','demo_user','demo_channel'));
ALTER TABLE shop.ton_sales DROP CONSTRAINT no_owner_wallet;
ALTER TABLE shop.ton_stock DROP CONSTRAINT owner_stock,
 ADD CONSTRAINT ton_stock_sandbox_check CHECK(sandbox), ADD CONSTRAINT ton_stock_cost_check CHECK(cost>0),
 ADD CONSTRAINT ton_stock_nano_check CHECK(nano>0);
DROP INDEX shop.one_fragment_owner_purchase;
ALTER TABLE shop.orders DROP CONSTRAINT order_charge, ADD CONSTRAINT orders_total_check CHECK(total>0);
DROP TABLE shop.fragment_owner_scope;
COMMIT;
