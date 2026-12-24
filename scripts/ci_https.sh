#!/bin/sh
# فقط در پروژهٔ موقت CI پس از آزمون مرورگر
set -eu
test "${CI:-}" = true
grep -qx SHOP_ENVIRONMENT=test .env
export SHOP_PANEL_ORIGIN=https://panel.example.test
tmp="$(mktemp -d)"
export TLS_FIXTURE="$tmp"

proxy_compose() {
    docker compose -f compose.yaml -f deploy/https.yaml -f "$tmp/test.yaml" "$@"
}

# درگاه محلی و صادرکنندهٔ آزمایشی، بدون درخواست گواهی عمومی
sed '/^\s*tls {$/,/^\t}$/c\	tls internal' deploy/Caddyfile > "$tmp/Caddyfile"
grep -q 'tls internal' "$tmp/Caddyfile"
chmod 644 "$tmp/Caddyfile"
cat > "$tmp/test.yaml" <<'EOF'
services:
  panel-proxy:
    ports: !override ["127.0.0.1:16443:8443"]
    volumes:
      - ${TLS_FIXTURE}/Caddyfile:/etc/caddy/Caddyfile:ro
EOF
docker compose -f compose.yaml -f deploy/https.yaml run --rm --no-deps panel-proxy caddy validate --config /etc/caddy/Caddyfile
proxy_compose up -d --no-deps --wait --wait-timeout 60 api panel-proxy
for attempt in $(seq 1 15); do
    if proxy_compose cp panel-proxy:/data/caddy/pki/authorities/local/root.crt "$tmp/ca.crt" 2>/dev/null; then
        break
    fi
    sleep 1
done
.venv/bin/python scripts/check_https.py "$tmp/ca.crt"
