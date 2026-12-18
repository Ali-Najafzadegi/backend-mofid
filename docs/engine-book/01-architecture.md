# معماری و یک شلیک

نقطهٔ ورود `main` در `src/main.rs` است. زیر فرمان پیش‌فرضِ تولید `fire` است و مسیر barrage است. `--legacy-fire` راه curl و پنجره‌های W1/W2/W3 را نگه می‌دارد. [تأییدشده: src/main.rs:1-4، src/lib.rs:1-4]

`FIRE_EARLY_MS` برابر ۰ است و به ساعت انتظار اضافه نمی‌شود. [تأییدشده: src/policy.rs:4-8]

## پیش‌فرض‌های CLI که زمان را می‌سازند

از `fire --help` ساختار و از تعریف clap: [تأییدشده: src/main.rs:134-296]

| فلگ | پیش‌فرض | اثر |
|---|---|---|
| `--gate` | `08:45:00` | صفرِ محور adaptive |
| `--burst-start` | `08:44:52` | اولین موعد |
| `--burst-end` | `08:45:05` | پایان پنجره وقتی adaptive خاموش است |
| `--spacing-ms` | `1` | گام موعدها. در dry-run اگر همین ۱ بماند به ۱۰ بدل می‌شود [تأییدشده: src/main.rs:1807] |
| `--max-shots` | `15000` | سقف تعداد |
| `--conns` | `16` | اتصال گرم |
| `--spare-conns` | `8` | اتصال یدک |
| `--max-inflight` | `4` | جریان همزمان روی هر اتصال |
| `--stall-ms` | `150` | اتصالِ بی‌جواب را رد می‌کند |
| `--detach-writes` | `true` | زمان‌بند فقط تحویل می‌دهد؛ نوشتن روی نخِ اتصال است |
| `--keepalive-ms` | `60000` | فاصلهٔ PING/GET |
| `--warm-ahead-ms` | `120000` | بیدار شدن برای اتصال |
| `--ntp-ahead-ms` | `30000` | اندازه‌گیری offset |
| `--ready-ahead-ms` | `3000` | خواندن دوبارهٔ موجودی |
| `--samples` | `30` | نمونهٔ ساعت |
| `--ntp-spacing-ms` | `200` | فاصلهٔ نمونه‌ها |
| `--max-consecutive-unknown` | `5` | توقف بعد از این تعداد `unknown` پشت‌سرهم. ۰ یعنی خاموش |
| `--reserve-pct` | `0.5` | درصدِ کنارگذاشته از قدرت خرید |
| `--offset-ms` | ندارد | اگر باشد بر `SARKHATI_OFFSET_MS` مقدم است |
| `--rank-after-ms` | `30000` در درخت کاری | در باینری `a1f5cd1` این فلگ وجود ندارد |
| `--pin-scheduler-core` | ندارد | pin زمان‌بند |
| `--io-core` | ندارد | pin نخ شبکه |
| `--cores-per-account` | `1` | فقط با `--accounts-dir` |
| `--adaptive` | خاموش | `shadow` یا `active` |

تولید از راه `fire-tmux.sh` این‌ها را عوض می‌کند: `--offset-ms 0`، `--conns` و `--spare-conns` و `--spacing-ms` از `fire-plan.conf`، هسته = شمارهٔ حساب × ۲. [تأییدشده: scripts/fire-tmux.sh:29-31، scripts/fire-tmux.sh:118-119، scripts/fire-tmux.sh:228-234]

## از رشتهٔ ساعت تا موعد هر شلیک

`tehran_hms_to_server_ms` آرگومان offset را نادیده می‌گیرد (`_offset_ms`) و میلی‌ثانیهٔ یونیکسِ همان ساعت تهران را برمی‌گرداند. [تأییدشده: src/clock.rs:606-621]

کسر ثانیه ۱ تا ۳ رقم است و با صفر از چپ به سه رقم می‌رسد. `.4` یعنی ۴۰۰ms و `.6` یعنی ۶۰۰ms. چهار رقم خطا است. [تأییدشده: src/clock.rs:554-580] [آزمون‌شده: E4، `08:44:59.4` → `08:44:59.400`]

موعد شلیک `i` وقتی adaptive خاموش است:

`scheduled = burst_start_ms + i * spacing_ms`

تا `scheduled >= burst_end` یا `i >= max_shots`. [تأییدشده: src/barrage.rs:736-742]

باینری `a1f5cd1` این را در dry-run و confirm هر دو واقعاً POST می‌کند اگر میزبان loopback باشد. confirm برای میزبان غیر loopback اجباری است. [تأییدشده: src/main.rs:1650-1656]

## نخ‌ها

```mermaid
sequenceDiagram
  participant Main
  participant RT as tokio worker
  participant Sch as fire-scheduler
  participant Lane as order lane
  participant IO as h2 یا h1
  participant Sk as سوکت
  Main->>RT: run_barrage
  RT->>RT: انتظار تا warm / ntp / ready
  RT->>Sch: drive_shots روی نخ OS
  Sch->>Sch: park تا Instant موعد
  Sch->>Lane: handoff_order (پایان handoff_us)
  Lane->>IO: encode و write
  IO->>Sk: poll_write یا write_all+flush
  IO-->>RT: Flushed و sent_ms
  Sk-->>IO: هدر، بعد بدنه
  IO-->>RT: Finished و response_ms
  RT->>RT: parse_order
```

زمان‌بند یک نخ OS به نام `fire-scheduler` است. داخل runtime چندنخی با `block_in_place` صدا زده می‌شود تا خواننده‌ها نایستند. [تأییدشده: src/barrage.rs:645-702، src/barrage.rs:573-577]

بیدار شدن: تا ۲ms مانده `sleep` تکه‌های حداکثر ۵۰ms؛ بعد spin. اگر `--io-core` جدا از هستهٔ زمان‌بند باشد، `scheduler_owns_cpu` کل انتظار را spin می‌کند. دلیل در کامنت: بیدار شدن دیرِ ۳ تا ۷ms شلیک را به‌خاطر `LATE_LIMIT` می‌اندازد. [تأییدشده: src/barrage.rs:46-50، src/barrage.rs:622-642]

`LATE_LIMIT` برابر ۱ms است. اگر لحظهٔ بیدار شدن بیش از این از موعد عقب باشد، شلیک `missed` می‌شود و فرستاده نمی‌شود. [تأییدشده: src/barrage.rs:37، src/barrage.rs:760-766]

pin با `sched_setaffinity`. تعداد هسته از `/sys/devices/system/cpu/cpuN` است، نه از ماسک taskset. [تأییدشده: src/barrage.rs:533-570] اولویت realtime در این کد ست نمی‌شود. `ulimit -r` این میزبان ۰ است. `fire-tmux.sh` فقط `nice -n -10` می‌گذارد. [تأییدشده: scripts/fire-tmux.sh:239]

runtime پیش‌فرض `Runtime::new()` است (چندنخی tokio). با `--io-core` یک worker که به همان هسته pin شده. [تأییدشده: src/main.rs:1743-1762] نسخهٔ tokio در `05`.

## اتصال

`ConnPool::establish` برای هر اسلات `TcpStream::connect` بعد از `lookup_host`. [تأییدشده: src/conn.rs:2562-2566، src/conn.rs:3130-3134]

TLS با rustls، ALPN برابر `h2` سپس `http/1.1`. ریشهٔ گواهی، فروشگاه سیستم است. [تأییدشده: src/conn.rs:2531-2550]

`TCP_NODELAY` روشن است. `SO_KEEPALIVE` با idle برابر ۶۰۰ ثانیه. کامنت می‌گوید keepalive مؤثر، PING یا GET است. [تأییدشده: src/conn.rs:3137-3148]

حلقهٔ keepalive هر `keepalive_ms`: برای h2 یک PING، برای h1 یک GET روی `warm_path` اگر اتصال بیکار باشد. [تأییدشده: src/conn.rs:3196-3248]

پروکسی در `conn.rs` تنظیم نمی‌شود. نام `SARKHATI_PROXY` در این درخت فقط داخل آزمون dotenv است و به استخر وصل نشده. [تأییدشده: جست‌وجوی `SARKHATI_PROXY` در `src/`]

یدک: `--spare-conns` اتصال اضافه. اسلات مرده یکی را که handshake تمام شده برمی‌دارد. [تأییدشده: src/main.rs:219-221، src/conn.rs:1738]

تولید روی گزارش‌های 2026-11-11 فیلد `alpn` برابر `h2` است. آزمون loopback چون URL برابر `http://` بود `http/1.1` گرفت. [آزمون‌شده: E1، `alpn=http/1.1`]

## لحظهٔ ارسال

زمان‌بند در `submit` بدنه را از `PreparedShots::body_for_unix_ms(scheduled)` می‌گیرد، ردیف را با کلاس `inflight` می‌گذارد، و `handoff_order` را صدا می‌زند. `handoff_us` طول همین فراخوانی است و برگشتن از آن است؛ نوشتن سوکت داخلش نیست وقتی `detach_writes` روشن است. [تأییدشده: src/barrage.rs:1658-1692، src/conn.rs:1287-1289]

`handoff_order` یک permit از سمافور اتصال می‌گیرد و job را در کانال می‌گذارد. اگر بودجه پر باشد `saturated` و شلیک روی خط نمی‌ماند. [تأییدشده: src/conn.rs:1287-1320، src/conn.rs:2055-2074]

بعد، task اتصال:

- h2: `send_request` و `send_data`، سپس `wait_for_write` تا شمارندهٔ `poll_write` که حداقل یک بایت را قبول کرده زیاد شود. آن‌وقت `Flushed` ساخته می‌شود. [تأییدشده: src/conn.rs:2366-2394، src/conn.rs:2474-2486، src/conn.rs:3168-3178]
- h1: `write_all` و بعد `flush`، آن‌وقت `Flushed`. [تأییدشده: src/conn.rs:2775-2790]

`sent_ms` داخل `forward_order`، بعد از رسیدن سیگنال flush، با `server_now_ms(offset)` پر می‌شود. [تأییدشده: src/conn.rs:2248-2253]

پس `sent_ms` شروع تابع ارسال نیست. برای h1 پایان `flush` است. برای h2 اولین `poll_write` موفق است، نه لزوماً تمام بدنه و نه ACK طرف مقابل. پرسش الف در `03`.

## جواب

h2 بدنه را تا تمام شدن `data()` می‌خواند و بعد `RawResp` را می‌فرستد. [تأییدشده: src/conn.rs:2395-2417]

h1 بعد از flush تابع `read_h1_response` را تا کامل شدن جواب صدا می‌زند. [تأییدشده: src/conn.rs:2791-2794]

`response_ms` در `forward_order` بعد از تمام شدن این کار است، قبل از `parse_order`. [تأییدشده: src/conn.rs:2255-2263، src/barrage.rs:836-854]

پارس در `parse_order`: اگر وضعیت ۴۲۹ یا ۴۰۱ یا ۴۰۳ باشد کلاس همان است و توقف است. وگرنه JSON. `ok` فقط وقتی است که وضعیت ۲xx باشد و `isSuccessful` دقیقاً `true`. [تأییدشده: src/barrage.rs:295-339، src/oms.rs:51-64]

بعد از آخرین submit، تا ۳ ثانیه (`DRAIN`) اگر `inflight > 0` هر ۲ms پمپ می‌شود. جوابی که در این مدت تمام نشود روی کلاس `inflight` می‌ماند و `response_ms` ندارد. [تأییدشده: src/barrage.rs:42، src/barrage.rs:1753-1760] [آزمون‌شده: E5 بدنهٔ ناقص، کلاس `inflight`]

## بعد از شلیک

گزارش JSON روی stdout و، اگر `--report` باشد، در همان فایل. [تأییدشده: src/main.rs:1885-1888]

رتبه: `capture_sit_ranks` یک GET لیست سفارش و یک GET جایگاه می‌زند و `rank` / `volume_ahead` را روی sit می‌نویسد. [تأییدشده: src/barrage.rs:1986-2024]

درخت کاری بعد از آن یک خواندن دیررس دارد (`--rank-after-ms`، پیش‌فرض ۳۰۰۰۰). خواندن اول در `rank_early` می‌ماند. باینری `a1f5cd1` این فلگ را ندارد. باینری `-11` فلگ را در help دارد؛ منبع `3cb91e4` در git نیست. [تأییدشده: src/barrage.rs:2147-2156، src/main.rs:293-296]

توقف زنده: اولین دلیل در `reason` می‌ماند. `sits` وقتی تعداد `ok` به `n_orders` برسد. `hard` برای `7002`/`7005`/`hard` قبل از هر ok. `post-sit` اگر ok قبلاً آمده باشد. `unknown` بعد از رشتهٔ `--max-consecutive-unknown`. `http_429` / `http_401` / `http_403` فوری. `13021` توقف نیست. [تأییدشده: src/barrage.rs:886-911]

اگر بیش از نیمی از اتصال‌ها مرده باشند `majority_dead`، مگر `--min-live-conns` که آن‌وقت برچسب `min_live` است. [تأییدشده: src/barrage.rs:229-235، src/barrage.rs:801-808]
