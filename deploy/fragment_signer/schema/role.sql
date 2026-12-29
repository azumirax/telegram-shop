-- فقط پس از ایجاد نقش مستقل بدون عضویت مدیریتی در پایگاه خصوصی
GRANT USAGE ON SCHEMA shop TO owner_purchase;
GRANT SELECT, UPDATE(singleton) ON shop.settings,shop.fragment_owner_scope TO owner_purchase;
GRANT SELECT ON shop.fragment_policy,shop.ton_sales,shop.fragment_intents TO owner_purchase;
GRANT SELECT,INSERT,UPDATE(state) ON shop.orders TO owner_purchase;
GRANT SELECT,INSERT ON shop.order_events,shop.order_results,shop.ton_stock,shop.fragment_sales,shop.fragment_audit TO owner_purchase;
GRANT USAGE ON SEQUENCE shop.fragment_audit_id_seq,shop.order_events_id_seq TO owner_purchase;
GRANT INSERT ON shop.ton_notices TO owner_purchase;
