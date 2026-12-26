# شبکه TON و مرز اتصال کیف پول

بررسی منابع رسمی در ۵ دی ۱۴۰۵ بر پایه نسخه‌های ثابت زیر انجام شد. این سند نتیجه بررسی کد و قرارداد است. کیف اختصاصی V5R1 تایید شده است. پس از [بررسی اولیه](../TESTING.md#phase4-tests)، [ابزار جداگانه Testnet](../deploy/testnet/README.md) برای دامنه محدود [مصوب](PHASE_FOUR.md#testnet) پیاده شد. [نتایج اجرا](../TESTING.md#phase4-trial) از الزامات آینده اتصال عمومی جدا هستند.

## نتیجه برای قیمت‌گذاری

طبق [معماری](../ARCHITECTURE.md#قیمتگذاری-و-خرید-ton)، نرخ خرید TON با تتر و نرخ تومانی تتر مستقل‌اند. [پیشنهاد حجم دقیق تبدیل](OMNISTON.md) فقط خواندنی است. [مرجع تتر](SWAP_WALLET.md#phase4-display) در پنل نمایش داده می‌شود. هیچ کدام قیمت عملیاتی تولید نمی‌کنند. در مستندات جدید شبکه نام **Gram** برای دارایی بومی به کار رفته است. نام محصول فروشگاه TON است و هر واحد یک میلیارد nanoTON دارد. نام نماد به تنهایی هویت دارایی یا جهت تبدیل را اثبات نمی‌کند.

| ابزار | قابلیت مرتبط و محدودیت |
|---|---|
| [قرارداد V5R1][v5] | انتقال، نگهداری موجودی، مجوز امضا و افزونه‌ها. متدهای خواندن قرارداد نرخ خرید یا مدرک بهای خرید به دست نمی‌دهند. |
| [TonAPI Rates][rates] | قیمت‌های محاسباتی از استخرها، بازارها و نمودارها برای نمایش هستند. [قرارداد `GET /v2/rates`][rates-api] به صراحت استفاده در تراکنش مالی را منع کرده است. حتی در قطعی منبع اصلی نمی‌توان آن را جایگزین کرد. |
| [Keeper][keeper] | لینک انتقال با مبلغ، متن و مهلت یا باز کردن صفحه خرید، صرافی و تبدیل. لینک Swap فقط صفحه تبدیل را باز می‌کند. [راهنمای پیش‌نویس Signer][signer] امضای آفلاین با QR یا لینک را شرح می‌دهد. این مدارک تعهد قیمت یا API اجرای خودکار خرید را اثبات نمی‌کنند. تصاویر قبلی Keeper برای شناسایی کیف فروشگاه کافی نیستند. |
| [Tonutils][utils] | کتابخانه پایتون برای ساخت پیام، امضا و کار با شبکه. در رابط بررسی‌شده TonAPI متد خرید تضمین‌شده TON در برابر تتر وجود ندارد. |

**شرط اتصال تامین** نام و نسخه سرویس متصل، دسترسی مجاز، جهت خرید، شبکه و هویت USDT، مقدار قابل تامین، واحد و دقت، همه هزینه‌ها، زمان صدور و انقضا، شناسه نرخ قابل اجرا و راه تطبیق آن با سند هزینه واقعی را از قرارداد رسمی همان سرویس احراز کنید. نرخ میانگین بازار، موجودی کیف و تخمین ارسال جای سند خرید را نمی‌گیرند. اگر تنها امکانات کیف، نگهداری و انتقال باشند، صدور قیمت قطعی تا تعیین منبع مجاز با مالک متوقف می‌ماند. این بررسی شامل قرارداد اختصاصی Swap Wallet نیست.

## کیف و مقصد

- برای [V5R1][v5] نسخه کیف و شبکه را همزمان کنترل کنید. شماره شبکه اصلی `-239` و آزمایشی `-3` در ساخت `wallet_id` اثر دارند. شبکه، آدرس، کد نسخه، `get_subwallet_id`، `get_public_key`، `is_signature_allowed`، `get_extensions` و `seqno` را با مشخصات خصوصی کیف تطبیق دهید. دسترسی افزونه می‌تواند مستقل از امضای مالک باشد. افزونه ناشناخته یا تغییر مجوز، ارسال خودکار را متوقف کند.
- V5 از پیام‌های امضاشده داخلی و خارجی، تفویض دسترسی، بازیابی با افزونه، پرداخت دوره‌ای و حداکثر ۲۵۵ پیام خروجی در یک درخواست پشتیبانی می‌کند. تراکنش Gasless به واسطه نیاز دارد. [پیاده‌سازی Tonutils][utils-v5] برای این مسیر به شبکه اصلی و جتون پشتیبانی‌شده محدود است. تخمین آن برای انتقال عادی TON بومی کاربرد ندارد.
- طبق [TEP-2][tep2] و [قالب رسمی نشانی][address] برای مشتری نشانی کاربرپسند ۴۸ نویسه‌ای Base64 یا Base64url با ۳۶ بایت، برچسب معتبر، شناسه زنجیره مجاز، ۳۲ بایت حساب و CRC16-CCITT روی ۳۴ بایت نخست کنترل شود. نشانی خام برای مقایسه داخلی است. پارامترهای شبکه و پرچم‌های ورودی جدا حفظ شوند. پرچم `0x80` روی شبکه اصلی رد شود. برای آزمون فقط مقصد مستقل آزمایشی به کار رود.
- نشان `0x11` الزام برگشت در خطا دارد. نشان `0x51` تنها برای مقصد `uninit` یا `nonexist` اجازه ارسال با `bounce=false` می‌دهد. مقصد فعال در هر دو حالت `bounce=true` دارد. برای مقصد مسدود، نامطمئن یا تغییر وضعیت پس از شبیه‌سازی، پیش از ارسال توقف کنید. یک خطای HTTP به تنهایی مجوز ارسال غیرقابل برگشت به مقصد جدید نیست.
- [Memo متنی][memo] در بدنه پیام داخلی با پیشوند ۳۲ بیتی صفر و سپس UTF-8 در قالب Snake قرار می‌گیرد. از همان بایت‌های تاییدشده مشتری برای مقصد خرید استفاده شود. متن در زنجیره عمومی است. Memo واریز به فروشگاه باید تصادفی، یکتا، مستقل از شناسه کاربر و دقیقا منطبق با فاکتور باشد. پیام رمز شده، داده نامعتبر، بدنه غیرمتنی و اعلان جتون مسیر تطبیق خودکار ندارند.

## قرارداد TonAPI v2

[مشخصات OpenAPI 3.0، نسخه ۲][spec] و [راهنمای دسترسی][auth] مبنا هستند. میزبان‌های HTTPS مجزا `testnet.tonapi.io` و `tonapi.io` با پیشوند `/v2` دارند. دسترسی عمومی REST در مستندات یک درخواست در چهار ثانیه است. سقف توکن‌ها تابع طرح حساب است. کلید در هدر `Authorization: Bearer <token>` و فقط به میزبان ثابت همان محیط فرستاده شود. تنظیم URL توسط کاربر، انتقال توکن با نشانی و دنبال کردن تغییر مسیر مجاز نیست. برای خطای ۴۲۹ مهلت اعلامی و برای خواندن ناموفق فاصله افزایشی رعایت شود.

| متد و مسیر پس از پیشوند | داده مورد استفاده |
|---|---|
| `GET /status` و `GET /blockchain/masterchain-head` | اتصال REST، تاخیر نمایه‌سازی، آخرین شماره و زمان بلوک. پاسخ سالم به تنهایی قطعیت یک تراکنش را ثابت نمی‌کند. |
| `GET /blockchain/accounts/{account_id}` | آدرس، `balance` صحیح به nanoTON، وضعیت، کد، داده، آخرین `lt` و در صورت وجود هش آخرین تراکنش. مانده زنجیره با تعهدات، ذخیره کارمزد و وجوه کاربران تطبیق داده شود. |
| `GET /wallet/{account_id}/seqno` و `GET` یا `POST /blockchain/accounts/{account_id}/methods/{method_name}` | شماره ترتیب و وضعیت قرارداد. موفقیت اجرای متد، کد خروج و نوع داده بررسی شوند. |
| `GET /blockchain/accounts/{account_id}/transactions` | صفحه‌بندی با `after_lt`، `before_lt`، `sort_order` و `limit` بین ۱ و ۱۰۰۰، پیش‌فرض ۱۰۰ و نزولی. پیوستگی سوابق هر حساب با `prev_trans_lt` و `prev_trans_hash` کنترل شود. |
| `POST /traces/emulate` | بدنه JSON با `boc`، نتیجه درخت تخمینی. [نمونه رسمی][emulate-example] از امضای ساختگی و `ignore_signature_check=true` فقط برای شبیه‌سازی استفاده می‌کند. پیام قابل خرج را برای تخمین در اختیار سرویس نگذارید. |
| `POST /blockchain/message` | پیام امضاشده در فیلد `boc` به صورت Base64 یا Hex. پاسخ ۲۰۰ فقط ارسال پیام را گزارش می‌کند. در قرارداد این مسیر، کلید یکتایی درخواست تجاری تعریف نشده است. |
| `GET /blockchain/messages/{msg_id}/transaction`، `GET /blockchain/transactions/{transaction_id}` و `GET /traces/{trace_id}` | جست‌وجو با هش پیام، جزئیات تراکنش و درخت اجرا. شناسه درخت یا هش تراکنش عضو آن برای مسیر آخر پذیرفته می‌شود. |
| `GET /blockchain/masterchain/{masterchain_seqno}/blocks` | در آزمون واقعی، پس از خواندن بلوک تراکنش از اولین مسترچین بعد از `master_ref` حداکثر چهار بلوک خوانده شدند. انطباق شناسه شبکه، شارد، شماره و `root_hash` بلوک لازم است |
| `GET /blockchain/blocks/{block_id}` و `GET /blockchain/masterchain/{masterchain_seqno}/shards` | بررسی ارتباط بلوک تراکنش با زنجیره اصلی از طریق مرجع بخش مربوط و در صورت نیاز زنجیره بلوک‌های قبلی. در صورت ناکافی بودن شواهد قطعیت، تسویه منتظر بماند. |

فیلدهای [Message و Transaction][tx] و [Trace][trace] مرجع داده‌اند. [Actions نمایشی][events] ممکن است تغییر کنند. از آنها برای تصمیم مالی استفاده نشود. [Streaming][stream] منسوخ اعلام شده است. در صورت نیاز به [Webhook][hook]، تعریف در `POST https://rt.tonapi.io/webhooks` و اشتراک `POST /webhooks/{webhook_id}/account-tx/subscribe` به کلید خصوصی API نیاز دارد. مجوز و میزبان تحویل آزمایشی جداگانه بررسی شوند.

برای تحویل اعلان، توکن اختصاصی Webhook از هدر Bearer بررسی شود. رویداد `account_tx` شامل `account_id`، `lt` و `tx_hash` است. هدر `Idempotency-Key` برای تکرار تحویل یکسان است و روی بدنه کوتاه محاسبه می‌شود. جای احراز اصالت و یکتایی تراکنش مالی را نمی‌گیرد. فقط بعد از ذخیره پایدار رویداد پاسخ ۲xx بدهید. طبق مستندات پس از یک هفته شکست، تکرار متوقف می‌شود. در هر حال بازخوانی مستقل تاریخچه ضروری است.

## قرارداد پیشنهادی پردازش

۱. برای [واریز به کیف مشترک][deposits] ابتدا تراکنش دریافت را از شبکه بخوانید. پیام داخلی `int_msg`، حساب و مقصد منطبق، `bounced=false`، موفقیت تراکنش بدون توقف یا برگشت، دارایی بومی با مقدار صحیح `in_msg.value` و Memo منطبق لازم‌اند. `bounce` درخواست برگشت در خطا است و `bounced` برگشتی بودن پیام را نشان می‌دهد. [قطعیت][finality] با ثبت بلوک مربوط در یک بلوک مسترچین حاصل می‌شود. تراکنش ناموفق هم ممکن است نهایی شود. داده موقت، شبیه‌سازی و صرف مشاهده هش کافی نیستند.

۲. زمان دریافت در زنجیره (`utime`) و زمان مشاهده محلی را جدا نگه دارید تا تاخیر سرویس با واریز دیرهنگام اشتباه نشود. هر دریافت نهایی با شناسه شبکه، حساب و هش تراکنش ثبت شود. یکتایی فاکتور تسویه‌شده نیز جدا اعمال شود. اعتبار و سند با تغییر وضعیت فاکتور در یک تراکنش ثبت شوند. واریز بی‌شناسه، دیرهنگام، تکراری با هش تازه یا دارای اختلاف مبلغ برای بررسی بماند. بازپخش همان هش اثر مالی دوباره ندارد. نشانگر `lt` و هش فقط تا آخرین سابقه پیوسته و ثبت‌شده پیش برود.

۳. برای ارسال V5 یک پیام خروجی برای هر سفارش در نظر بگیرید. ترتیب ارسال روی یک کیف هماهنگ باشد. [قرارداد][v5-code] شماره `seqno`، شناسه کیف و `valid_until` را بررسی می‌کند و پیش از پایان اجرای دستورها ممکن است شماره را مصرف کند. [حالت ۳][modes] هزینه ارسال را جدا از مبلغ می‌پردازد و پرچم الزامی `+2` برخی خطاهای ارسال را نادیده می‌گیرد. افزایش شماره یا موفقیت تراکنش مبدا به تنهایی تحویل نیست.

۴. [شبیه‌سازی][emulation] با مبلغ، مقصد، Memo، وضعیت و حالت ارسال همان سفارش انجام شود. تخمین تضمین کارمزد نیست. پیش از تایید و پیش از امضا، تازگی داده‌ها، موجودی، ذخیره، سقف هزینه و کف سود بررسی شوند. تغییر نتیجه به زیان فروشگاه ارسال تازه را متوقف کند. مبلغ سفارش پذیرفته‌شده خودکار افزایش نیابد.

۵. پیش از پخش، شناسه عملیات، نسخه کیف، شبکه، شماره، مهلت، پارامترهای تاییدشده و [هش نرمال پیام خارجی][tep467] را پایدار کنید. [نمونه رسمی جست‌وجو][lookup] همین هش را به مسیر جست‌وجوی پیام می‌دهد. هش نرمال با هش تراکنش مبدا، پیام داخلی و تراکنش مقصد فرق دارد. این چهار مرجع مستقل‌اند. پس از قطع ارتباط یا راه‌اندازی دوباره فقط همان عملیات را جست‌وجو کنید. ۴۰۴، انقضای محلی و خالی بودن یک صفحه سوابق دلیل قطعی عدم اجرا نیستند.

۶. برای موفقیت، تراکنش واقعی مبدا، پیام خروجی ساخته‌شده و ورودی متناظر مقصد با همان هش داخلی، فرستنده، مبلغ، آدرس و بدنه و نتیجه نهایی بدون برگشت لازم است. درخت ناقص یا شبیه‌سازی‌شده، پیام حذف‌شده و ابهام در بازگشت وجوه باید بررسی شوند. تا تعیین نتیجه، رزروها باقی بمانند. در شکست قطعی هزینه واقعی شکست هم ثبت شود.

۷. برای انتقال ساده تک‌خروجی با ورودی خارجی، اختلاف مانده نهایی تراکنش قبلی همان حساب و مانده نهایی تراکنش ارسال، منهای ارزش پیام خروجی، کنترل مستقل هزینه مبدا است. دو نمونه موجودی با فاصله زمانی ممکن است تراکنش دیگری را نیز در بر گیرند. طبق [اجزای کارمزد][fees] هزینه اجرای دستور بخشی از هزینه هدایت است. جمع کردن دوباره همه فیلدهای هزینه یا هزینه همه طرف‌های درخت مجاز نیست. برگشت و پرداخت‌های چندخروجی حسابرسی جدا می‌خواهند. هزینه واقعی تامین از سند خرید و هزینه ارسال از زنجیره به همراه مبنای تبدیل ثبت شوند.

## نکات نسخه و آزمون

بسته‌های [Tonutils 2.5.1](https://pypi.org/project/tonutils/2.5.1/) و [ton-core 0.7.1](https://pypi.org/project/ton-core/0.7.1/) با مجوز MIT و پشتیبانی اعلامی Python 3.12 بررسی شدند. فایل‌های انتشار با SHA-256 ثبت‌شده در PyPI تطبیق داشتند. قفل با هش در [نیازمندی‌های امضاکننده](../deploy/testnet/requirements.txt) نگهداری می‌شود. این بسته‌ها وارد تصویر ربات و پنل نمی‌شوند.

- [ساخت پیام][build] در `build_external_message` شامل خواندن وضعیت و امضاست. `transfer` و `batch_transfer_message` ارسال را هم انجام می‌دهند. برای حفظ ترتیب ثبت پیش از اثر خارجی، ساخت، ثبت `normalized_hash` و سپس `send_message` جدا باشند. در [لایه ارسال][retry] مقدار `retry_policy=None` تکرار خودکار را غیرفعال می‌کند. ارتباط شبکه بیرون از تراکنش پایگاه انجام شود.
- [زمان پیش‌فرض][ttl] برای `seqno=0` برابر `0xFFFFFFFF` و در سایر موارد زمان جاری به اضافه ۶۰ ثانیه است. کیف تامین از پیش فعال و زمان پایان صریح در `WalletV5Params` به کار رود. مهلت پیام با اعتبار پیش‌فاکتور مستقل است.
- [TonapiClient][client] پاسخ ۴۰۴ حساب را به وضعیت ناموجود تبدیل می‌کند و در فهرست تراکنش‌ها رکورد بدون `raw` را کنار می‌گذارد. اصالت وضعیت، کامل بودن داده و پیوستگی صفحه را جدا کنترل کنید. [خواندن متن][comment-code] در `TextCommentBody.deserialize` از ۳۲ بیت اول عبور می‌کند. پیشوند باید پیش از فراخوانی بررسی شود.
- برای [Testnet][testnet] به حساب‌های جداگانه، دسترسی تاییدشده به میزبان آزمایشی، امضاکننده آزمایشی و اعتبار بی‌ارزش شبکه نیاز است. در آزمون، نقص صفحه و تاخیر نمایه، واریز پیش از مهلت با مشاهده دیرتر، Memo اشتباه، ارسال هم‌زمان، افزایش کارمزد، مصرف شماره بدون خروجی، قطع پاسخ پس از پخش، برگشت و تطبیق هزینه با مانده را بازسازی کنید. برای انتقال واقعی و فعال‌سازی عملیاتی مجوز مستقل مالک لازم است. [قواعد حفاظت از اسرار](../SECURITY.md) در همه محیط‌ها برقرارند.

[v5]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/contracts/standard/wallets/v5.mdx
[v5-code]: https://github.com/ton-blockchain/wallet-contract-v5/blob/ff2a9cdb5abe3efdba1e773e4d03a53dea1550b1/contracts/wallet_v5.fc#L169-L209
[tep2]: https://github.com/ton-blockchain/TEPs/blob/4341b0933e8a3c4d92db3b5047e31128eff77e74/text/0002-address.md
[tep467]: https://github.com/ton-blockchain/TEPs/blob/4341b0933e8a3c4d92db3b5047e31128eff77e74/text/0467-normalized-message-hash.md
[address]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/foundations/addresses/formats.mdx#L45-L130
[memo]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/contracts/standard/wallets/interact.mdx#L165-L192
[deposits]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/applications/payments/gram.mdx
[finality]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/applications/payments/overview.mdx#L21-L25
[fees]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/foundations/fees.mdx
[modes]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/foundations/messages/modes.mdx#L24-L32
[testnet]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/onboarding/wallet-apps/get-coins.mdx
[keeper]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonkeeper/deep-linking.mdx
[signer]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonkeeper/signer.mdx
[auth]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonapi/index.mdx
[rates]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonapi/rest-api/rates.mdx
[emulation]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonapi/rest-api/emulation.mdx
[emulate-example]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonapi/cookbook/emulation.mdx
[lookup]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonapi/cookbook/transaction-tracking.mdx
[stream]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonapi/streaming-api.mdx#L1-L11
[hook]: https://github.com/tonkeeper/tonconsole-docs/blob/8def227caee0d5258cf1a6ed6e977f1d7b0258ad/content/docs/tonapi/webhooks-api.mdx
[spec]: https://github.com/tonkeeper/tonapi-go/blob/7ddafe442ac03358bddcea24eef52b64d6354a51/api/openapi.yml
[rates-api]: https://github.com/tonkeeper/tonapi-go/blob/7ddafe442ac03358bddcea24eef52b64d6354a51/api/openapi.yml#L1985-L1988
[tx]: https://github.com/tonkeeper/tonapi-go/blob/7ddafe442ac03358bddcea24eef52b64d6354a51/api/openapi.yml#L4219-L4546
[trace]: https://github.com/tonkeeper/tonapi-go/blob/7ddafe442ac03358bddcea24eef52b64d6354a51/api/openapi.yml#L8377-L8400
[events]: https://github.com/tonkeeper/tonapi-go/blob/7ddafe442ac03358bddcea24eef52b64d6354a51/api/openapi.yml#L1592-L1595
[utils]: https://github.com/nessshon/tonutils/tree/726826650f55cf9a79c5d3f8fb74ed87484ec886
[utils-v5]: https://github.com/nessshon/tonutils/blob/726826650f55cf9a79c5d3f8fb74ed87484ec886/tonutils/contracts/wallet/versions/v5.py
[build]: https://github.com/nessshon/tonutils/blob/726826650f55cf9a79c5d3f8fb74ed87484ec886/tonutils/contracts/wallet/base.py#L263-L347
[retry]: https://github.com/nessshon/tonutils/blob/726826650f55cf9a79c5d3f8fb74ed87484ec886/tonutils/transports/retry.py#L14-L27
[client]: https://github.com/nessshon/tonutils/blob/726826650f55cf9a79c5d3f8fb74ed87484ec886/tonutils/clients/http/tonapi.py#L133-L191
[ttl]: https://github.com/nessshon/ton-core/blob/b3fb9da66ad0f40b0eecb3a3a76288d833a5a329/ton_core/contrib/utils.py#L347-L357
[comment-code]: https://github.com/nessshon/ton-core/blob/b3fb9da66ad0f40b0eecb3a3a76288d833a5a329/ton_core/contrib/contracts/wallet/tlb.py#L661-L683
