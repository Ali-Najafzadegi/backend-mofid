# حالت‌های خرابی

| چه خراب می‌شود | موتور چه می‌کند | برچسب | چطور دیده می‌شود |
|---|---|---|---|
| نشست منقضی | اگر فایل توکن هست و `expires_at` داخل حاشیهٔ ۶۰s نیست، قبل از شبکه خروج با خطا. [تأییدشده: src/main.rs:427-431] | گزارش ساخته نمی‌شود | stderr: `token-cache … expired`. `fire-tmux` از خروجی `sync` کلمهٔ fail را PROBLEM می‌کند [تأییدشده: scripts/fire-tmux.sh:145] |
| نشست tmux قدیمی | `start` اگر نشست `acc` باز باشد می‌ایستد و چیزی exec نمی‌کند. [تأییدشده: scripts/fire-tmux.sh:291-292] | هیچ | پیام `already open`. پنجرهٔ کهنه ممکن است هنوز موتور قبلی را داشته باشد؛ `problem_of` می‌گوید already running [تأییدشده: scripts/fire-tmux.sh:146-147] |
| فرمان ناقص | clap قبل از `main` منطقی خروج می‌کند. نمونه: `--rank-after-ms` روی باینری `a1f5cd1` | هیچ | `error: unexpected argument` [آزمون‌شده: اجرای اول E1] |
| نبودن `logs/` | `fire-tmux one` آن را می‌سازد. اگر موتور را دستی با `--report` به پوشهٔ نساخته صدا بزنید، `fs::write` خطا می‌دهد و کد خروج غیرصفر است؛ JSON قبلاً روی stdout چاپ شده. [تأییدشده: src/main.rs:1885-1888] | گزارش روی دیسک نیست | `report <path>: …` |
| offset اشتباه، داخل ±۵۰ | اگر forced نباشد، همان مقدار زمان‌بندی می‌شود. اگر forced باشد، اندازه‌گیری دور ریخته می‌شود و forced می‌ماند. [تأییدشده: src/clock.rs:457-465] | `offset_source=forced` یا `measured` | خط `CLOCK offset` |
| offset خارج از ±۵۰ و forced نیست | reprobe؛ اگر نپذیرد نهایی ۰ و `source=zeroed`. [تأییدشده: src/clock.rs:467-473] | `zeroed` | `reason=out_of_range_zeroed` |
| offset دو بار (پلنِ جابه‌جاشده + `--offset-ms` غیرصفر) | موتور یک بار دیگر دیوار را جابه‌جا می‌کند. E7 اندازه را ۴۰ms نشان داد. سیم تولید این ترکیب را نمی‌سازد. | `offset_source=forced` و `sent_local_ms` به‌اندازهٔ offset از `sent_ms` عقب است | مقایسهٔ `sent_local_ms` با ساعت پلن |
| پرش ساعت | `makestep 0.05 3` فقط در سه به‌روزرسانی اول chrony گام می‌زند. بعد از آن سقف slew است (`maxslewrate 100`). موتور پرش را خودش تشخیص نمی‌دهد؛ موعد `Instant` از نمونهٔ `server_now` است. اگر دیوار بین نمونه و شلیک بپرد، انتظار کج می‌شود. [استنتاج: chrony گام را محدود کرده؛ موتور قلاب پرش ندارد] | شاید `missed` اگر بیداری >۱ms شود، یا شلیک سر موعد دیوارِ جدید | `drive.missed` و اختلاف `sent_ms` با `scheduled_ms` |
| CPU رقیب | اگر زمان‌بند هستهٔ خالی نداشته باشد و دیر از ۱ms بیدار شود، آن شلیک `missed` است و ارسال نمی‌شود. کامنت کد بیداری ۳ تا ۷ms را روی cpu بیکارِ مهمان دیده. [تأییدشده: src/barrage.rs:46-48، src/barrage.rs:760-766] | کلاس `missed`، `drive.missed` | `max_late_us` فقط شلیک‌های ارسال‌شده را دارد؛ missedها آنجا نیستند |
| اتصال قطع | `OrderNotice::Failed` کلاس را `transport` می‌کند، اسلات retire می‌شود، یدک جلو می‌آید. اگر زنده از کف کمتر شود `majority_dead` یا `min_live` یا `goaway <code>`. [تأییدشده: src/barrage.rs:914-950] | `transport` و شاید `stop_reason` با پیشوند `goaway` | `closes`، `live_conns`، `reconnect_attempts` |
| 429 | توقف فوری | `http_429` / `outcome=stopped` | [آزمون‌شده: E5] |
| 502 | `unknown` مگر متن کد شناخته‌شده داشته باشد. پنج بار پیش‌فرض، توقف `unknown` | `unknown` و `http_status=502` | [آزمون‌شده: E5] |
| حساب بدون موجودی | `plan_equal_orders` اگر بعد از رزرو حتی یک سهم هم نسازد خطا می‌دهد و barrage قبل از شلیک برمی‌گردد. [تأییدشده: src/buy.rs:115-133] | گزارش شلیک نیست | stderr اندازه / `qty is 0` |
| حساب خالی (نه در پلن، یا بدون توکن) | `fire-tmux` آن را در حلقهٔ شروع نمی‌گذارد. خط بدون زمان در پلن اصلاً پارس حساب نیست. حساب با credential ولی بدون خط پلن: فقط یک note. [تأییدشده: scripts/fire-tmux.sh:190] | هیچ | خروجی `check` |
| تغییر شناسهٔ ورود | `sync` فایل `token-cache` آن حساب را پاک می‌کند چون `BROKER_USER` عوض شده. تا login دوباره، `check` می‌گوید not logged in. [تأییدشده: src/accounts.rs:321-346] | هیچ | `note: … national id changed` |
| پاسخ ناقص | ۳ ثانیه drain، سپس ردیف `inflight` بدون `response_ms`. [آزمون‌شده: E5] | `inflight` | `response_ms` تهی |
| NTP نمونه کم یا پراکنده | سه تلاش، بعد اگر forced باشد با هشدار ادامه، وگرنه خروج با خطا. [تأییدشده: src/barrage.rs:988-1049] | `clock_warning` | `WARN clock gate` |
| اندازه‌گیری زندهٔ `fire-time.py` خراب | پلن روی دیسک شلیک نمی‌شود. اگر `logs/clock-<امروز>.log` یک `raw` با قدر مطلق حداکثر ۵۰ms داشته باشد، نردبان با همان offset نوشته و در صورت `--fire` شروع می‌شود. وگرنه `NOT STARTED` و کد خروج ۱. [تأییدشده: scripts/fire-time.py:767-781] | `raw_source=morning-clock-log` یا توقف | خط `NOT STARTED` یا «from this morning's clock log» |
| دو موتور روی یک حساب | دومی PROBLEM «already running». [تأییدشده: scripts/fire-tmux.sh:146-147] | — | `status` |
