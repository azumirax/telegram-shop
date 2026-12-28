#!/bin/sh
# فقط در خروجی پاک git archive روی میزبان آزمایشی کوچک با سازنده کلاسیک Docker.
set -eu
umask 077
test "$#" = 1 && printf '%s\n' "$1" | grep -qxE '[0-9a-f]{7,40}' || exit 2
test -f deploy/fragment_live/Dockerfile
cmp -s .dockerignore deploy/fragment_live/Dockerfile.dockerignore || exit 2

# همین قفل برای هر آزمون موقت سنگین در همان حساب استقرار استفاده می‌شود.
exec 9>"$HOME/.starino-fragment-work.lock"
flock -n 9 || { echo staging_busy; exit 1; }
awk '
    /^MemAvailable:/ {m=$2}
    /^SwapFree:/ {s=$2}
    END {exit !(m >= 384*1024 && s >= 1450*1024)}
' /proc/meminfo || { echo insufficient_memory; exit 1; }
awk '/^full / {split($2,x,"="); ok=(x[2]+0 < 1)} END {exit !ok}' \
    /proc/pressure/memory || { echo memory_pressure; exit 1; }

# در این میزبان buildx نصب نیست. هرگز با تغییر سازنده، محدودیت‌ها را بی‌اثر نکنید.
if sudo -n docker buildx version >/dev/null 2>&1; then
    echo check_builder_limits
    exit 1
fi
sudo -n docker build --pull=false --memory=320m --memory-swap=448m \
    --cpu-period=100000 --cpu-quota=65000 \
    -f deploy/fragment_live/Dockerfile -t "starino-fragment:$1" .
