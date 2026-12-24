# نصب و استقرار زیرساخت

برای هر محیط یک پوشه، نام پروژهٔ Compose و فایل خصوصی مستقل داشته باشید. روی Linux با Git، Python 3.12، Docker و Compose v2 از ریشهٔ مخزن اجرا کنید. نسخهٔ آزمایش را از [تحویل](../HANDOFF.md) بردارید. در استقرار، ابتدا مقصد خصوصی و نسخهٔ در حال اجرا را تطبیق دهید و تغییرات محلی را حفظ کنید.

```sh
git fetch origin
git switch --detach <commit>
sh scripts/configure.sh staging
docker compose config --quiet
docker compose up --build --wait --wait-timeout 100
docker compose ps -a
docker compose exec -T api python -c 'import urllib.request as u; print([u.urlopen("http://localhost:8000/"+p).read() for p in ("live","ready")])'
```

خط ساخت تنظیمات فقط برای نصب اول است. برای توسعه به جای staging از development استفاده کنید. اسکریپت با مجوز ۶۰۰ فایل .env را می‌سازد و آن را بازنویسی نمی‌کند. SHOP_ENVIRONMENT محیط را مشخص می‌کند. POSTGRES_PASSWORD برای راه‌اندازی اولیه، SHOP_DB_PASSWORD برای نقش غیرابرکاربر برنامه و SHOP_REDIS_PASSWORD برای Redis جداگانه تولید می‌شوند. از قالب تولیدی ۶۴ رقم هگز کوچک استفاده کنید. SHOP_TIMEOUT مهلت آمادگی بر حسب ثانیه است و پیش‌فرض ۳ دارد. فایل را خصوصی پشتیبان بگیرید. تغییر رمز در فایل به تنهایی رمز پایگاه دادهٔ موجود را عوض نمی‌کند. خروجی کامل config و inspect را منتشر نکنید.

شبکه داخلی است و پورتی روی میزبان باز نمی‌شود. یک فرایند API اجرا می‌شود. migrate باید با صفر تمام شود و سه سرویس دیگر healthy باشند. live باید ok و ready باید ready بدهد. پاسخ ۵۰۳ یعنی نسخهٔ طرح یا اتصال PostgreSQL یا Redis آماده نیست. لاگ api را برای نتیجهٔ بررسی سرویس‌ها ببینید. برای بررسی بازیابی از دستور زیر استفاده کنید و پس از سالم شدن سرویس‌ها دوباره وضعیت و دادهٔ ساختگی را کنترل کنید.

```sh
docker compose restart --no-deps postgres redis api
```

## توسعه و آزمون

با uv نسخهٔ 0.13.9 و Python 3.12 فرمان‌های زیر را اجرا کنید. آزمون یکپارچهٔ tests/test_compose.py فقط در پروژهٔ موقت CI با دادهٔ ساختگی اجرا می‌شود و شامل قطع Redis و برگشت طرح است.

```sh
uv sync --locked
uv run --locked ruff format --check app migrations tests
uv run --locked ruff check app migrations tests
uv run --locked mypy app migrations tests
uv run --locked python -m pytest -q tests --ignore=tests/test_compose.py
```

## برگشت

پیش از ارتقای بعدی، شناسهٔ کامیت قبلی و نسخهٔ طرح را ثبت و از PostgreSQL پشتیبان خصوصی قابل بازیابی بگیرید. با هر Migration شناسهٔ مورد انتظار در app/main.py و تست آن را هماهنگ کنید. در نصب اول نسخهٔ پیشین وجود ندارد. برای توقف، docker compose down را بدون حذف volume اجرا کنید. برای بازگشت طرح پایه فقط روی دادهٔ موقت با اسکیمای خالی shop از فرمان‌های زیر استفاده کنید. برگشت در صورت وجود اشیای وابسته متوقف می‌شود. حذف آبشاری انجام ندهید.

```sh
docker compose stop api
docker compose run --rm --no-deps migrate alembic downgrade base
docker compose up --wait
```

دستور آخر مجدداً طرح را ارتقا می‌دهد. برای برگشت کد در نسخه‌های بعد، پیش از اجرای دوباره، سازگاری طرح را بررسی و کامیت پیشین را با ساخت مجدد اجرا کنید.
