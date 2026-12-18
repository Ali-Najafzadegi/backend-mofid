# کتاب موتور شلیک

منبعِ حکم‌ها فایل‌های روی دیسک در همین درخت است، به‌اضافهٔ خروجیِ آزمون‌های loopback در `experiments/out/`. هیچ درخواستی به کارگزار واقعی زده نشده.

## برچسب‌ها

| برچسب | معنی |
|---|---|
| [تأییدشده: file:line] | همان خطِ کد خوانده شده |
| [آزمون‌شده: …] | روی کارگزار ساختگی یا محاسبهٔ آفلاین اجرا شده |
| [استنتاج] | چند شاهد، قطعی نیست |
| [نامعلوم] | در این درخت دیده نشد؛ راه روشن‌شدن کنارش است |

## چطور بخوانید

1. `01` یک شلیک را از CLI تا خروج می‌گوید.
2. `02` ساعت و offset. `03` تعریف فیلدها. `04` کدهای کارگزار.
3. `05` وابستگی‌ها. `06` خرابی. `07` چه چیزی زمان را جابه‌جا می‌کند.
4. `08` آزمون E1 تا E7. `09` چیزهایی که این درخت جوابشان را ندارد. `10` واژه‌ها.

## بیلدها

باینری `target/release/sarkhati-fire-engine` و `target/release/sarkhati-fire-engine-11` از commit `a65054d3325899b1a4f4f3c957a641d634950609` ساخته شدند. `--version` هر دو `0.1.0 (a65054d)` است، بدون `-dirty`. [آزمون‌شده: `--version` و فیلد `engine_build` در گزارش loopback]

منبع `3cb91e4` و `e8f44ba` در git این پوشه نیست. هر دو commit در کلون `/root/sfe-accounts-n` هستند (`3cb91e4f61feec2bac8c966493280a568d0cd94b` و `e8f44bad39599a753aa1009029196825493ac949`). نسخهٔ قبلی `-11` به `sarkhati-fire-engine-11.3cb91e4` منتقل شد. فایل `sarkhati-fire-engine` که قبلاً `a1f5cd1` بود با همین ساخت جایگزین شد. کپی `sarkhati-fire-engine.worktree-dirty-22f96910` هنوز `a1f5cd1-dirty` است.

| فایل | `--version` | تاریخ فایل | commit در این git |
|---|---|---|---|
| `target/release/sarkhati-fire-engine` | `0.1.0 (a65054d)` | ساخت بعد از commit | بله. `a65054d3325899b1a4f4f3c957a641d634950609` |
| `sarkhati-fire-engine-11` | `0.1.0 (a65054d)` | همان ساخت | همان commit. `fire-tmux.sh` همین نام را اجرا می‌کند |
| `sarkhati-fire-engine.worktree-dirty-22f96910` | `0.1.0 (a1f5cd1-dirty)` | 2026-11-10 02:00 | sha هست، درخت کثیف بوده |
| `sarkhati-fire-engine-11.3cb91e4` | `0.1.0 (3cb91e4)` | 2026-11-11 10:12 | شیء در این git نیست. منبع در `/root/sfe-accounts-n` |
| `sarkhati-fire-engine-11.279606d` | `0.1.0 (279606d)` | 2026-11-10 10:14 | خیر. همان کلون |
| `sarkhati-fire-engine-11.d63f653` | `0.1.0 (d63f653)` | 2026-11-10 14:55 | خیر. همان کلون |
| `sarkhati-fire-engine-11.e8f44ba` | `0.1.0 (e8f44ba)` | 2026-11-10 16:20 | شیء در این git نیست. منبع در `/root/sfe-accounts-n`. گزارش‌های 2026-11-11 فیلد `engine_build` همین را دارند |
| `sarkhati-fire-engine-sync` | `0.1.0 (d019057)` | 2026-11-10 14:18 | خیر. واحد systemd همین را برای `sync` صدا می‌زند |
| `sarkhati-fire-engine-sensor` | `0.1.0 (5ae6558-dirty)` | 2026-11-11 13:54 | خیر |
| `sarkhati-fire-engine-sensor.bak-5ae6558` | `0.1.0 (5ae6558)` | 2026-11-11 12:50 | خیر |

`sarkhati-fire-engine` (همان `a1f5cd1`) فلگ `--rank-after-ms` را رد می‌کند. `sarkhati-fire-engine-11` در `--help` این فلگ را دارد. [آزمون‌شده: `--help` هر دو باینری]

`scripts/fire-tmux.sh` پیش‌فرضِ باینری را `target/release/sarkhati-fire-engine-11` می‌گذارد. [تأییدشده: scripts/fire-tmux.sh:31]

آزمون‌های E1 تا E7 با `target/release/sarkhati-fire-engine` (`a1f5cd1`) و `http://127.0.0.1` اجرا شده‌اند. مسیر TLS/HTTP2 تولید با این آزمون یکی نیست؛ محلِ مُهر در کد مشترک است (`forward_order`). جزئیات در `08`.

## ماژول‌ها

کتابخانه `sarkhati_fire_engine`، باینری `sarkhati-fire-engine` از `src/main.rs`. [تأییدشده: Cargo.toml:9-15]

| ماژول | نقش کوتاه |
|---|---|
| `main.rs` | CLI |
| `barrage.rs` | زمان‌بند شلیک، گزارش، رتبه |
| `conn.rs` | استخر TCP/TLS، نوشتن، مُهر ارسال و جواب |
| `clock.rs` | `CLOCK_REALTIME` / `CLOCK_MONOTONIC`، offset |
| `oms.rs` | طبقه‌بندی متن جواب |
| `buy.rs` | بدنهٔ سفارش و تقسیم موجودی |
| `adapt.rs` | shadow / active |
| `accounts.rs` | چند حساب، هسته، `--offset-ms 0` |
| `fire.rs` | مسیر قدیمی W1/W2/W3 و فاصلهٔ ۳۰۰ms |
| `login.rs` / `auth.rs` | PKCE و فایل نشست |
| `warm_probe.rs` | نمونه‌های ساعت کارگزار |
| `sense.rs` | ثبت تأخیر فقط-خواندنی (درخت کاری) |
| `policy.rs` | `FIRE_EARLY_MS = 0` |

`Cargo.lock` در درخت نیست. نسخه‌های حل‌شده با `cargo tree --offline` در `05` است.

## بررسی راز

دستور (بعد از نوشتن همین پوشه):

```
rg -n -i -e 'eyJ' -e 'access_token' -e 'password' -e 'BROKER_PASS=' -e '[0-9]{1,3}(\\.[0-9]{1,3}){3}' docs/engine-book --glob '!experiments/out/**' --glob '!experiments/e6.c'
```

نتیجه، فقط روی `docs/engine-book/*.md` و `experiments/*.py`:

- رشتهٔ `eyJ`، `access_token`، `password`، `BROKER_PASS` و الگوی شناسهٔ سفارش `1121` پیدا نشد.
- تنها آدرس عددی در متن کتاب `127.0.0.1` است، به‌عنوان هدف loopback آزمون. آدرس کارگزار، NTP، یا شبکهٔ خصوصی نوشته نشده.
- `experiments/out/` خامِ آزمون است (زمان یونیکس و کلاس). شناسهٔ سفارش واقعی ندارد. در این پاراگراف باز نشده تا عددهای بزرگِ گزارش دوباره در فهرست نیایند.
