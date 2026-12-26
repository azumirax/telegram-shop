# انتخاب کیف تامین و ارسال TON استارینو

**پیشنهاد برای تایید مالک در ۵ دی ۱۴۰۵** یک کیف اختصاصی V5R1 با سرمایه محدود فروشگاه، امضاکننده جدا، Tonutils برای ساخت پیام و TonAPI برای مشاهده و پیگیری. مالک می‌تواند همان آدرس را در Tonkeeper به صورت فقط خواندنی ببیند. کیف مشترک واریز مشتریان از سرمایه قابل فروش جدا بماند. این انتخاب، تامین خودکار یا منبع تازه نرخ را فعال نمی‌کند.

**نتیجه درباره نرخ** در میان گزینه‌های بررسی‌شده، کد رسمی Tonkeeper دریافت پیشنهاد تبدیل و ساخت پیام قابل امضا را نشان می‌دهد. هنوز مجوز و قرارداد قابل اتکای استفاده تجاری از این قابلیت برای سرور استارینو احراز نشده است. خود قراردادهای V5R1 و WalletTg نرخ خرید TON با تتر ارائه نمی‌کنند. تا احراز مسیر مجاز، با داده واقعی پیش‌فاکتور قطعی صادر نشود.

## سه گزینه چه تفاوتی دارند؟

V5R1 نسخه قرارداد روی شبکه است. Tonkeeper برنامه‌ای است که [همین نسخه و نسخه‌های دیگر][tk-contract] را مدیریت می‌کند. برای Gram Wallet مبنا [کیف بومی تلگرام][telegram] با نام فعلی Telegram Money و قرارداد WalletTg است. [کد رسمی تلگرام][ios] نیز اصطلاح Gram Wallet را برای این قابلیت به کار می‌برد. اگر محصول دیگری با نام مشابه مدنظر باشد، نتایج این ستون به آن تعمیم داده نشوند.

| معیار | V5R1 اختصاصی | Gram Wallet تلگرام | Tonkeeper یا Keeper |
|---|---|---|---|
| کارکرد | دریافت و ارسال دارایی بومی، جتون و NFT، ارسال تکی و حداکثر ۲۵۵ پیام در درخواست، افزونه و درخواست داخلی امضاشده | کیف درون تلگرام، انتقال به کاربران، اتصال برنامه‌ها، دریافت دارایی بومی، جتون و NFT، تا ۲۵۵ پیام در قرارداد | مدیریت حساب‌ها، انتقال و Memo، مشاهده دارایی‌ها، تبدیل، خرید از ارائه‌دهندگان و اتصال برنامه‌ها. محدودیت‌ها تابع نسخه قرارداد و روش امضا هستند |
| کنترل کلید | کد ثابت و کلید امضای اصلی بدون گردش در همان آدرس. افزونه‌ها اختیار مستقل دارند. برای شروع بدون افزونه و با برنامه انتقال سرمایه به کیف جدید در شرایط اضطراری | تغییر کلید با آدرس ثابت، پشتیبان ابری رمزگذاری‌شده و قابل غیرفعال‌سازی. منطق مشترک با رای اعتبارسنج‌ها ارتقا می‌یابد. نسخه و کلید جاری باید بررسی شوند | در نسخه وب، امضای دستگاه، Ledger، Keystone و حساب فقط خواندنی پیاده شده‌اند. حالت فقط خواندنی امکان امضا ندارد. کلید کیف فروشگاه به برنامه مالک منتقل نشود |
| ارسال خودکار | با دسترسی کنترل‌شده به امضاکننده و هماهنگی `seqno` ممکن است. هر سفارش یک خروجی مستقل داشته باشد | قرارداد با کلید جاری قابل برنامه‌ریزی و در Tonutils پشتیبانی شده است. خود برنامه و TON Connect تایید کاربر می‌خواهند. API مستقل ارسال بی‌نیاز از تایید کاربر برای ربات احراز نشد | لینک و TON Connect فرایند تایید کیف را باز می‌کنند. اجرای سروری با امضاکننده مجاز قرارداد زیربنایی ممکن است. اتصال به برنامه به تنهایی این اختیار را نمی‌دهد |
| کارمزد | هزینه شبکه برای پیام واقعی، متناسب با ابعاد پیام، وضعیت حساب و تنظیمات شبکه. پرداخت با واسطه قرارداد و هزینه مستقل دارد | طبق مقایسه TON هزینه پیام تا پنج خروجی در هر درخواست کمتر است. تلگرام جداگانه تا پنج انتقال روزانه در برنامه را حمایت می‌کند. این مزیت برای ارسال سرور تضمین نشده است | هزینه پایه تابع قرارداد است. Battery یا پرداخت کارمزد با جتون به عملیات پشتیبانی‌شده و کمیسیون وابسته است. هزینه تبدیل، لغزش و هزینه ارسال به مشتری جدا بررسی شوند |
| خرید TON با USDT | متد نرخ یا خرید داخلی ندارد. می‌تواند پیام خرید از سرویس مجاز را امضا کند | ورودی پول رایج در فرم ارسال، معادل مقدار دارایی را حساب می‌کند. قرارداد خرید با حجم مشخص، قیمت معتبر و مهلت قابل اجرا برای ربات احراز نشد | دریافت پیشنهاد Omniston، تعیین مقدار، بودجه کارمزد، حد لغزش و ساخت پیام پیش از تایید در کد نسخه وب دیده شد. نرخ نمایش موجودی برای خرید کافی نیست |
| آزمایش | امکان حساب مستقل Testnet و آزمون بازیابی بدون دخالت حساب شخصی | برنامه تلگرام فقط شبکه اصلی را پشتیبانی می‌کند. آزمون قرارداد در شبیه‌ساز به تنظیم `-123` نیاز دارد | کد وب امضاکننده Testnet دارد. پشتیبانی تبدیل واقعی همان جفت در محیط آزمایشی احراز نشده است |

مبنای مقایسه شامل [جدول رسمی شبکه][comparison]، [نسخه و کلید WalletTg][tg-version]، [ارسال و واسطه][tg-send]، [پشتیبانی در Tonutils 2.5.1][utils-tg]، [فرم ارسال تلگرام][tg-amount]، [امضاکننده‌های Tonkeeper][tk-sign]، [حساب فقط خواندنی][tk-watch]، [هزینه پرداخت با جتون][tk-gas] و [محدودیت لینک انتقال][links] است. برای جزئیات V5R1، کنترل مقصد، شبیه‌سازی و بازیابی، [سند شبکه](TON_NETWORK.md) را ببینید.

**دلیل پیشنهاد V5R1** برای سفارش تکی با حجم اولیه محدود، کد ثابت و آزمون مستقل با ابزار مصوب پروژه ساده‌تر است. خود [راهنمای TON][tg-version] برای حساب تازه V5 را پیشنهاد می‌کند. WalletTg در گردش کلید و هزینه پیام کوچک مزیت دارد. پشتیبانی از کلید جدید، نسخه مشترک و [آزمون جدا از برنامه تلگرام][tg-test] هزینه نگهداری آن را بیشتر می‌کند. در [هر دو قرارداد][tg-send-errors] شماره ترتیب می‌تواند حتی بدون صدور پیام خروجی مصرف شود. ملاک تحویل، تطبیق دریافت نهایی در مقصد است. هیچ مبلغ ثابت کارمزد از مستندات یا تصاویر کیف قابل تضمین نیست. کارمزد دو کیف در این بررسی به صورت زنده اندازه‌گیری نشد.

## چه چیزی از قابلیت تبدیل Tonkeeper تایید شد؟

در نسخه وب `aaaed10`، [سرویس تبدیل][tk-stream] با دارایی مبدا، دارایی مقصد، حجم ورودی، آدرس کیف و حد لغزش از Omniston پیشنهاد می‌گیرد. [مدل درخواست ساخت پیام][tk-request] مقدار ورودی یا خروجی را پیش‌بینی کرده است. [پاسخ][tk-result] شامل شناسه پیشنهاد، ارائه‌دهنده، مبلغ پرداختی و دریافتی، کارمزد پروتکل، بودجه شبکه، مهلت شروع معامله و پیام‌های امضانشده است. [صفحه تایید][tk-confirm] مهلت، مانده لازم و هزینه را بررسی می‌کند. [حداقل دریافت نمایشی][tk-min] با اعمال لغزش از مقدار مورد انتظار کمتر می‌شود.

این شواهد توانایی برنامه را نشان می‌دهند. [ساخت نسخه کلاینت][tk-spec] به فایل مشخصات یا دسترسی مخزن سرویس نیاز دارد. [سند قدیمی Wallet API][tk-old] نیز منسوخ اعلام شده است. هیچ‌یک مجوز استفاده سرور فروشگاه از سرویس داخلی برنامه را اثبات نمی‌کند. پیش از اتکا، نسخه رسمی قابل استفاده برای کسب‌وکار، مجوز حساب و منطقه، محدودیت درخواست، دسترس‌پذیری جفت و حجم، زمان معتبر پیشنهاد، کنترل حداقل خروجی و استعلام نتیجه باید با ارائه‌دهنده تایید شوند. استخراج نرخ از رابط کاربر و استفاده از نشست شخصی مبنای اتصال نیست.

## پیشنهاد جداگانه در صورت نبود نرخ قابل اجرا

**فقط با تایید تغییر منبع از سوی مالک** می‌توان دریافت مستقیم پیشنهاد از STON.fi Omniston را برای کیف اختصاصی بررسی کرد. این سرویس یکی از مسیرهای واقعی تبدیل Tonkeeper است. استفاده مستقیم از آن تصمیم تازه‌ای درباره منبع نرخ محسوب می‌شود. هیچ‌یک از مسیرهای زیر در این بررسی به فروشگاه متصل نشد.

1. [نسخه جاری قرارداد Omniston][omni] در مخزن رسمی `v1beta8` است. در [درخواست قیمت][quote] ورودی USDT معتبر روی شبکه TON و خروجی دارایی بومی همان شبکه است. با `output_units` مقدار خالص موردنیاز و با `input_units` حداکثر بودجه ورودی تعیین می‌شود. پاسخ، مقدار پرداختی و دریافتی، زمان پیشنهاد، هزینه‌ها و شناسه پیشنهاد را دارد. پشتیبانی واقعی هر جهت و حجم باید در حساب مجاز آزموده شود.
2. [جریان پیشنهاد][stream] می‌تواند پیشنهاد قبلی را جایگزین یا باطل کند. با `no_quote`، شناسه خالی، وقفه، داده کهنه یا اختلال، نرخ قبلی قابل اتکا نیست. در این نسخه `trade_start_deadline` در ساختار **Order** تعریف شده و مهلت صریح مشابهی در **Swap** دیده نشد. اعتبار یک پیشنهاد تا پایان پیش‌فاکتور فروشگاه فرض نشود. برای استفاده مالی باید عمر معتبر و امکان ساخت معامله برای همان پیشنهاد احراز شود.
3. [ساخت پیام خرید][build] با `quote_id` و آدرس‌های مشخص پرداخت، دریافت و برگشت انجام می‌شود. مقصد خرید خود فروشگاه باشد. مقدار ورودی، قراردادهای مجاز، حداقل خروجی، هزینه و مسیر بازگشت تک‌تک پیام‌ها قبل از امضا کنترل شوند. حداقل دریافتی پس از لغزش باید تعهد را پوشش دهد. واحد لغزش در مدل Tonkeeper یک ده‌هزارم و در قرارداد مستقیم یک میلیونیم است. تبدیل اشتباه صد برابر خطا می‌دهد.
4. [پیگیری خرید][track] با شناسه پیشنهاد، کیف مبدا و مرجع ارسال انجام می‌شود. [تسویه جزئی، لغو و شکست][states] ممکن‌اند. مقدار و هزینه واقعی فقط پس از تطبیق با تراکنش نهایی کیف ثبت شوند. دریافت پیشنهاد به خودی خود مجوز خرید خودکار با سرمایه فروشگاه نیست.

دو مسیر ساده‌تر هم بررسی شدند. در [STON.fi][ston] شبیه‌سازی معکوس برای حجم دریافتی مشخص، [مقدار پرداختی، حداقل خروجی، کارمزد و اثر حجم][ston-result] را برمی‌گرداند. [پیام روتر][ston-router] حداقل خروجی، مهلت و نشانی برگشت دارد. [DeDust SDK][dedust] برای ورودی مشخص، خروجی و کارمزد استخر را تخمین می‌زند و [پیام تبدیل][dedust-vault] امکان تعیین حد خروجی دارد. هیچ‌یک از این تخمین‌ها به تنهایی قیمت را قفل نمی‌کند. [راهنمای TON][dex-risk] احتمال تغییر قیمت بین پاسخ و اجرای قرارداد را توضیح می‌دهد. این دو سرویس جایگزین خودکار منبع مصوب نیستند.

## تصمیم و آزمون قبل از اتصال

- مالک ابتدا ساختار کیف و روش نگهداری کلید را تایید کند. تایید کیف، تغییر منبع نرخ، خرید خودکار، انتقال واقعی و راه‌اندازی عملیاتی تصمیم‌های مستقل‌اند. Swap Wallet فقط برای قیمت تومانی USDT باقی می‌ماند.
- برای شروع کم‌ریسک، موجودی از پیش تامین‌شده با سند خرید واقعی به کیف اختصاصی تخصیص یابد. نرخ خرید قابل اجرا هزینه جایگزینی را می‌سنجد. فروش تنها به اندازه موجودی تاییدشده پس از کسر تعهدات و ذخیره انجام شود. سود تحقق‌یافته با سند خرید همان موجودی و کارمزد واقعی محاسبه شود.
- برای امضای خودکار، کلید در اختیار ربات، پنل و کاربر قرار نگیرد. امضاکننده فقط عملیات ثبت‌شده با مقصد و مبلغ تاییدشده، مهلت معتبر، سقف مجاز و شناسه یکتا را بپذیرد. ارسال دستی هم‌زمان از همان کیف می‌تواند ترتیب پیام‌ها و موجودی را بر هم بزند.
- در Testnet جدا، ارسال تکی با و بدون Memo، مقصد نامعتبر، افزایش کارمزد، مصرف شماره بدون تحویل، قطع پاسخ و بازیابی همان سفارش بررسی شوند. برای ارزیابی پیشنهاد خرید، عدم نقدشوندگی، انقضا، افت خروجی، برگشت و تسویه جزئی با داده ساختگی بررسی شوند. آزمون با پول یا دارایی واقعی نیازمند مجوز صریح مالک است.

[comparison]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/contracts/standard/wallets/comparison.mdx
[telegram]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/onboarding/wallet-apps/telegram.mdx
[ios]: https://github.com/TelegramMessenger/Telegram-iOS/blob/4334a025cfdfcbf10ed5d98d5f07914797e7c19f/submodules/TelegramUI/Components/MessageWidget/MessageWidget/Sources/MessageWidgetWalletAvailability.swift#L3-L12
[tg-amount]: https://github.com/TelegramMessenger/Telegram-iOS/blob/4334a025cfdfcbf10ed5d98d5f07914797e7c19f/submodules/TelegramUI/Components/Wallet/WalletSendScreen/Sources/WalletSendAmount.swift#L3-L71
[tg-version]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/contracts/standard/wallets/telegram/overview.mdx
[tg-send]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/contracts/standard/wallets/telegram/interact.mdx
[tg-test]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/contracts/standard/wallets/telegram/integrate.mdx#L276-L306
[tg-send-errors]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/contracts/standard/wallets/telegram/messages.mdx#L115-L128
[utils-tg]: https://github.com/nessshon/tonutils/blob/726826650f55cf9a79c5d3f8fb74ed87484ec886/tonutils/contracts/wallet/versions/tg.py
[links]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/onboarding/wallet-apps/deep-links.mdx#L43-L59
[tk-contract]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/core/src/service/wallet/contracts/ton-strategy.ts
[tk-sign]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/core/src/service/sign/strategies/ton/index.ts
[tk-watch]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/core/src/service/sign/strategies/ton/watch-only-signer.ts
[tk-gas]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/core/src/service/ton-blockchain/sender/gasless-message-sender.ts#L35-L85
[tk-stream]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/core/src/swapsApi/SwapService.ts#L398-L450
[tk-request]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/core/src/swapsApiGenerated/models/index.ts#L142-L179
[tk-result]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/core/src/swapsApiGenerated/models/index.ts#L4123-L4171
[tk-min]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/uikit/src/components/swap/SwapTransactionInfo.tsx#L93-L106
[tk-confirm]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/uikit/src/components/swap/SwapConfirmationNotification.tsx#L241-L335
[tk-spec]: https://github.com/tonkeeper/tonkeeper-web/blob/aaaed10f456306692eab7d1aa8a5c8a33e4b0611/packages/core/resource/generate_swaps_openapi_client.sh
[tk-old]: https://github.com/tonkeeper/wallet-api/blob/d73103892ef232e4f9bb903f6785dd38e7836244/README.md#L1-L11
[omni]: https://github.com/ston-fi/stonfi-proto/blob/09a2b49fca1c32a4ce37e97bbeb9388785fa364a/proto/stonfi/omni/README.md
[quote]: https://github.com/ston-fi/stonfi-proto/blob/09a2b49fca1c32a4ce37e97bbeb9388785fa364a/proto/stonfi/omni/v1beta8/types/quote.proto
[stream]: https://github.com/ston-fi/stonfi-proto/blob/09a2b49fca1c32a4ce37e97bbeb9388785fa364a/proto/stonfi/omni/v1beta8/trader/quote.proto
[build]: https://github.com/ston-fi/stonfi-proto/blob/09a2b49fca1c32a4ce37e97bbeb9388785fa364a/proto/stonfi/omni/v1beta8/trader/chains/ton.proto#L73-L108
[track]: https://github.com/ston-fi/stonfi-proto/blob/09a2b49fca1c32a4ce37e97bbeb9388785fa364a/proto/stonfi/omni/v1beta8/trader/swap.proto
[states]: https://github.com/ston-fi/stonfi-proto/blob/09a2b49fca1c32a4ce37e97bbeb9388785fa364a/proto/stonfi/omni/v1beta8/types/common.proto
[ston]: https://github.com/ston-fi/api/blob/e7a7508e0c5986c4f4c0019a00a2fc4ebb6e5efc/src/client/apiClient.ts#L372-L434
[ston-result]: https://github.com/ston-fi/api/blob/e7a7508e0c5986c4f4c0019a00a2fc4ebb6e5efc/src/client/types/swap.ts
[ston-router]: https://github.com/ston-fi/sdk/blob/a9dfde0962d91ea64c80b3352ba3372a99523a91/packages/sdk/src/contracts/dex/v2/router/BaseRouterV2.ts#L272-L313
[dedust]: https://github.com/dedust-io/sdk/blob/3aa071fb7f906e492c2fcc8f771812a3da0dfe78/src/contracts/dex/pool/Pool.ts#L43-L73
[dedust-vault]: https://github.com/dedust-io/sdk/blob/3aa071fb7f906e492c2fcc8f771812a3da0dfe78/src/contracts/dex/vault/VaultJetton.ts#L63-L83
[dex-risk]: https://github.com/ton-blockchain/docs/blob/6df71760a1126c16aa7137abdc8b0a80c67e6dd0/content/api/price.mdx
