# آزمون‌های E1 تا E7

میزبان: loopback. باینری: `target/release/sarkhati-fire-engine` نسخهٔ `0.1.0 (a1f5cd1)`. URL برابر `http://127.0.0.1:<port>` پس ALPN برابر `http/1.1` شد. کارگزار واقعی صدا زده نشد. توکن: مسیر فایل ناموجود تا شاخهٔ loopback در `src/main.rs:1660` فعال شود. شناسهٔ سفارش ساختگی در این صفحه نوشته نمی‌شود؛ فقط `has_order_id`.

رانر: `docs/engine-book/experiments/run_experiments.py`. سرور: `experiments/mock_oms.py`. خلاصهٔ ماشین‌خوان: `experiments/out/results.json`.

دستور شکل (جزئیات در رانر):

```
target/release/sarkhati-fire-engine fire --confirm --allow-late \
  --base-url http://127.0.0.1:PORT --isin IRO1TEST0001 --symbol LAB \
  --token-cache /tmp/sarkhati-engine-book-no-session.json \
  --orders 1 --reserve-pct 0 --conns 1 --spare-conns 0 \
  --warm-ahead-ms 250 --ntp-ahead-ms 180 --ready-ahead-ms 60 \
  --samples 8 --ntp-spacing-ms 5 --offset-ms 0 \
  --spacing-ms 40 --max-shots 1 --max-consecutive-unknown 0
```

## E1 — هدر در +۵۰ms، بدنه در +۱۵۰ms

سرور بعد از خواندن کامل درخواست ۵۰ms خوابید، هدر را فرستاد، ۱۰۰ms دیگر خوابید، بدنه را فرستاد.

| نقطه | میلی‌ثانیهٔ نسبی از recv درخواست |
|---|---|
| `sent_ms` و recv درخواست | ۰ (یک عدد) |
| ارسال هدر | +۵۱ |
| ارسال بدنه | +۱۵۱ |
| `response_ms - sent_ms` | ۱۵۱ |

`response_ms` با تمام شدن بدنه ثبت شد، نه با هدر. `sent_ms` با تحویل درخواست به mock یکی بود. [آزمون‌شده]

این مسیر h1 است. در h2 همان تابع `forward_order` مُهر را می‌زند، ولی شرط flush «اولین `poll_write` موفق» است نه `write_all`. [تأییدشده: src/conn.rs:2248-2262، src/conn.rs:2392]

## E2 — خواندن کند

حالت اول: بعد از رسیدن بایت‌ها، خواندن یک‌بایتی با `TCP_WINDOW_CLAMP`. درخواست ۲۳۴ بایتی همان میلی‌ثانیه تمام شد. `sent_ms - scheduled_ms = 0` مثل حالت سریع. پنجره بعد از آن که کرنل بسته را قبول کرده بود کوچک شد.

حالت دوم: clamp قبل از هر `recv`، سپس ۲۵۰ms سکوت. clamp موفق بود، ولی GET سلامت ۲۲۸ بایت باز هم در کرنل نشسته بود و استخر با `no live connections` بالا نیامد. شلیکی ثبت نشد.

نتیجه: برای بدنهٔ سفارش در این اندازه، کند خواندنِ طرف مقابل `sent_ms` را جابه‌جا نکرد، چون `flush` با قبول کرنل برمی‌گردد نه با خواندن برنامهٔ مقابل. آزمایشی که پنجره را قبل از نوشتن واقعاً صفر کند و نوشتن را بلوکه کند، در این اجرا ساخته نشد. [آزمون‌شده] [نامعلوم: اندازهٔ بافر ارسال که از آن به بعد h2/h1 می‌ایستد]

## E3 — tcpdump

اجرای اول، روی h1 و بدون `-U`: `tcpdump -i lo -w experiments/out/e3.pcap` فایل ساخت و ۰ بسته در بازخوانی داشت. فاصلهٔ لاگ تا بستهٔ روی سیم اندازه‌گیری نشد. جایگزین همان اجرا: recv سرور با `sent_ms` یکی بود و در تکرار split `response_ms-sent_ms` برابر ۱۵۱. [آزمون‌شده: شکست آن tcpdump]

تکرار روی HTTP/2 با TLS، باینری `sarkhati-fire-engine-11` نسخهٔ `0.1.0 (a65054d)`، فقط `127.0.0.1`. CA محلی در `/usr/local/share/ca-certificates/sarkhati-loopback-ca.crt` نصب شد (`update-ca-certificates`: یک گواهی اضافه شد) تا `rustls-native-certs` آن را بپذیرد. سرور `examples/loopback_h2.rs` فقط ALPN برابر `h2` دارد. `tcpdump -i lo -n -U -w` این بار ۷۱ بسته گرفت. گزارش: `alpn=h2`، `engine_build=a65054d`، `offset_ms=0`، `offset_source=forced`. [آزمون‌شده]

سفارش همان الگوی E1 بود: بعد از خواندن کامل بدنه، ۵۰ms تا هدر و ۱۰۰ms تا بدنهٔ پاسخ.

| نقطه | فاصله از `sent_ms` |
|---|---|
| اولین بستهٔ TCP اتصال (SYN گرم‌کردن) | −۳۸۱٫۹ ms |
| اولین بستهٔ خود سفارش (payload کلاینت، ۳۳۵ بایت) | +۰٫۳۵ ms |
| سرور، درخواست کامل خوانده شد | ۰ ms (همان میلی‌ثانیه) |
| بستهٔ پاسخِ هدر | +۵۲٫۲ ms |
| بستهٔ پاسخِ بدنه | +۱۵۴٫۱ ms |
| `response_ms - sent_ms` | ۱۵۴ |

`sent_ms` عدد صحیحِ کفِ همان میلی‌ثانیه است و بستهٔ سفارش داخل همان میلی‌ثانیه، ۰٫۳۵ms بعد از مرز آن، روی `lo` دیده شد. `response_ms` با بستهٔ بدنه یکی است، نه با بستهٔ هدر. [آزمون‌شده: tcpdump `-tt` روی loopback و لاگ سرور]

## E4 — کسر و ۱۰٬۰۰۰ شلیک

| ورودی | خروجی خط `burst_start` |
|---|---|
| `08:44:59.4` | `08:44:59.400` و unix `…9400` |
| `08:44:59.6` | `08:44:59.600` و unix `…9600` |

هر دو موعد گذشته بودند، پس کلاس `missed` شد و POST نرفت. پارس ساعت قبل از آن چاپ شده. [آزمون‌شده]

ده‌هزار شلیک با `--spacing-ms 1` و جواب `11000` (تا روی ok نایستد):

- تعداد ۱۰۰۰۰، کلاس همه `11000`، `missed=0`، `saturated=0`
- فاصلهٔ `scheduled_ms` فقط `{1}`
- همهٔ موعدها صحیح
- `sent_ms - scheduled_ms` فقط ۰ یا ۱
- `drive.max_late_us=635`
- `handoff_us` برابر p50=۲ و p99=۱۶
- `flush_lag_ms` برابر p50=۰ و p99=۰

کفِ میلی‌ثانیه دیده می‌شود. گرد کردن به ۰٫۴ms وجود ندارد چون فیلد زیر ms ندارد. [آزمون‌شده]

## E5 — برچسب جواب‌ها

ترتیب kind سرور و کلاس گزارش:

| kind سرور | http | class | `has_order_id` | توقف |
|---|---|---|---|---|
| 11000 | 200 | `11000` | نه | نه |
| 13021 | 200 | `13021` | نه | نه |
| 8006 | 200 | `unknown` | نه | نه (سقف unknown صفر شده بود) |
| 1003 | 200 | `unknown` | نه | نه |
| 8702 | 200 | `11000` | نه | نه |
| کد 9999 | 200 | `unknown` | نه | نه |
| `{}` | 200 | `unknown` | نه | نه |
| 502 متن غیر JSON | 502 | `unknown` | نه | نه |
| 200 و `isSuccessful: true` بدون id | 200 | `ok` | نه | نه، چون `--orders` بالا بود |
| 200 و `isSuccessful: true` با id | 200 | `ok` | بله | نه در این شلیک |

جدا:

| kind | class | stop_reason | outcome |
|---|---|---|---|
| 7002 | `7002` | `hard` | `hard` |
| 429 | `http_429` | `http_429` | `stopped` |
| هدر با `Content-Length: 80` و بدنهٔ ناتمام، نگه داشتن ۵s | `inflight` | تهی | `window_end` |

`response_ms` برای نیمه‌کاره تهی ماند. [آزمون‌شده]

## E6 — سربار مُهر

موتور کلیدی برای خاموش کردن مُهر ندارد. اندازه‌گیری جایگزین، برنامهٔ C در `experiments/out/e6.c` با ۲۰۰هزار دور `clock_gettime(CLOCK_MONOTONIC)`:

`plain_ns_per 3.5` ، `stamped_ns_per 78.5` ، `delta_ns_per 75.0` ، `p99_stamp_ns 50`.

`handoff_us` همان ده هزار شلیک (مُهر روشن، کار واقعی handoff): p50 برابر ۲µs و p99 برابر ۱۶µs. اختلاف مُهر در این replica حدود ۰٫۰۷µs است. این Δ موتور نیست. [آزمون‌شده: replica]

## E7 — offset یک بار

ساعت mock: `serverTimestamp = client_ms` (diff صفر). forced جدا داده شد.

| اجرا | offset نهایی | `scheduled_ms` | `sent_ms` | `sent_local_ms` | recv در mock |
|---|---|---|---|---|---|
| E7_zero | ۰، `forced_cli` | 1794582556080 | همان | همان | همان، `t_ms` یکی بیشتر |
| E7_plus | ۴۰، `forced_cli` | 1794582559146 | همان | 1794582559106 | 1794582559106 |

دیوار ۴۰ms زودتر رسیده. `sent_ms` روی ساعت جابه‌جا مانده و با موعد برابر است. یک بار، نه دو بار داخل موتور.

فرمول آفلاین `fire-time.py` با `raw=40` و کلید +۲ms: `shift_vs_no_raw_ms = -40`. شروع محاسبه‌شده `08:44:59.282`. شبکه نزد.

`scripts/fire-tmux.sh` رشتهٔ `--offset-ms 0` را دارد. [آزمون‌شده]

جمع: موتور یک offset forced را دقیقاً یک بار در `server_now_ms` می‌گذارد. `fire-time.py` یک بار دیگر می‌تواند همان مقدار را از HMS کم کند. مسیر تولید دومی را در پلن می‌نویسد و اولی را با `--offset-ms 0` خاموش می‌کند. روشن بودن هر دو، دو جابه‌جایی است.
