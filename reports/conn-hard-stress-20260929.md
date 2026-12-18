# تست سخت اتصال — موتور فعلی (Phase 1) — ۲۰۲۶-۰۹-۲۹

مسیر: `/root/sarkhati-fire-engine` روی AliMehdi (۱ هسته). سفارش زنده زده نشد. SSH نزدیم.

ساعت تهران حدود ۱۴:۰۳–۱۴:۱۲.

## حکم

| سوئیت | نتیجه |
|---|---|
| `tests/conn_harden.rs` (lab h2 واقعی) | **۴/۴ ok × ۳ اجرای پشت‌سرهم** (~۲۲s هر بار) |
| unit `rst_stream_does_not_retire_and_tcp_rst_takes_a_spare` (+ GOAWAY notice) | **ok** |
| `stress_1ms_transport_death_reconnects_and_keeps_rank` | **fail زمان‌بندی ۱ هسته**؛ منطق spare/rank سالم |
| `tests/warm_conn.rs` | ۱۲ fail — `mock_oms` گوش نمی‌دهد (محیط، نه منطق Phase 1) |

اتصالات در شرایط سخت lab (RST / TCP kill / GOAWAY / stall+budget) رفتار Phase 1 را نگه می‌دارند. flake قبلی GOAWAY بسته شد.

## سناریوهای lab (`conn_harden`)

| تست | فشار | انتظار | نتیجه |
|---|---|---|---|
| `rst_stream_does_not_retire_and_the_next_shot_is_sent` | RST نیم‌جریان روی همان سوکت | اتصال نمی‌میرد؛ شات بعدی می‌رود | ok |
| `dead_conns_are_replaced_from_spares_with_a_new_generation` | TCP drop روی چند اسلات | spare promote + `conn_gen`↑ | ok |
| `goaway_still_stops_and_the_slot_takes_a_spare` | GOAWAY `ENHANCE_YOUR_CALM` | `stop_reason` با پیشوند `goaway`؛ gen≥1 | ok ×۳ |
| `budget_and_stall_keep_shots_off_a_full_or_silent_conn` | پاسخ ۱s + budget/stall | شات‌ها از conn ساکت پرهیز می‌کنند؛ گرید نگه | ok |

دستور:

```bash
cargo test --offline --test conn_harden -- --nocapture
```

## فیکس GOAWAY (چرا قبلاً flake بود)

روی ۱ هسته، lab قبلی `abrupt_shutdown` + `send_reset` + drop فوری می‌زد؛ کلاینت اغلب `tcp_rst` / broken pipe می‌دید و `stop_reason` خالی می‌ماند (با اینکه spare/gen بالا می‌رفت).

| محل | تغییر |
|---|---|
| `tests/conn_harden.rs:154–163` | فقط `abrupt_shutdown`؛ poll تا ۵۰۰ms برای flush فریم GOAWAY؛ ۵۰ms خواب قبل از drop |
| `src/conn.rs` `goaway_error_code` | اول `err.is_go_away()`، نه فقط پیشوند Display |
| `src/barrage.rs:741–756` | stop از `goaway` یا `remembered_goaway` یا `fault.kind=="goaway"` + `h2_code` |
| unit همان فایل تست `apply_notice` | بعد از tcp_rst، Failed با goaway → `stop_reason="goaway 11"` |

## تنش ۱ms (اسکریپت‌شده، بدون سوکت)

```
RESILIENCE submitted=57 missed=103 attempts=0 reconnects_ok=0
live_conns=32 closes=21 rank_captured=true stop=""
```

- `rank_captured=true` و sit با rank بعد از deathها مانده.
- fail روی `submitted >= 80` — همان محدودیت ۱ هستهٔ `reports/heavy-local-20260929.md`.
- `attempts/reconnects_ok=0` طبیعی است: Phase 1 با spare promote کار می‌کند نه reconnect حین burst.

## خارج از محدودهٔ این تست

- `warm_conn` بدون باینری/سرویس `mock_oms` شنونده.
- سفارش زنده / `LIVE_CONFIRM` / پنجرهٔ صبح.
- تایمینگ ساب‌میلی‌ثانیه روی ۱ هسته (قابل اتکا نیست).

## جمع‌بندی موتور

RST جریان ≠ مرگ اتصال. TCP/GOAWAY/tls/peer → retire + spare + generation. GOAWAY غیرصفر → توقف با دلیل صادق. Budget/stall شات را روی conn مرده/ساکت نگه نمی‌دارد.
