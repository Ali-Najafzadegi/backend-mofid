# موتور شلیک

باینری هر روز: `target/release/sarkhati-fire-engine-12`

زمان شلیک هر اکانت در `fire-plan.conf` است و ساعت دیواری محلی است. `scripts/fire-tmux.sh` همین باینری را با `--offset-ms 0` اجرا می‌کند، پس offset یک بار در برنامه اعمال می‌شود و بار دوم داخل موتور اعمال نمی‌شود.

`.env` و `/root/accts` داخل این مخزن نیستند. روی همان سروری می‌مانند که موتور را اجرا می‌کند.

## اجرای صبح

از ریشهٔ پروژه:

```bash
./target/release/sarkhati-fire-engine-12 login --accounts-dir /root/accts --env-file .env
scripts/fire-tmux.sh stop
scripts/fire-host-prep.sh apply
scripts/fire-tmux.sh check
scripts/fire-tmux.sh start
scripts/fire-tmux.sh attach
```

`login` برای هر اکانتی که در `.env` شناسه دارد یک نشست در `/root/accts/<id>/` می‌نویسد. `check` فقط برنامه را نشان می‌دهد. `start` نشست tmux را باز می‌کند و `attach` به آن می‌رود.

بعد از شلیک:

```bash
scripts/fire-tmux.sh stop
scripts/fire-host-prep.sh restore
```

## offset

```bash
python3 scripts/oms-clock.py measure \
  --engine target/release/sarkhati-fire-engine-12 \
  --accounts-dir /root/accts \
  --accounts 3 --samples 200 --spacing-ms 50
```

`offset` یعنی ساعت OMS منهای ساعت محلی، به میلی‌ثانیه. عدد مثبت یعنی OMS از ساعت محلی جلوتر است. ساعت سیستم عوض نمی‌شود. بین ۰۸:۴۱ و ۰۸:۴۶ به وقت تهران این اندازه‌گیری اجرا نمی‌شود.

اگر `--engine` داده نشود، اسکریپت به‌جای موتور ۱۲ سراغ `target/release/sarkhati-fire-engine-11` می‌رود. برای نوشتن نتیجه در `logs/oms-clock.json` پرچم `--write` را اضافه کن. بعد از شلیک:

```bash
python3 scripts/oms-clock.py verify
```
