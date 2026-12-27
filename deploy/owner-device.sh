#!/bin/sh
# فقط از کنسول شخصی روی مقصد آزمایش. مقدار کد را فقط داخل ترمینال وارد کنید.
set -eu
umask 077
cd "$(dirname "$0")/.."
test "$#" = 1
case "$1" in
    init|status) set -- -T "$1" ;;
    activate|revoke) test -t 0 && test -t 2 || exit 1; set -- --interactive "$1" ;;
    *) exit 1 ;;
esac
dir="$(dirname "$(pwd -P)")/shop-phase5-device"
exec sudo -n docker compose -p telegram-shop-staging -f compose.yaml -f deploy/https.yaml \
  -f deploy/trial-image.yaml -f deploy/device.yaml --profile telegram \
  run --no-deps --rm --pull never "$1" -v "$dir:/run/shop-device-admin:rw" \
  api python -m app.owner_console "$2"
