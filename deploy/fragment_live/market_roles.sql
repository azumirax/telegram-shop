-- پایگاه تجاری مشتری، پس از مهاجرت عادی. این فایل رمز نمی‌گیرد و ورود را فعال نمی‌کند.
BEGIN;
DO $$
DECLARE account text;
BEGIN
  IF to_regclass('shop.fragment_owner_scope') IS NOT NULL
      OR to_regclass('shop.sales_control') IS NULL THEN
    RAISE EXCEPTION 'Customer schema required';
  END IF;
  FOREACH account IN ARRAY ARRAY['market_broker','market_authority'] LOOP
    IF EXISTS (SELECT FROM pg_roles WHERE rolname=account AND
        (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
        OR EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles r ON m.member=r.oid
                   WHERE r.rolname=account) THEN
      RAISE EXCEPTION 'Unexpected role privileges';
    END IF;
    IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname=account) THEN
      EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT',account);
    END IF;
  END LOOP;
END $$;
GRANT USAGE ON SCHEMA shop TO market_broker, market_authority;
GRANT SELECT,UPDATE(singleton) ON shop.sales_control,shop.rules TO market_broker,market_authority;
GRANT SELECT(user_id,created_at,phone_suffix,verified_at,full_at),UPDATE(user_id)
  ON shop.customers TO market_broker,market_authority;
GRANT SELECT,UPDATE(id) ON shop.orders TO market_authority;
GRANT SELECT ON shop.fragment_policy,shop.fragment_intents,shop.fragment_sales,shop.order_events,
  shop.journal,shop.ton_stock,shop.ton_sales,shop.order_results TO market_broker,market_authority;
GRANT SELECT,INSERT ON shop.fragment_audit TO market_broker,market_authority;
GRANT USAGE ON SEQUENCE shop.fragment_audit_id_seq TO market_broker,market_authority;

GRANT SELECT,UPDATE(singleton) ON shop.settings TO market_broker;
GRANT SELECT,UPDATE(state) ON shop.orders TO market_broker;
GRANT SELECT ON shop.ton_invoices,shop.ton_incoming,shop.ton_supply,shop.ton_simulated TO market_broker;
GRANT SELECT(id,user_id,sandbox,state,amount) ON shop.deposits TO market_broker;
GRANT INSERT ON shop.fragment_policy,shop.fragment_intents,shop.order_events,shop.ton_notices,
  shop.order_results TO market_broker;
GRANT INSERT(user_id,order_id,ton_invoice_id,refund_order_id,amount,balance_after,sandbox)
  ON shop.journal TO market_broker;
COMMIT;
