"""حساب‌های ساختگی برای پروژه موقت Compose در آزمون یکپارچه."""

from app.passwords import hash_password

if __name__ == "__main__":
    print("SHOP_OWNER_ID=101")
    print("SHOP_MANAGER_ID=202")
    for role in ("owner", "manager"):
        print(f"SHOP_{role.upper()}_USERNAME={role}")
        digest = hash_password(f"synthetic{role.title()}Test")
        print(f"SHOP_{role.upper()}_HASH={digest}")
