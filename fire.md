```log
{"measured_at_local_ms": 1794718607865, "measured_at": "2026-11-15T08:26:47.865+03:30", "offset_ms": -7.8067, "bound_ms": 3.4925, "n": 400, "rtt_min_ms": 6.933, "tcp_rtt_ms": null, "per_account": {"A1": {"offset_ms": -7.797, "bound_ms": 3.4665, "rtt_min_ms": 6.933, "kept": 20, "n": 200}, "A5": {"offset_ms": -7.8165, "bound_ms": 3.4925, "rtt_min_ms": 6.985, "kept": 20, "n": 200}}, "spread_ms": 0.0195, "back_true_ref_ms": 7.12, "method": "server-time", "ok": false, "reason": "fewer than 3 accounts answered", "event": "measure"}
{"measured_at_local_ms": 1794718919515, "measured_at": "2026-11-15T08:31:59.515+03:30", "offset_ms": -7.9473, "bound_ms": 3.565, "n": 400, "rtt_min_ms": 7.023, "tcp_rtt_ms": 194.567, "per_account": {"A1": {"offset_ms": -8.023, "bound_ms": 3.565, "rtt_min_ms": 7.13, "kept": 20, "n": 200}, "A5": {"offset_ms": -7.8715, "bound_ms": 3.5115, "rtt_min_ms": 7.023, "kept": 20, "n": 200}}, "spread_ms": 0.1515, "back_true_ref_ms": 7.12, "method": "server-time", "ok": false, "reason": "fewer than 3 accounts answered", "event": "measure"}
{"measured_at_local_ms": 1794718970424, "measured_at": "2026-11-15T08:32:50.424+03:30", "offset_ms": -7.9255, "bound_ms": 3.5355, "n": 400, "rtt_min_ms": 7.063, "tcp_rtt_ms": 194.567, "per_account": {"A1": {"offset_ms": -8.0305, "bound_ms": 3.5315, "rtt_min_ms": 7.063, "kept": 20, "n": 200}, "A5": {"offset_ms": -7.8205, "bound_ms": 3.5355, "rtt_min_ms": 7.071, "kept": 20, "n": 200}}, "spread_ms": 0.21, "back_true_ref_ms": 7.12, "method": "server-time", "ok": false, "reason": "fewer than 3 accounts answered", "event": "measure"}
{"measured_at_local_ms": 1794719085578, "measured_at": "2026-11-15T08:34:45.578+03:30", "offset_ms": -7.8195, "bound_ms": 3.4685, "n": 400, "rtt_min_ms": 6.873, "tcp_rtt_ms": null, "per_account": {"A1": {"offset_ms": -7.936, "bound_ms": 3.4365, "rtt_min_ms": 6.873, "kept": 20, "n": 200}, "A5": {"offset_ms": -7.703, "bound_ms": 3.4685, "rtt_min_ms": 6.937, "kept": 20, "n": 200}}, "spread_ms": 0.233, "back_true_ref_ms": 7.12, "method": "server-time", "ok": false, "reason": "fewer than 3 accounts answered", "event": "measure"}
{"measured_at_local_ms": 1794719114884, "measured_at": "2026-11-15T08:35:14.884+03:30", "offset_ms": -7.876, "bound_ms": 3.6115, "n": 200, "rtt_min_ms": 7.223, "tcp_rtt_ms": null, "per_account": {"A1": {"offset_ms": -7.876, "bound_ms": 3.6115, "rtt_min_ms": 7.223, "kept": 20, "n": 200}}, "spread_ms": 0.0, "back_true_ref_ms": 7.12, "method": "server-time", "ok": false, "reason": "fewer than 3 accounts answered", "event": "measure"}
{"measured_at_local_ms": 1794719176564, "measured_at": "2026-11-15T08:36:16.564+03:30", "offset_ms": -8.4793, "bound_ms": 2.8725, "n": 400, "rtt_min_ms": 5.488, "tcp_rtt_ms": 168.143, "per_account": {"A1": {"offset_ms": -8.467, "bound_ms": 2.744, "rtt_min_ms": 5.488, "kept": 20, "n": 200}, "A5": {"offset_ms": -8.4915, "bound_ms": 2.8725, "rtt_min_ms": 5.745, "kept": 20, "n": 200}}, "spread_ms": 0.0245, "back_true_ref_ms": 7.12, "method": "server-time", "ok": false, "reason": "fewer than 3 accounts answered", "event": "measure"}

```

root@dedicated202629351:~/sarkhati-final-chanse# chronyc tracking | egrep 'System time|Last offset|RMS offset|Leap status'
chronyc sources
System time     : 0.000005082 seconds fast of NTP time
Last offset     : +0.000003667 seconds
RMS offset      : 0.000012803 seconds
Leap status     : Normal
MS Name/IP address         Stratum Poll Reach LastRx Last sample               
===============================================================================
^- 85.15.1.26                    3   6   377    57  -3249us[-3245us] +/-  101ms
^* 82.99.218.30                  3   6   377    54    +17us[  +20us] +/-   40ms
^? 62.60.129.188                 4   6   377    31  +6004us[+6004us] +/-   42ms
^? 194.225.150.25                2   9   377   379    +11ms[  +11ms] +/-   86ms
^? 194.146.239.1                 6  10   377    17   +127ms[ +127ms] +/- 6298ms
root@dedicated202629351:~/sarkhati-final-chanse# scripts/fire-time.py live --order A8,A2,A1,A7,A3,A5,A6,A4 --first -22 --step 4
boundary (broker clock)  from OMS create times: a shot sent at -140.5 = 08:44:59.8595 should be stamped +75 ms
                         11-08 -72.0 (n=1),  11-09 -78.6 (n=1),  11-10 -106.3 (n=2),  11-11 -72.4 (n=10),  11-14 -166.3 (n=8)
broker clock offset      not usable: A1 -8.47 (rtt_min 5.5), A5 -8.49 (rtt_min 5.7) — fewer than 3 accounts answered

NOT STARTED: fewer than 3 accounts answered
No usable oms-clock offset from this morning within 30 minutes (logs/oms-clock-2026-11-15.log).
The previous plan was not fired.
root@dedicated202629351:~/sarkhati-final-chanse# 


حدود ۰۸:۰۰ تا ۰۸:۲۰: لاگین

```
./target/release/sarkhati-fire-engine-11 login --accounts-dir /root/accts --env-file .env
```

باید `accounts=8 ok=8 failed=0` بدهد.
ساعت ۰۸:۳۰ تا ۰۸:۳۱: پیش‌نمایش

```
scripts/fire-time.py live --order A8,A2,A1,A7,A3,A5,A6,A4 --first -22 --step 4
```

چک کن:

* `broker clock offset` حدود `−9.6` (بین `−12` و `−7` طبیعی است) و سه حساب کمتر از ۲ ms اختلاف.
* `ladder zero -140.5`.
* `key (ours)` از `59.8471` تا `59.8751` (چند ms جابه‌جایی بسته به offset طبیعی است).
* `change` نزدیک `0`.

اگر `|offset|` بیش از حدود ۱۵ ms بود، اختلاف حساب‌ها بیش از ۲ ms بود یا zero عدد دیگری بود، شلیک نکن و خروجی را بفرست.
ساعت ۰۸:۳۲: شلیک

```
scripts/fire-time.py live --fire --order A8,A2,A1,A7,A3,A5,A6,A4 --first -22 --step 4
```

بلافاصله بعد از آن: تأیید offset تازه

```
date +"%H:%M:%S"; ls -l --time-style=full-iso logs/oms-clock.json
```

زمان فایل باید حدود ۰۸:۳۲ باشد. اگر قدیمی‌تر بود، قبل از ۰۸:۴۱ دوباره `--fire` را اجرا کن.
بعد:

```
scripts/fire-tmux.sh attach
```

هر هشت حساب در انتظار باشند و دنبال خط `offset final=0` موتور بگرد.
از ۰۸:۴۱ تا ۰۸:۴۶: هیچ دستوری نزن.
بعد از ۰۸:۴۶:

```
scripts/oms-history.py pull && scripts/oms-history.py report
```

خروجی را بدون شناسهٔ سفارش و شناسهٔ ملی بفرست.
اگر `--fire` خطا داد:

```
scripts/fire-tmux.sh stop
scripts/fire-tmux.sh start
```

`fire-plan.conf` همان ردیف امروز را دارد (.167 تا .195)، پس بدون `--fire` هم شلیک می‌شود، فقط با offset امروز.


cd /root/sarkhati-final-chanse
./target/release/sarkhati-fire-engine-11 login --accounts-dir /root/accts --env-file .env
scripts/fire-tmux.sh check     # فقط جدول را نشان می‌دهد، چیزی اجرا نمی‌کند
scripts/fire-tmux.sh start     # حداقل ۳ دقیقه قبل از اولین زمان
scripts/fire-tmux.sh attach

