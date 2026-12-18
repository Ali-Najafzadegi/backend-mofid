# draft-fire / موتور پیش‌نویس

موتور جدا برای ساخت پیش‌نویس و ارسال سفارش. موتور Rust (`src/`)، `fire-tmux.sh` و `fire-time.py` را صدا نمی‌زند و حساب‌های صبح را فرض نمی‌کند.

Separate Python motor. It does not import or start the Rust engine. An account is a name plus a `token_cache` path you choose.

## حساب خودتان / your own accounts

```bash
mkdir -p draft-accounts/lab
# فایل JSON با access_token تازه را خودتان این‌جا بگذارید.
# Put a fresh {"access_token": "..."} file here yourself.
cp scripts/draft-fire/config.example.toml draft-fire.toml
```

نمونه از مسیر `draft-accounts/lab/token-cache` استفاده می‌کند. توکن واقعی و مسیر `/root/accts` در نمونه نیست.

The example token path is `draft-accounts/lab/token-cache`. It is a placeholder, not a live session.

## ورود با کد ملی جدا
هر حساب کد ملی خودش را دارد و با حساب صبح یکی نیست.
کد و رمز را در draft-accounts/<name>/.env بنویسید.
کلیدها DRAFT_NATIONAL_ID و DRAFT_PASS هستند.
فرمان ورود ./scripts/draft-fire/draft-fire.sh login <name> است.
این فرمان نشست موتور صبح را نمی‌نویسد.
توکن در draft-accounts/<name>/token-cache ذخیره می‌شود.
مسیر حساب را به /root/accts لینک نکنید؛ لینک رد می‌شود.

## سه حالت ارسال / three send styles

| What you want | `mode` | `schedule` | When it fires |
|---|---|---|---|
| همهٔ پیش‌نویس‌های یک نماد با هم | `batchCreate` | `group` | یک `batchCreate` در `fire_at` همان گروه |
| پشت‌سرهم با فاصله | `sequential` | `group` یا `rapid` | `fire_at` گروه، بعد `spacing_ms` پس از هر پاسخ |
| هر پیش‌نویس ساعت خودش | `sequential` | `per_draft` | `fire_at` هر ردیف؛ `spacing_ms` نادیده گرفته می‌شود |

`batchCreate` فقط شناسه‌های همان گروه را می‌فرستد. پیش‌نویس گروه دیگر داخل بدنه نمی‌آید.

یک‌به‌یک `POST /core/api/v2/order` است، نه batch تک‌عضوی. بعد از `isSuccessful: true` همان پیش‌نویس حذف می‌شود. `validityType` ۵ و ۶ در ارسال رد می‌شود.

اسلات پایدار است. اگر `slot` ننویسید، هنگام خواندن فایل می‌شود `{group}:{index}`. جابه‌جایی ردیف‌ها آن شناسه را عوض می‌کند؛ برای پیش‌نویس مهم `slot` را خودتان بگذارید.

## ایمنی / safety

- `dry_run = true` پیش‌فرض است.
- ساختن پیش‌نویس بدون `--commit-create` هیچ POST نمی‌زند.
- حذف بدون `--commit-delete` هیچ DELETE نمی‌زند. حذف فقط شناسه‌ای است که برای همان اسلات ذخیره شده. `--ids` می‌تواند شناسه‌ای باشد که این ابزار نساخته. پاسخ غیر ۲xx ردیف نقشه را پاک نمی‌کند.
- سفارش زنده فقط وقتی هر چهار تا برقرار باشد: `--live` و `--confirm` و `dry_run = false` و `DRAFT_FIRE_LAB` دقیقاً `LAB-BATCH-1` یا `LAB-SEND-1`.
- `confirm = true` داخل فایل دروازه را باز نمی‌کند. `--force-live` وجود ندارد.
- `LAB-BATCH-1`: دقیقاً یک گروه، دقیقاً دو پیش‌نویسِ نقشه‌شده، هر دو `quantity = 1`.
- `LAB-SEND-1` روی میزبان کارگزار: دقیقاً یک پیش‌نویس، `quantity = 1`، `validityType = 0`. روی `127.0.0.1` همان شرط‌ها برای هر ردیف است تا آزمون rapid دوتایی (پاسخ دوم `13021`) ممکن باشد.
- اگر `fire_at` گذشته باشد خروج ۲ است و ارسالی انجام نمی‌شود. `--allow-past` همراه `--live` رد می‌شود.
- خروجی استاندارد فقط پیشوند شناسه است. `Authorization` و خود توکن چاپ نمی‌شود. فایل گزارش شناسهٔ کامل پیش‌نویس را نگه می‌دارد.

## فرمان‌ها / commands

```bash
python3 scripts/draft-fire/run.py -c draft-fire.toml create
python3 scripts/draft-fire/run.py -c draft-fire.toml create --commit-create
python3 scripts/draft-fire/run.py -c draft-fire.toml list --account lab
python3 scripts/draft-fire/run.py -c draft-fire.toml delete --slot stagger-a
python3 scripts/draft-fire/run.py -c draft-fire.toml delete --slot stagger-a --commit-delete
python3 scripts/draft-fire/run.py -c draft-fire.toml arm
python3 scripts/draft-fire/run.py -c draft-fire.toml arm --wait --now 08:45:00.000
python3 scripts/draft-fire/run.py -c draft-fire.toml send-batch
python3 scripts/draft-fire/run.py -c draft-fire.toml send-sequential
python3 scripts/draft-fire/run.py -c draft-fire.toml report --account lab
```

`arm --wait` سفارش POST نمی‌کند.

## گزارش / report

`reports/draft-fire/<YYYY-MM-DD>/<account>.json` با طرح `draft-fire/v2`.

شلیک خشک: `scheduled_ms` پر، و `sent_ms` / `response_ms` / `http_status` / `rank` خالی، `class = dry_run`.

`batchCreate`: `order_id` و `rank` خالی، شناسه‌های پذیرفته در `accepted_draft_ids`.

ارسال تکی: `order_id` همان `response.id` است و اگر جستجوی رتبه جواب بدهد `rank` پر می‌شود.

مرتب‌سازی: `sent_ms`، بعد `rank`، بعد `index`.

## آزمون ماک / mock test

`oms_mock.py` فقط روی `127.0.0.1` گوش می‌دهد و به میزبان کارگزار وصل نمی‌شود.

```bash
cd /tmp
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s /root/sarkhati-final-chanse/scripts/draft-fire/tests -v
```

ماک را تنها برای تمرین محلی اجرا کنید:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 scripts/draft-fire/oms_mock.py
# PORT <n>
# سپس host را http://127.0.0.1:<n> بگذارید
```

`MOCK_CYCLE=ok,13021` پاسخ دوم `v2/order` را رد می‌کند و آن پیش‌نویس را پاک نمی‌کند.
