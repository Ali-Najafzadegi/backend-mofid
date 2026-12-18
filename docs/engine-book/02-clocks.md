# ساعت‌ها، offset، گرد کردن

## کدام ساعت

| تابع | ساعت | واحد خروجی |
|---|---|---|
| `clock_realtime_ns` | `CLOCK_REALTIME` | نانوثانیه [تأییدشده: src/clock.rs:329-341] |
| `wall_time_ns` | همان به‌اضافهٔ `CHRONY_RESIDUAL_NS` | نانوثانیه [تأییدشده: src/clock.rs:344-346] |
| `wall_time_ms` | `wall_time_ns / 1_000_000` | میلی‌ثانیه، تقسیم صحیح [تأییدشده: src/clock.rs:363-365] |
| `monotonic_ns` | `CLOCK_MONOTONIC` | نانوثانیه [تأییدشده: src/clock.rs:348-360] |
| `Instant` در زمان‌بند | ساعت یکنواخت tokio/std | مدت، نه دیوار [تأییدشده: src/barrage.rs:522-530] |
| `server_now_ms(offset)` | `wall_time_ms + trunc(offset)` | میلی‌ثانیهٔ «ساعت کارگزار» [تأییدشده: src/clock.rs:367-369] |

`server_to_local_ms` برعکس است: `server_ms - trunc(offset)`. [تأییدشده: src/clock.rs:530-533]

باقیماندهٔ chrony فقط اگر synced باشد و قدر مطلقش ≤ ۵۰ms باشد در `wall_time_ns` می‌نشیند. بزرگ‌تر از آن وارد spin نمی‌شود. [تأییدشده: src/clock.rs:20، src/clock.rs:267-273]

`chrono::Utc::now()` فقط برای پنجرهٔ off-hours استفاده می‌شود، نه برای موعد شلیک. [تأییدشده: src/barrage.rs:224-226]

نگاشت انتظار: یک بار `Instant::now()` کنار `server_now_ms` نمونه برداشته می‌شود. موعدِ سرور با تفاضل میلی‌ثانیه به `Instant` تبدیل می‌شود. [تأییدشده: src/barrage.rs:522-530، src/barrage.rs:1615-1616]

## offset کجا اندازه گرفته می‌شود

روی استخر گرم، GET مسیر `/easy/api/account/server-time/{client_ms}`.

`offset_ms = (serverTimestamp_us - (t0_us+t1_us)/2) / 1000`. [تأییدشده: src/warm_probe.rs:573-622]

انتخاب: نمونهٔ کمینهٔ RTT، به شرطی که دست‌کم ۵ نمونه در بازهٔ +۱۰ms از آن RTT باشند و پراکندگی offset ≤ ۱۰ms. وگرنه هشدار و تا سه بار تلاش. [تأییدشده: src/warm_probe.rs:536-569، src/barrage.rs:972-1002]

سقف باورپذیری ±۵۰ms است (`CLOCK_SANITY_MAX_MS`). خارج از آن، یک reprobe؛ اگر آن هم خارج باشد و قبلی نباشد، offset نهایی ۰ می‌شود (`source=zeroed`). [تأییدشده: src/clock.rs:29، src/clock.rs:440-473]

## offset کجا اعمال می‌شود

یک دروازه: `apply_sanitize_offset`. ترتیب: forced (CLI بعد env)، بعد مقدار اندازه‌گیری‌شدهٔ داخل سقف، بعد reprobe، بعد تصمیم قبلی، وگرنه ۰. [تأییدشده: src/clock.rs:432-473]

CLI `--offset-ms` بر `SARKHATI_OFFSET_MS` مقدم است. مقدار خالی یا غیرعددی خطا است، نادیده گرفته نمی‌شود. [تأییدشده: src/clock.rs:480-527]

موعدِ چاپ‌شده (`burst_start`) با offset جمع نمی‌شود. offset فقط داخل `server_now_ms` است. پس offset مثبت یعنی ساعت کارگزار جلوتر از دیوار است و زمان‌بند زودتر بیدار می‌شود تا `wall + trunc(offset)` به موعد برسد. [تأییدشده: src/clock.rs:367-369، src/clock.rs:606-621]

خط لاگ:

`CLOCK offset barrage: raw=… -> final=… source=… reason=…`

[تأییدشده: src/clock.rs:167]

`forced_cli` یعنی `--offset-ms`. `forced_env` یعنی متغیر محیطی. [تأییدشده: src/clock.rs:457-462]

## آیا offset دو بار اعمال می‌شود؟

دو جای جدا، هر کدام یک بار، و مسیر تولید فقط یکی را روشن می‌گذارد.

1. موتور. `server_now_ms` یک بار `trunc(offset)` را اضافه می‌کند. `tehran_hms_to_server_ms` آن را دوباره کم یا زیاد نمی‌کند. [تأییدشده: src/clock.rs:367-369، src/clock.rs:606-608]
2. `fire-time.py`. زمان شروع پلن را می‌سازد با `key_local = gate_ms + key - raw` و `start = round(key_local) - (key_shot-1)*spacing`. raw یک بار کم می‌شود. [تأییدشده: scripts/fire-time.py:801-803] اگر پروب زنده `raw` ندهد، همان فرمول با آخرین offset قابل‌قبولِ لاگ ساعتِ همان صبح (`logs/clock-<امروز>.log`) حساب می‌شود. اگر آن لاگ offset قابل‌قبول نداشته باشد، پلن قبلی شلیک نمی‌شود و اجرا با کد ۱ می‌ایستد. [تأییدشده: scripts/fire-time.py:583-607، scripts/fire-time.py:767-781]
3. `fire-tmux.sh` و `accounts::child_fire_args` همیشه `--offset-ms 0` می‌گذارند و offset والد را دور می‌ریزند. [تأییدشده: scripts/fire-tmux.sh:232، src/accounts.rs:2، src/accounts.rs:635-636]

پس در مسیر `fire-time.py --write` سپس `fire-tmux.sh`، جابه‌جایی فقط در ساعتِ نوشته‌شده در پلن است و موتور با offset اجباری ۰ کار می‌کند. اندازه‌گیری هنوز انجام و در `raw_offset_ms` ثبت می‌شود؛ `offset_source` برابر `forced` می‌ماند. گزارش‌های 2026-11-11 همگی `offset_ms=0` و `offset_source=forced` بودند. [آزمون‌شده: خواندن ۲۱ گزارش، بدون چاپ شناسه]

E7 این را روی loopback جدا کرد:

- `--offset-ms 0`: رسیدن درخواست به mock، `scheduled_ms`، `sent_ms` و `sent_local_ms` در یک میلی‌ثانیه.
- `--offset-ms 40`: `sent_ms == scheduled_ms` (هر دو روی ساعت جابه‌جا)، `sent_local_ms` و زمان recv در mock هر دو دقیقاً ۴۰ms کوچک‌تر از `scheduled_ms`.

یعنی موتور همان ۴۰ را یک بار در ساعت دیوار اعمال کرد. فرمول `fire-time.py` با raw=۴۰ هم شروع را ۴۰ms عقب کشید (`shift_vs_no_raw_ms=-40`). اگر پلن قبلاً raw را کم کرده باشد و موتور هم `--offset-ms` برابر همان raw بگیرد، دو جابه‌جایی جمع می‌شود. سیم‌کشی فعلی این کار را نمی‌کند چون موتور را ۰ قفل می‌کند. [آزمون‌شده: E7، `08`]

## گرد و کف

| محل | قاعده |
|---|---|
| `wall_time_ms` | تقسیم صحیح نانوثانیه بر ۱e6. برای زمان مثبت یعنی کف. [تأییدشده: src/clock.rs:363-365] |
| offset در `server_now_ms` | `trunc` به سمت صفر، نه گرد به نزدیک‌ترین. [تأییدشده: src/clock.rs:367-368] |
| رشتهٔ `HH:MM:SS.f` | صفرچپ تا سه رقم. `.4` → ۴۰۰ نه ۴. `.6` → ۶۰۰. [تأییدشده: src/clock.rs:572-579] [آزمون‌شده: E4] |
| `scheduled_ms` | عدد صحیح. گام آزمون ۱۰۰۰۰تایی فقط `{1}` بود. [آزمون‌شده: E4] |
| `sent_ms - scheduled_ms` در همان آزمون | فقط ۰ یا ۱. کسرِ ۰٫۴ms در فیلدها جایی ندارد |
| `fire-time.py` `round` | گرد پایتون (بانکی) روی میلی‌ثانیهٔ محلی، یک بار. [تأییدشده: scripts/fire-time.py:761] |

موعد زیر میلی‌ثانیه در موتور ساخته نمی‌شود. آزمون «٫۴ و ٫۶ میلی‌ثانیه» به کسرِ ثانیهٔ ساعت ترجمه شد، چون ورودیِ CLI همین است.
