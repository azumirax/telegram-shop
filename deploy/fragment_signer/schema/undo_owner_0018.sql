-- بازگشت فقط پیش از پیکربندی یا ثبت داده واقعی، بدون حذف سابقه
BEGIN;
SET LOCAL lock_timeout = '5s';
LOCK TABLE shop.fragment_owner_scope IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS(SELECT FROM shop.fragment_owner_scope)
       OR EXISTS(SELECT FROM shop.ton_stock WHERE NOT sandbox)
       OR EXISTS(SELECT FROM shop.fragment_sales WHERE NOT sandbox)
    THEN RAISE EXCEPTION 'owner_data_present'; END IF;
END $$;
DROP TRIGGER protect_owner_order ON shop.orders;
DROP FUNCTION shop.guard_fragment_owner_order();
DROP INDEX shop.fragment_owner_step;
DROP INDEX shop.fragment_owner_proof;
DROP TRIGGER scope_sales ON shop.fragment_sales;
DROP TRIGGER scope_orders ON shop.orders;
DROP TRIGGER scope_stock ON shop.ton_stock;
DROP FUNCTION shop.check_fragment_scope();
ALTER TABLE shop.fragment_sales DROP CONSTRAINT owner_sale,
    ADD CONSTRAINT fragment_sales_sandbox_check CHECK(sandbox),
    ADD CONSTRAINT fragment_sales_recipient_check CHECK(recipient IN ('demo_self','demo_user','demo_channel'));
ALTER TABLE shop.ton_sales DROP CONSTRAINT no_owner_wallet;
ALTER TABLE shop.ton_stock DROP CONSTRAINT owner_stock,
    ADD CONSTRAINT ton_stock_sandbox_check CHECK(sandbox);
DROP TABLE shop.fragment_owner_scope;
COMMIT;
