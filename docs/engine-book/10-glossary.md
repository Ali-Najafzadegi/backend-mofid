# واژه‌ها

| اصطلاح | معنی در این درخت |
|---|---|
| barrage | مسیر پیش‌فرض `fire`: استخر گرم و شبکهٔ زمانی. `WINDOW_OFFSETS_MS` اینجا استفاده نمی‌شود [تأییدشده: src/barrage.rs:4] |
| legacy-fire | راه curl و W1/W2/W3 |
| W1 W2 W3 | جابه‌جایی ۰ و ۳۵۰ و ۷۰۰ میلی‌ثانیه [تأییدشده: src/policy.rs:5-8] |
| gate | `--gate`، پیش‌فرض `08:45:00`. صفر محور adaptive |
| burst_start / burst_end | اول و آخر پنجره، ساعت تهران، تبدیل به ms یونیکس بدون offset |
| spacing | `--spacing-ms`. تولید ۳۴۰ |
| probe | در adaptive: شلیک قبل از کلید. در `fire-time.py`: شلیکی که شروع را نسبت به مرز می‌چیند. موتور بدون adaptive این اسم را نمی‌نویسد |
| probe1 / probe2 | برچسب داشبورد، نه فیلد موتور. در مدل calibrated، `w_probe1` پاسخ زودتر و `w_probe2` دیرتر است [تأییدشده: src/adapt.rs:481] |
| key | `--key-index`. پیش‌فرض موتور: آخرین اندیس. پیش‌فرض `fire-time.py`: شلیک شماره ۳ |
| safety | اندیس‌های بعد از کلید. active فقط اگر به کلید جدید نزدیک‌تر از ۳۴۰ms شوند جابه‌جا می‌شوند |
| sit | `outcome=sit` وقتی حداقل یک کلاس `ok` باشد. همچنین دلیل توقف `sits` وقتی تعداد ok به `n_orders` برسد |
| ok | `isSuccessful==true` و HTTP 2xx. تعریف مثبت است |
| t_open | اولین شلیک با کلاس `ok` و `sent_ms`. بدون ok مقدار تهی است [تأییدشده: src/barrage.rs:409] |
| partition | در این درخت به‌عنوان اصطلاح شلیک پیدا نشد. [نامعلوم] اگر منظور تقسیم موجودی است، نام کد `plan_equal_orders` است |
| offset | میلی‌ثانیه‌ای که `server_now_ms` به دیوار اضافه می‌کند. forced از CLI یا `SARKHATI_OFFSET_MS` |
| raw_offset_ms | اندازه‌گیری، حتی وقتی نهایی ۰ است |
| sent_ms | مُهر بعد از قبول نوشتن توسط هسته/flush، روی ساعت سرور |
| sent_local_ms | همان منهای trunc(offset) |
| response_ms | مُهر بعد از بدنهٔ کامل |
| flush_lag | `sent_ms - scheduled_ms` |
| handoff_us | مدت برگشت از تحویل به خط اتصال. با `send_return_us` یکی است |
| inflight | submit شده و تا پایان drain ۳ثانیه‌ای جواب کامل نشده |
| missed | زمان‌بند دیرتر از ۱ms بیدار شده یا موعد گذشته بوده؛ ارسال نشده |
| saturated | بودجهٔ جریان همزمان پر بوده |
| conn_gen | نسل سوکت آن اسلات |
| spare | اتصال یدکی که handshake را تمام کرده |
| stall | `--stall-ms` (پیش‌فرض ۱۵۰): خطی که جواب معوق دارد برای شلیک جدید رد می‌شود |
| DRAIN | ۳ ثانیه انتظار برای جواب‌های در پرواز بعد از آخرین submit |
| LATE_LIMIT | ۱ms |
| shadow | fit و لاگ، بدون جابه‌جایی موعد |
| active | جابه‌جایی فقط کلید (و شاید safety) |
| s* | حل `s + w(s) = target`. target پیش‌فرض `T_OPEN_MS + AIM_MS` برابر ۷۰+۱۰ [تأییدشده: src/adapt.rs:26-54] |
| w(t) | برآورد انتظار سرور: `d - 14` که `d = response_ms - sent_ms` [تأییدشده: src/adapt.rs:25، src/adapt.rs:90] |
| rank_early | رتبهٔ خواندن اول، قبل از خواندن دیررس. درخت کاری |
| rank_captured | برای هر sit یا عدد رتبه هست یا reason |
| forced | `--offset-ms` یا env. در تولید همیشه ۰ |
| ALPN | `h2` در گزارش واقعی این میزبان؛ `http/1.1` اگر URL برابر `http://` باشد |
| sync | بازنویسی `.env` حساب‌ها. باینری `sarkhati-fire-engine-sync` |
| sensor | `gate-sensor.py`: شمارندهٔ هسته و GET فقط-خواندنی. POST سفارش نمی‌زند |
