#!/bin/sh
set -euC
case "${1:-}" in development|test|staging) ;; *) exit 2;; esac
umask 077
python3 - "$1" > .env <<'PY'
import secrets
import sys

print("SHOP_ENVIRONMENT=" + sys.argv[1])
for name in ("POSTGRES_PASSWORD", "SHOP_DB_PASSWORD", "SHOP_REDIS_PASSWORD"):
    print(name + "=" + secrets.token_hex(32))
PY
