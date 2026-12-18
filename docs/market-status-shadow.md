# market-status-shadow

سایهٔ فقط‌خواندنی برای ثبت لحظهٔ عوض شدن وضعیت بازار دور ۰۸:۴۵. **سفارش نمی‌فرستد.**

## میزبان

روی **Ali** اجرا شود، نه روی سرور شلیک (`94.182.91.168`). اسکریپت بدون `--allow-on-fire-host` روی میزبان شلیک امتناع می‌کند.

قبل از ۰۸:۴۰ تهران شروع شود؛ تا ۰۸:۴۴:۵۸ بی‌صدا می‌ماند؛ فقط در `[08:44:58, 08:45:02)` حداکثر ۲۰ درخواست/ثانیه.

## مسیرها

| نقش | روش | مسیر |
|-----|------|------|
| وضعیت بازار | GET | `/market-data/api/v1/market-status/latest` |
| وضعیت گروه/نماد (`stateCode`) | POST GraphQL (نه سفارش) | `/symbols/api/marketdata` با `{ symbolIsin, stateCode }` برای `IRO5MYKT0001` |

نمونهٔ آزمایشی غیربازار (۱۴ نوامبر): `phase.equity=closed`، `stateCode=A` برای مایکت؛ هدر `Date` برمی‌گردد.

## فرمان

```bash
# یک بار، فقط خارج از ۰۸:۳۰–۱۲:۳۵
python3 scripts/market-status-shadow.py probe --account A9

# صبح، روی Ali، قبل از ۰۸:۴۰ (نشست A9 یا A10 لازم است)
python3 scripts/market-status-shadow.py record --account A9
# خروجی: logs/market-status-shadow-YYYY-MM-DD.jsonl
```

هر خط نمونه: `send_ns`, `recv_ns`, `status`, `date`, فیلدهای وضعیت. بدون توکن/کوکی.
