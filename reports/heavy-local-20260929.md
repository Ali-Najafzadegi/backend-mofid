# تست سنگین محلی — AliMehdi ۲۰۲۶-۰۹-۲۹

مسیر: `/root/sarkhati-fire-engine` روی `AliMehdi` (`85.198.12.113`، **۱ هسته**). ساعت تهران حدود ۱۳:۳۸–۱۴:۰۰. سفارش زنده زده نشد. SSH نزدیم.

## خلاصه

| هدف | نتیجه |
|---|---|
| `cargo test --offline --lib` (کامل) | ۱۳۲ ok / **۷ fail** (~۱۷۸s) |
| `tests/conn_harden.rs` (جدا) | ۳ ok / **۱ fail** (GOAWAY) |
| `cargo test --offline --all-targets --no-fail-fast` | مخلوط؛ `conn_harden` این بار **۴/۴ ok**؛ بقیهٔ mock و زمان‌بندی fail |
| زمان‌بندی ۱ میلی‌ثانیه | روی ۱ هسته **قابل اتکا نیست** — missed/max_late بالا |

## lib — ۷ شکست

همه زمان‌بندی / گرید روی ۱ هسته:

1. `stress_1ms_create_datetime_second_boundary` — missed در STRESS4 (مثلاً missed=3…108)
2. `stress_1ms_scheduler_accuracy` — missed صدها (۵۱۷–۸۲۰)، max_late≈۹۶۰–۹۹۷µs
3. `stress_1ms_slow_jittery_sender` — missed ۱۵–۱۶۰
4. `stress_1ms_transport_death_reconnects_and_keeps_rank` — submitted=60 (زود قطع؛ روی ۱ هسته)
5. `grid_holds_at_one_five_and_three_hundred_fifty_ms`
6. `saturated_sender_is_not_queued_and_the_grid_holds` — missed≥1
7. `slow_sender_does_not_slip_the_grid` — missed=5

بدون این‌ها قبلاً ۱۲۷/۱۲۷ ok بود.

## conn_harden

- RST بدون بازنشستگی: ok  
- مرگ TCP + یدکی + نسل: ok  
- بودجه/stall: ok  
- GOAWAY: یک بار fail (`kind=tcp_rst` / broken pipe، `stop_reason=""`، ولی `closes=1` و `spare_promotions=1`)؛ در اجرای all-targets همان تست **ok** شد → flake روی ۱ هسته.

## all-targets — علت یک‌خطی

| بسته | پاس/فیل | علت |
|---|---|---|
| lib | ۱۳۳/۶ (این run) | زمان‌بندی ۱ هسته |
| bin smoke | ۱/۰ | — |
| auth_probe | ۴/۱ | `mock_oms did not become healthy` |
| barrage_fire | ۲/۲۵ | mock_oms بالا نمی‌آید (`tests/barrage_fire.rs:44`) |
| clock_golden | ۲۳/۰ | — |
| **conn_harden** | **۴/۰** | — |
| mock_oms_post | ۰/۱۰ | mock_oms healthy نشد |
| server_env | ۵/۰ (+۱ ignored) | — |
| transport_http | ۵/۰ | — |
| warm_conn | ۳/۱۲ | بیشتر وابسته به mock_oms / زمان لوپ‌بک |

`lab.mock_oms` روی این ماشین برای integration بالا نمی‌آید (همان مشکل قبلی collector/venv).

## جمع‌بندی

موتور فاز ۱ روی این درخت کامپایل و unit-test منطقی‌اش سبز است. تست سنگین زمان‌بندی و mock روی **۱ هسته + بدون mock_oms** قرمز است و برای آتش فردا ملاک نیست؛ آن‌ها باید روی ۴ هسته با mock درست زده شوند.
