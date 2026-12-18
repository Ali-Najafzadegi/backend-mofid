# تعریف فیلدها

ساعت فیلدهای `*_ms` مگر جایی که «محلی» نوشته شده، ساعت `server_now_ms` است: دیوار به‌اضافهٔ `trunc(offset)`. در تولید offset اجباری ۰ است، پس با دیوار یکی است. [تأییدشده: src/clock.rs:367-369]

باینری آزمون `a1f5cd1`. درخت کاری فیلدهای `oms_create_*` و `rank_early` را به گزارش اضافه می‌کند؛ commit `a1f5cd1` این فلگ را ندارد. گزارش‌های 2026-11-11 با `engine_build=e8f44ba` کلیدهای sit را دارند: `rank`, `rank_early`, `volume_ahead`, `volume_ahead_early`. `oms_create_us` در آن فایل‌ها نبود. [آزمون‌شده: کلیدهای JSON، بدون مقدار شناسه]

## پرسش‌های الف تا چ

**الف) `sent_ms`.** شروع تابع ارسال نیست. پایان `handoff_us` هم نیست. مُهر در `forward_order` است، بعد از سیگنال flush. [تأییدشده: src/conn.rs:2248-2253]

- h1: بعد از `write_all` و `flush`. [تأییدشده: src/conn.rs:2775-2790]
- h2: بعد از اولین `poll_write` که دست‌کم یک بایت را به کرنل داده. بقیهٔ بدنه و ACK در این شرط نیست. [تأییدشده: src/conn.rs:2392-2394، src/conn.rs:3168-3178]

آزمون h1 روی loopback: `sent_ms` با میلی‌ثانیهٔ recv کاملِ درخواست در mock یکی بود (اختلاف ۰). تأخیرِ خواندنِ بدنهٔ جواب، `sent_ms` را تکان نداد. [آزمون‌شده: E1 و E2]

**ب) `response_ms`.** رسیدن هدر نیست و پایان `parse_order` نیست. بعد از خواندن تمام بدنه است، و پارس بعد از این مُهر در `apply_notice` اجرا می‌شود. [تأییدشده: src/conn.rs:2395-2417، src/conn.rs:2255-2263، src/barrage.rs:844-854]

آزمون: هدر در حدود +۵۰ms، بدنه در +۱۵۰ms، `response_ms - sent_ms = 151`. [آزمون‌شده: E1]

**پ) `ok`.** شرط مثبت است: وضعیت HTTP در ۲۰۰..۲۹۹ و `isSuccessful == true`. شاخهٔ پایانیِ تطبیق، `OmsClass::Unknown` و رشتهٔ کلاس `"unknown"` است. هر چیز که خطا نیست، ok نمی‌شود. JSON خالی، ۲۰۰ بدون `isSuccessful`، و کد ناشناخته همه `unknown` شدند. ۲۰۰ با `isSuccessful: true` و بدون شناسه، کلاس `ok` شد و `order_id` تهی ماند. [تأییدشده: src/barrage.rs:315-331، src/oms.rs:51-64] [آزمون‌شده: E5]

اگر `ok == true` باشد، `classify_message` حتی وقتی متن کد ۷۰۰۲ دارد باز هم `Ok` برمی‌گرداند. [تأییدشده: src/oms.rs:51-53 و آزمون همان فایل در src/oms.rs:448-449]

**ت) ناقص و ناشناخته.** بدنهٔ ناتمام تا پایان `DRAIN` (۳ ثانیه) کلاس `inflight` می‌ماند و `response_ms` تهی است. [تأییدشده: src/barrage.rs:42، src/barrage.rs:1753-1760] [آزمون‌شده: E5، elapsed حدود ۵٫۲s شامل آماده‌سازی، کلاس `inflight`]

کد ناشناخته، ۸۰۰۶، ۱۰۰۳، ۵۰۲ با بدنهٔ غیر JSON: کلاس `unknown`. پنج تای پشت‌سرهم با پیش‌فرض `--max-consecutive-unknown 5` دلیل توقف را `unknown` می‌کند. ۰ این توقف را خاموش می‌کند. [تأییدشده: src/main.rs:200-202، src/barrage.rs:905-909] [آزمون‌شده: E5]

`missed` یعنی زمان‌بند بیش از ۱ms دیر بیدار شده یا موعد قبلاً گذشته و اصلاً submit نشده. `saturated` یعنی بودجهٔ in-flight پر بوده. این دو برچسبِ جواب ناقص نیستند. [تأییدشده: src/barrage.rs:744-771، src/barrage.rs:1713-1729]

**ث) `t_open`.** اولین ردیف بعد از مرتب‌سازی بر `index` که کلاسش دقیقاً `ok` است و `sent_ms` دارد. `unknown`، ۱۳۰۲۱، ۷۰۰۲ و `http_*` دیگر این فیلد را پر نمی‌کنند. اگر هیچ `ok` نباشد مقدار `null` است. یادداشت خود گزارش: «flush time of the first shot whose class is ok». [تأییدشده: src/barrage.rs:409، src/barrage.rs:507]

**ج) `first_ok`.** بعد از `sort_by_key(index)`، اولین ردیف با کلاس `ok`. ملاک اندیس است، نه `response_ms`. [تأییدشده: src/barrage.rs:388، src/barrage.rs:408، src/barrage.rs:491-498]

**چ) `handoff_us` و `send_return_us`.** یک اندازه‌گیری. همان JSON دو بار کلید می‌خورد. [تأییدشده: src/barrage.rs:1775-1781] در E1 تا E7 مقدار دو کلید برابر بود. [آزمون‌شده]

اندازه‌گیری: `Instant` دور `handoff_order` یا `try_submit_order`. نوشتن سوکت را، با پیش‌فرض `detach_writes=true`، شامل نمی‌شود. [تأییدشده: src/barrage.rs:1672-1692]

## جدول

| فیلد | کجا | فرمول | واحد / ساعت |
|---|---|---|---|
| `scheduled_ms` | `schedule_shots` src/barrage.rs:736-739 و ردیف src/barrage.rs:189 | `start + index * spacing` یا مقدار ShotClock | ms، محور سرور. ساختنش از HMS دیوار است و offset را داخل خودش ندارد |
| `sent_ms` | src/conn.rs:2252 روی ردیف src/barrage.rs:830-833 | `server_now_ms(offset)` بعد از flush | ms سرور. پرسش الف |
| `sent_local_ms` | src/barrage.rs:1068-1071 | `sent_ms - trunc(offset)` | ms دیوار [تأییدشده: src/clock.rs:530-533] |
| `response_ms` | src/conn.rs:2262 روی ردیف src/barrage.rs:854 | `server_now_ms` بعد از بدنه | ms سرور. پرسش ب |
| `response_local_ms` | src/barrage.rs:1070-1072 | `response_ms - trunc(offset)` | ms دیوار |
| `late_ms` | در `src/` و در رشتهٔ باینری‌های این درخت نیست | — | [نامعلوم] فقط داخل آرایهٔ توکار `dashboard.html` دیده شد. سازنده‌اش در این ریپو نیست. `09` |
| `flush_lag_ms` | src/barrage.rs:1763-1786 | برای هر شلیک `sent_ms - scheduled_ms`، بعد p50 و p99 | ms. شیء `{p50,p99,n}` نه یک عدد روی هر شلیک |
| `handoff_us` | src/barrage.rs:1692 و 1775-1780 | میکروثانیهٔ برگشت از handoff، بعد p50/p99 | µs، `Instant` |
| `send_return_us` | src/barrage.rs:1781 | همان شیء `handoff_us` | همان. پرسش چ |
| `drive.submitted` | src/barrage.rs:769-770 و 1769-1774 | تعداد `ShotSend::Sent` | شمارش |
| `drive.missed` | src/barrage.rs:746-765 | بیداری دیرتر از ۱ms یا موعد گذشته | شمارش |
| `drive.saturated` | src/barrage.rs:771 | بودجه پر | شمارش |
| `drive.max_late_us` | src/barrage.rs:768 | بیشینهٔ `woke - deadline` برای شلیک‌هایی که ارسال شدند | µs. شامل missedها نیست چون آن‌ها قبل از این خط `continue` می‌کنند |
| `drive.max_send_late_us` | نیست | — | [نامعلوم] |
| `drive.low_core_park` | نیست | — | [نامعلوم] |
| `drive.tolerant` | نیست | — | [نامعلوم] |
| `class` | src/barrage.rs:324-331 | جدول `04` | رشته |
| `ok` به‌صورت کلاس | همان، رشته `"ok"` | پرسش پ | روی شلیک، نه یک بولین جدا در گزارش barrage |
| `first_ok` | src/barrage.rs:491-498 | کمترین index با کلاس ok | شیء یا null. پرسش ج |
| `sits` | src/barrage.rs:467-480 | هر ok یک عضو | آرایه |
| `sit.order_id` | همان | وجود شناسه؛ مقدار در این کتاب نوشته نمی‌شود | رشته یا null |
| `sit.qty` | src/barrage.rs:476 | `qty_each` برنامه، نه فیلد جواب | سهم |
| `sit.rank` / `volume_ahead` | src/barrage.rs:1895-1905 | از GET جایگاه | عدد یا null |
| `sit.rank_early` | src/barrage.rs:2147-2155 | کپی رتبهٔ اول قبل از خواندن دیررس | فقط درخت کاری و باینری‌ای که این کد را دارد |
| `rank_read` | src/barrage.rs:2159-2167 | `{after_ms, last_shot_ms, due_ms, read_ms, done, ok}` | `last_shot` از `sent_local_ms` [تأییدشده: src/barrage.rs:2138-2144] |
| `rank_captured` | src/barrage.rs:1942-1964 و 1976 | true اگر هر sitِ دارای شناسه، یا rank عددی داشته باشد یا `reason` ناتهی | بولین. نام `rank_capture` در کد نیست |
| `t_open` | src/barrage.rs:409 | پرسش ث | شیء `{shot, sent_ms, scheduled_ms, class, note}` فقط برای کلاس `ok`؛ وگرنه `null` |
| `outcome` | src/barrage.rs:416-432 | `sit` اگر ok باشد؛ وگرنه `hard` یا `stopped` یا `window_end` | رشته |
| `stop_reason` | src/barrage.rs:820-825 و 362-379 | اولین دلیل زنده؛ اگر `hard` باشد ولی ok و 7002/7005 دیده شود و `hard` واقعی نباشد، به `sits` یا `post-sit` اصلاح می‌شود | رشته، ممکن است تهی بماند (`window_end`) |
| `conn_id` | src/barrage.rs:1708 و 856 | شناسهٔ اسلاتی که handoff قبول کرد؛ روی Finished دوباره نوشته می‌شود | عدد |
| `conn_gen` | src/barrage.rs:1709 | generation همان اسلات در لحظهٔ handoff | عدد. با تعویض سوکت زیاد می‌شود [تأییدشده: src/conn.rs:516] |
| `conn_fallback` | نیست | — | [نامعلوم] |
| `intended_conn_id` | نیست | — | [نامعلوم] |
| `http_status` | src/barrage.rs:855 | وضعیت HTTP جواب | عدد یا null اگر جواب نرسیده |
| `broker_message` | src/barrage.rs:857-858 | متن بریده‌شده تا ۱۸۰ نویسه، فقط اگر ناتهی باشد کلید گذاشته می‌شود | src/barrage.rs:275-277 |
| `order_id` | src/barrage.rs:318-323 | از فیلد JSON `id` اگر رشتهٔ ناتهی یا عدد باشد. `orderId` در این تابع خوانده نمی‌شود (در `oms.rs` خوانده می‌شود) | وجودش در آزمون E5 ثبت شد، مقدار نه |
| `oms_create_datetime` | src/barrage.rs:454-456 و 2030-2037 | متن `createDateTime` اگر در جواب POST یا بعداً در لیست باشد | درخت کاری |
| `oms_create_us` | src/barrage.rs:2031-2036 | همان لحظه به میکروثانیهٔ یونیکس | روی sit |
| `oms_minus_sent_us` | src/barrage.rs:2032-2034 | `created_us - sent_ms * 1000` | µs |
| `offset_ms` | src/barrage.rs:1788 | `clock.final_ms` | ms، همان که زمان‌بندی استفاده کرد |
| `raw_offset_ms` | src/barrage.rs:1063 | اندازه‌گیری قبل از forced | ms |
| `offset_source` | src/barrage.rs:1064 | `forced` / `measured` / `reprobe` / `zeroed` | رشته |
| `counts` | src/barrage.rs:399-406 | تعداد هر کلاس | نقشه |
| `count_13021` و `first_13021_ms` و `last_13021_ms` | src/barrage.rs:488-490 | ردیف‌های کلاس 13021 به ترتیب index | ms پاسخ |
| `alpn` | src/barrage.rs:1337 | رشتهٔ پروتکل مذاکره‌شده | `h2` در گزارش واقعی، `http/1.1` در آزمون HTTP ساده |
| `engine_build` | src/barrage.rs:518 | `ENGINE_BUILD` از build.rs | sha |
| `closes` | src/barrage.rs:1787 | تعداد retire که اتصال را کنار گذاشت | شمارش |
| `clock_warning` | src/barrage.rs:517 | هشدار دروازهٔ ساعت، اگر باشد | JSON |
| کلاس `transport` | src/barrage.rs:926 | شکست نوشتن یا خواندن | همراه شیء `transport` از `TransportFault` |
| کلاس `post-sit` | src/barrage.rs:392-396 | 7002/7005 بعد از وجود یک ok، در گزارش بازنویسی می‌شود | توقف زنده ممکن است `post-sit` باشد [تأییدشده: src/barrage.rs:897-898] |

## تفاوت بیلد در همین فیلدها

| موضوع | `a1f5cd1` (باینری آزمون و HEAD) | درخت کاری (ذخیره‌نشده) | `-11` برابر `3cb91e4` (منبع در git نیست) |
|---|---|---|---|
| `--rank-after-ms` | help آن را ندارد | پیش‌فرض ۳۰۰۰۰، src/main.rs:293-296 | help آن را دارد |
| `oms_create_us` روی sit | در diff به‌صورت اضافه‌شده دیده می‌شود | هست | رشتهٔ باینری `oms_create_us` را دارد |
| `sent_ms` / `response_ms` | `conn.rs` نسبت به HEAD فرق ندارد | همان | رشته‌های `sent_ms` و `response_ms` و یادداشت t_open را دارد. منطق خط‌به‌خط این commit در دسترس نیست |
| `late_ms` و `conn_fallback` و `intended_conn_id` و `max_send_late_us` | در هیچ‌کدام از رشته‌های باینری پیدا نشد | نیست | نیست |
