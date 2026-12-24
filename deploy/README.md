# نصب و استقرار آزمایشی فروشگاه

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

PostgreSQL و Redis فقط شبکهٔ داخلی دارند. وب و API با یک فرایند روی آدرس محلی میزبان در پورت ۸۷۶۵ در دسترس‌اند. پروفایل اختیاری telegram فقط برای دریافت پیام‌های ربات آزمایشی است. migrate باید با صفر تمام شود و سه سرویس دیگر healthy باشند. live باید ok و ready باید ready بدهد. پاسخ ۵۰۳ یعنی نسخهٔ طرح یا اتصال PostgreSQL یا Redis آماده نیست. لاگ api را برای نتیجهٔ بررسی سرویس‌ها ببینید. برای بررسی بازیابی از دستور زیر استفاده کنید و پس از سالم شدن سرویس‌ها دوباره وضعیت و دادهٔ ساختگی را کنترل کنید.

```sh
docker compose restart --no-deps postgres redis api
```

## راه‌اندازی فاز دوم

ساخت پنل با Node 24 و `npm ci` در مرحلهٔ مجزای Docker انجام می‌شود. در میزبان فقط Docker لازم است. برای اجرای سرویس‌های پایه از همان فرمان‌های بالا استفاده کنید. بدون اطلاعات ورود معتبر، مسیرهای مدیریتی پاسخ ۵۰۳ می‌دهند و دسترسی پیش‌فرضی ساخته نمی‌شود.

تنظیمات زیر فقط در فایل خصوصی همان محیط با مجوز ۶۰۰ نگهداری شوند. اطلاعات اتصال و دسترسی را در آرگومان‌های خط فرمان، تاریخچهٔ پوسته یا گزارش عمومی قرار ندهید.

| متغیر | کاربرد |
|---|---|
| `SHOP_OWNER_ID` و `SHOP_MANAGER_ID` | شناسهٔ عددی مثبت و متمایز حساب‌های تلگرام. مقدار صفر برای مدیر یعنی هنوز تعیین نشده است |
| `SHOP_OWNER_NAME` و `SHOP_MANAGER_NAME` | نام نمایشی، حداکثر ۶۴ نویسه. پیش‌فرض «مالک» و «مدیر» |
| `SHOP_OWNER_USERNAME` و `SHOP_MANAGER_USERNAME` | نام‌های ورود یکتا و حساس به حروف، حداکثر ۶۴ نویسه |
| `SHOP_OWNER_HASH` و `SHOP_MANAGER_HASH` | خروجی تابع `app.passwords.hash_password` برای هر حساب با نمک مستقل. رمز خام وارد محیط اجرای برنامه نمی‌شود |
| `SHOP_BOT_TOKEN` و `SHOP_BOT_USERNAME` | توکن خصوصی ربات آزمایشی و نام کاربری آن بدون علامت @ برای پیوند ویرایش. فقط فرایند ربات توکن می‌گیرد |
| `SHOP_PANEL_PORT` و `SHOP_PANEL_ORIGIN` | پورت محلی و مبدأ دقیق مرورگر. پیش‌فرض ۸۷۶۵ و `http://127.0.0.1:8765` بدون مسیر یا اسلش پایانی |

برای ساخت هش در محیط خصوصی با وابستگی‌های قفل‌شده می‌توان از دستور زیر استفاده کرد. نام فایل مقصد باید تازه باشد. خروجی را در تنظیمات خصوصی حساب مربوط قرار دهید.

```sh
umask 077
.venv/bin/python -c 'import getpass, pathlib; from app.passwords import hash_password; digest=hash_password(getpass.getpass()); pathlib.Path(".env.hash").open("x").write(digest+"\n")'
```

پس از تنظیم ربات آزمایشی جدا، مطمئن شوید پردازشگر یا Webhook دیگری به آن وصل نیست. فقط یک نمونه اجرا شود. افزودن یا چرخش اعتبار محیط به ایجاد دوبارهٔ سرویس مرتبط نیاز دارد. تنظیمات محصول از پنل بدون ریستارت اعمال می‌شوند.

```sh
docker compose --profile telegram up --build --wait --wait-timeout 120
docker compose --profile telegram ps -a
```

از رایانهٔ دارای دسترسی SSH به سرور، نام مستعار خصوصی خود را به جای `STAGING_ALIAS` بگذارید و اتصال را باز نگه دارید.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 STAGING_ALIAS
```

در همان رایانه `http://127.0.0.1:8765/admin/` را باز کنید. ورود فقط با نام کاربری و رمز است. نشست ۳۰ دقیقه اعتبار دارد. تلاش ناموفق برای هر نام به ۵ بار در ۵ دقیقه و مجموع تلاش‌های پنل به ۱۲ بار در دقیقه محدود است. درخواست تغییردهنده باید مبدأ یکسان و پس از ورود، توکن CSRF داشته باشد. برای دامنهٔ آینده، پس از تصمیم مالک، پراکسی HTTPS را روی همین سرویس محلی قرار دهید و `SHOP_PANEL_ORIGIN` را به نشانی دقیق HTTPS تغییر دهید. در این حالت کوکی امن می‌شود و پیوند وب در تلگرام قابل نمایش است. دستورهای این سند دسترسی عمومی ایجاد نمی‌کنند.

## توسعه و آزمون

با uv نسخهٔ 0.13.9 و Python 3.12 فرمان‌های زیر را اجرا کنید. آزمون یکپارچهٔ tests/test_compose.py فقط در پروژهٔ موقت CI با دادهٔ ساختگی اجرا می‌شود و شامل قطع Redis و برگشت طرح است.

```sh
uv sync --locked
uv run --locked ruff format --check app migrations tests
uv run --locked ruff check app migrations tests
uv run --locked mypy app migrations tests
uv run --locked python -m pytest -q tests --ignore=tests/test_compose.py
```

برای پنل در `frontend/` با Node 24 اجرا کنید.

```sh
npm ci
npm run typecheck
npm run test
npm run build
npx playwright install chromium
npm run e2e
```

حساب‌های `scripts/ci_panel.py` فقط برای پروژهٔ موقت CI با محیط test هستند. آزمون‌های واقعی Compose و مرورگر متصل به آن، از جمله توقف Redis و تغییر نسخهٔ طرح، فقط مطابق گردش کار CI اجرا شوند. اجرای آن‌ها روی دادهٔ کاربری مجاز نیست.

## برگشت

پیش از ارتقای بعدی، شناسهٔ کامیت قبلی و نسخهٔ طرح را ثبت و از PostgreSQL پشتیبان خصوصی قابل بازیابی بگیرید. با هر Migration شناسهٔ مورد انتظار در app/main.py و تست آن را هماهنگ کنید. در نصب اول نسخهٔ پیشین وجود ندارد. برای توقف، docker compose down را بدون حذف volume اجرا کنید. برای بازگشت طرح پایه فقط روی دادهٔ موقت با اسکیمای خالی shop از فرمان‌های زیر استفاده کنید. برگشت در صورت وجود اشیای وابسته متوقف می‌شود. حذف آبشاری انجام ندهید.

```sh
docker compose stop api
docker compose run --rm --no-deps migrate alembic downgrade base
docker compose up --wait
```

دستور آخر مجدداً طرح را ارتقا می‌دهد. برای برگشت کد در نسخه‌های بعد، پیش از اجرای دوباره، سازگاری طرح را بررسی و کامیت پیشین را با ساخت مجدد اجرا کنید.

### برگشت از 0002 به 0001

ابتدا از نسخه و دادهٔ فعلی پشتیبان بگیرید. قبل از بازگشت کد، ربات و API را متوقف و از تصویر فعلی برای تغییر نسخهٔ طرح استفاده کنید. شناسهٔ کد پیشین را از سوابق همان استقرار بگیرید.

```sh
docker compose --profile telegram stop bot api
docker compose run --rm --no-deps migrate alembic downgrade 0001
git switch --detach <previous-commit>
docker compose up --build --wait --wait-timeout 120
```

در صورت ثبت تغییر، جدول‌های تنظیمات و فعالیت در طرح `phase2_saved` باقی می‌مانند و ارتقای بعدی آن‌ها را برمی‌گرداند. اگر هیچ تغییری ثبت نشده باشد فقط جدول‌های تازهٔ پیش‌فرض حذف می‌شوند. از حذف volume یا حذف آبشاری استفاده نکنید.
