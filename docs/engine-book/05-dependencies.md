# وابستگی‌ها

اگر چیزی نباشد، رفتار همان است که زیر هر مورد نوشته شده.

```mermaid
flowchart TD
  plan[fire-plan.conf]
  ft[fire-time.py]
  tm[fire-tmux.sh]
  eng[sarkhati-fire-engine-11]
  chrony[chrony]
  acct["/root/accts/A*/token-cache"]
  oms[api-mts.orbis.easytrader.ir]
  plan --> tm
  ft --> plan
  tm --> eng
  chrony --> eng
  acct --> eng
  eng --> oms
```

## الف) کتابخانه

`Cargo.lock` در درخت نیست. `cargo tree --offline` این‌ها را حل کرده است. [آزمون‌شده]

| جعبه | نسخهٔ حل‌شده | اگر نباشد |
|---|---|---|
| tokio | 1.53.1 | باینری ساخته نمی‌شود. runtime از `rt-multi-thread`, `time`, `net`, `sync` استفاده می‌کند [تأییدشده: Cargo.toml:36] |
| h2 | 0.4.19 | مسیر HTTP/2 از بین می‌رود |
| hyper | 1.11.1 | همان |
| rustls | 0.23.45 | TLS تولید شکست می‌خورد. ویژگی‌ها: ring, std, tls12 [تأییدشده: Cargo.toml:31] |
| tokio-rustls | 0.26.6 | همان |
| rustls-native-certs | 0.8.4 | اگر فروشگاه ریشه خالی باشد `establish` خطا می‌دهد [تأییدشده: src/conn.rs:2534-2542] |
| socket2 | 0.6.5 | `TCP_NODELAY` / keepalive ست نمی‌شود |
| chrono / chrono-tz | 0.4.45 / 0.10.4 | تبدیل تهران می‌شکند |
| clap | 4.6.7 | CLI ساخته نمی‌شود |
| libc | 0.2.190 | `clock_gettime` و `sched_setaffinity` |

libcurl-impersonate برای مسیر `--legacy-fire` و login است، نه برای نوشتن barrage. [تأییدشده: README و src/lib.rs:3-4]

## ب) سیستم‌عامل

| جزء | چه دیده شد | اگر نباشد |
|---|---|---|
| chrony | واحد `chrony.service` فعال. `makestep 0.05 3` در `/etc/chrony/chrony.conf`. در `conf.d/sarkhati.conf`: `minsources 2`، `maxslewrate 100` (کامنت همان فایل: سقف حدود ۶ms در دقیقه). منبع‌های عددی در این کتاب تکرار نمی‌شوند | موتور خودش NTP سیستم را جایگزین نمی‌کند. ساعت دیوار همان چیزی می‌ماند که هست. اندازه‌گیری offset کارگزار جداست و همچنان روی GET server-time انجام می‌شود |
| systemd `sarkhati-clock-log.timer` | ثانیهٔ ۲۰ از ۰۶:۰۰ تا ۰۷:۵۹، از ۰۸:۰۰ تا ۰۸:۴۳، از ۰۸:۴۶ تا ۰۸:۵۹، و ۰۹:۰۰:۲۰. دقیقه‌های ۰۸:۴۴ و ۰۸:۴۵ در تقویم نیستند. `CPUAffinity=0 1` و `Nice=10` روی سرویس | لاگ ساعت آن دقیقه‌ها نوشته نمی‌شود. شلیک قطع نمی‌شود |
| systemd `sarkhati-env-sync.path` | با تغییر `.env`، `sarkhati-fire-engine-sync sync` را یک‌بار اجرا می‌کند | فایل حساب‌ها کهنه می‌ماند تا کسی login/sync بزند |
| tmux 3.2a | `fire-tmux.sh start` نشست `acc` را می‌سازد | `start` با پیام «tmux is not installed» می‌ایستد [تأییدشده: scripts/fire-tmux.sh:289] |
| هسته‌ها | `nproc` این میزبان ۲۴. `core_of(A<n>)=n*2`. cpu ۰ و ۱ برای نگهبان و tmux [تأییدشده: scripts/fire-tmux.sh:118، scripts/fire-tmux.sh:208] | اگر هستهٔ حساب ≥ تعداد cpu باشد، `check` آن حساب را PROBLEM می‌کند و شروعش نمی‌کند [تأییدشده: scripts/fire-tmux.sh:138-139] |
| ulimit | nofile برابر ۱۰۴۸۵۷۶. rtprio برابر ۰ | موتور `SCHED_FIFO` تنظیم نمی‌کند. اگر nofile کم باشد، `connect` با خطای سیستم می‌میرد و اتصال‌ها `no live` می‌شوند |
| `nice -10` | فقط در `fire-tmux one` [تأییدشده: scripts/fire-tmux.sh:239] | بدون آن، زمان‌بند اولویت معمولی دارد. `LATE_LIMIT` هنوز ۱ms است |

## پ) شبکه

| مقصد | کجا | اگر نباشد |
|---|---|---|
| `api-mts.orbis.easytrader.ir` | `MTS_BASE` پیش‌فرض [تأییدشده: src/probe.rs:12] | barrage به آن وصل نمی‌شود مگر `--base-url` عوض شود |
| `login.emofid.com` | `LOGIN_HOST` و userinfo [تأییدشده: src/login.rs:25-27] | `login` شکست می‌خورد. fire با token-cache موجود هنوز می‌تواند برود |
| `d.easytrader.ir` | Origin پیش‌فرض [تأییدشده: src/auth.rs:17] | هدر Origin همین مقدار را دارد. موتور این دامنه را برای POST سفارش باز نمی‌کند |
| پورت | از URL. پیش‌فرض https یعنی ۴۴۳. آزمون ما پورت loopback تصادفی بود | `connect` خطا، سپس `no live connections` |
| DNS | `tokio::net::lookup_host` [تأییدشده: src/conn.rs:3130] | خطای `dns:` و استخر بالا نمی‌آید |
| `SARKHATI_PROXY` / `BURP_PROXY` | نام در `.env` هست. barrage آن را نمی‌خواند | خالی یا پر، روی استخر TCP این درخت اثری در کد دیده نشد |
| `SET[extra]` در پلن | به argv موتور چسبانده می‌شود [تأییدشده: scripts/fire-tmux.sh:227-230] | خالی یعنی فلگ اضافه نیست |

## ت) احراز هویت

ورود PKCE: userinfo، سپس same-login و startsession. [تأییدشده: src/login.rs:7-8]

`expires_at = obtained_s * 1000 + expires_in * 1000`. طول عمر همان `expires_in` پاسخ است، نه یک ثابت داخلی. [تأییدشده: src/login.rs:740]

مصرف توکن: اگر `expires_at` کمتر از ۶۰ ثانیهٔ دیگر باشد، `load_token` خطا می‌دهد. [تأییدشده: src/auth.rs:16، src/main.rs:427-431]

مسیر پیش‌فرض نشست: `$HOME/.local/state/sarkhati/session.json`. اگر `HOME` خالی باشد، `/var/lib/sarkhati/session.json`. زیر `/tmp` نیست. [تأییدشده: src/login.rs:39-47]

`write_session_file` بعد از نوشتن، روی یونیکس مجوز فایل را `0600` می‌گذارد. [تأییدشده: src/login.rs:781-815]

مسیر تولید: `<accounts-dir>/<id>/token-cache`. `sync` وقتی `BROKER_USER` نسبت به نوشتن قبلی عوض شود این فایل را پاک می‌کند. [تأییدشده: src/accounts.rs:321-346]

مجوز `.env` حساب: `0o600` در مسیر نوشتن ایزوله. [تأییدشده: src/accounts.rs:426]

اگر فایل توکن نباشد و میزبان loopback باشد، توکن آزمایشی `lab` گذاشته می‌شود. روی میزبان واقعی خطا است. [تأییدشده: src/main.rs:1657-1667] [آزمون‌شده: E1 با مسیر توکنِ ناموجود روی loopback]

اگر فایل باشد ولی منقضی، حتی loopback قبل از شاخهٔ lab خطا می‌گیرد. آزمون اول این کتاب به همین دلیل شکست و با مسیر ناموجود تکرار شد.

## ث) فایل‌ها

| مسیر | خواندن / نوشتن | اگر نباشد |
|---|---|---|
| `.env` | نام متغیرها: `BROKER_USER` و `_A2`…`_A11`، `BROKER_PASS` و همان پسوندها، `BROKER_LOGIN_URL`, `BROKER_API_HOST`, `BROKER_WS_HOST`, `OIDC_*`, `SARKHATI_IMPERSONATE`, `SARKHATI_PROXY`, `SARKHATI_TIMING_CLASS`, `TARGET_URL`, `BURP_PROXY`. کد موتور `SARKHATI_OFFSET_MS` را می‌خواند. `BROKER_WS_HOST` در `src/` خوانده نشد | login آن حساب خطا می‌دهد. fire با token-cache موجود به `.env` نیاز ندارد مگر `--login` |
| `fire-plan.conf` | `fire-tmux.sh` و `fire-time.py` | `check`/`start` می‌ایستد [تأییدشده: scripts/fire-tmux.sh:64] |
| `logs/<id>/` | `fire-tmux one` با `mkdir -p` می‌سازد و tee می‌کند [تأییدشده: scripts/fire-tmux.sh:219] | ساخته می‌شود. اگر mkdir شکست بخورد، one می‌ایستد |
| `reports/<id>/fire-<day>.json` | موتور با `--report` می‌نویسد. والد را خودش نمی‌سازد؛ اسکریپت `mkdir -p` می‌کند [تأییدشده: src/main.rs:1887-1888، scripts/fire-tmux.sh:219] | خطای `report …` و خروج غیرصفر، بعد از اینکه JSON روی stdout آمده |
| `<accounts-dir>/<id>/.env` و `token-cache` | sync و login | `problem_of`: «no credentials» یا «not logged in» و آن پنجره شلیک نمی‌کند |
| `headers.json` کنار حساب | اگر باشد `--headers-file` [تأییدشده: scripts/fire-tmux.sh:235] | هدر اضافه نیست. فایلِ داده‌شده اگر خراب باشد خطا است [تأییدشده: src/main.rs:277] |
| peer-dir adaptive | نوشتن اتمی JSON نقطه [تأییدشده: README و src/adapt.rs] | فقط وقتی فلگ باشد لازم است. نبودنش با فلگ، خطا یا fit خالی، بسته به مسیر؛ بدون فلگ بی‌اثر |

## ج) ترتیب اسکریپت‌ها

1. `clock-check.sh --log` از تایمر، مستقل از شلیک. خروجی در `logs/clock-YYYY-MM-DD.log`.
2. `fire-time.py live --write` زمان‌ها را در پلن می‌نویسد. `--fire` بعد از نوشتن، `fire-tmux.sh stop` و `start` را صدا می‌زند. اگر خودِ اندازه‌گیری زنده خراب شود، پلن قبلی شلیک نمی‌شود: زمان‌ها با آخرین `raw` قابل‌قبولِ `logs/clock-<امروز>.log` چیده می‌شوند، و اگر آن هم نباشد اجرا می‌ایستد. [تأییدشده: scripts/fire-time.py:583-607، scripts/fire-time.py:767-781]
3. `fire-time.py` می‌تواند `gate-sensor.py record` را هم شروع کند (`--sensor kernel` یا یک حساب). sensor به مسیر سفارش POST نمی‌زند. [تأییدشده: scripts/gate-sensor.py:1-22]
4. `fire-tmux.sh check` سپس `sync` باینری `-sync`، سپس `start`.
5. هر پنجره: `one <id>` که موتور را exec می‌کند.
6. بعد از روز: `oms-history.py` تاریخچه را به `logs/oms-history-*.jsonl` می‌کشد (فقط-خواندنی نسبت به سفارش). `analyze.py` گزارش‌ها را به `analysis/` تبدیل می‌کند و شبکه نمی‌زند. [تأییدشده: analysis/README.md]
7. `pack-logs.sh` زیپ یک روز را در `exports/` می‌سازد و اگر رمز یا توکن در فایل ببیند امتناع می‌کند. [تأییدشده: scripts/pack-logs.sh:14-15]

## چ) خروجی و خواننده‌ها

گزارش موتور یک JSON است با کلیدهای `03`. لاگ متنی، stderr همان فرایند است که `tee` در `logs/<id>/fire-<day>.log` می‌ریزد، و آخرش همان JSON. خط‌های پایدار: `engine_build=`، `CLOCK offset barrage:`، `burst_start … = <unix>`، `sit order_id=…`، `rank order_id=…`.

خواننده‌ها:

| ابزار | چه می‌خواند | اگر گزارش نباشد |
|---|---|---|
| `analyze.py` | `reports/**/fire-*.json` | جدول خالی |
| `oms-history.py` | گزارش برای offset روز، و API تاریخچه وقتی `pull` باشد | مرز create در `fire-time.py` ساخته نمی‌شود |
| `fire-time.py learn/live` | `raw_offset_ms` و sit/shot | تاریخچهٔ بد: پلن قبلی با `keep_plan` می‌ماند. اندازه‌گیری زندهٔ خراب: یا با offset صبح همان روز چیده می‌شود یا می‌ایستد |
| `dashboard.html` | یک آرایهٔ توکار، نه خواندن زندهٔ فایل در زمان این بررسی | صفحه همان دادهٔ داخل فایل را نشان می‌دهد. فیلد `late_ms` از موتور نیست |
| `dashboard.db` | فایل در ریشه هست | این کتاب schema را نخوانده. [نامعلوم] کدام جدول چه فیلدی دارد؛ `sqlite3 dashboard.db .schema` روشن می‌کند |
| `gate-sensor.py report` | jsonl سنسور کنار شلیک‌های گزارش | گزارش سنسور خالی می‌ماند |
