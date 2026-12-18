# oms-clock

Offset between the OMS clock (the one that stamps `createDateTime`) and this
server’s local clock. Applied **once**, only in the fire plan; the engine keeps
`--offset-ms 0`. The system clock and chrony are never changed.

```
offset = OMS − local   (ms)
per request:  s − t1  ≤  offset  ≤  s − t0
estimate:     offset ≈ s − (t0+t1)/2   on the lowest-RTT samples
```

`create − sent` is **not** the offset (broker queue dominates; often 90–130 ms
while offset is a few ms).

## Commands

| Command | Role |
|---------|------|
| `scripts/oms-clock.py analyze` | Stage 1 offline from `logs/oms-history-*.jsonl` + `reports/` |
| `scripts/oms-clock.py measure [--write]` | Stage 2 read-only server-time → `logs/oms-clock.json` |
| `scripts/oms-clock.py measure --send-probe-order A<n>` | Stage 3 (gated; needs typed `YES`; off-hours only). **Not run until asked.** |
| `scripts/oms-clock.py verify [date]` | Stage 5: today’s `back_true` vs reference |
| `scripts/fire-time.py live --fire` | Calls `oms-clock measure`, lays the ladder with that offset |
| `scripts/test_oms_clock.py` | Mock tests (no broker) |

Hard windows: no install/restart/binary change 07:30–08:50; no extra broker
traffic 08:41–08:46 (`measure` refuses that window unless forced).

## Stage 1 — offline (data on disk)

### (الف) Rejected 11000 near the gate

`back_raw = answer_local − create`, `back_true = back_raw + raw_offset_ms` (that day’s engine report).

| day | n | back_raw med | IQR | offset_day | back_true |
|-----|---|--------------|-----|------------|-----------|
| 2026-10-21 | 1 | 16.70 | 0.00 | −8.80 | 7.89 |
| 2026-10-24 | 3 | 11.21 | 2.97 | −5.41 | 5.80 |
| 2026-10-25 | 1 | 7.94 | 0.00 | −4.30 | 3.64 |
| 2026-10-26 | 2 | 26.51 | 15.16 | −7.38 | 19.13 |
| 2026-10-27 | 2 | 18.56 | 5.61 | −11.44 | 7.12 |
| 2026-10-28 | 3 | 35.43 | 8.17 | −22.22 | 13.21 |
| 2026-10-31 | 2 | 21.74 | 3.52 | −15.14 | 6.60 |
| 2026-11-01 | 3 | 6.92 | 0.47 | −2.26 | 4.66 |
| 2026-11-02 | 3 | 14.56 | 5.18 | −6.15 | 8.41 |
| 2026-11-03 | 3 | 10.55 | 1.20 | −5.94 | 4.61 |
| 2026-11-04 | 2 | 20.40 | 13.76 | −8.63 | 11.77 |
| 2026-11-07 | 3 | 11.55 | 6.51 | −6.24 | 5.31 |
| 2026-11-08 | 2 | −3.52 | 4.82 | +11.04 | 7.53 |
| 2026-11-09 | 2 | 1.60 | 6.51 | +5.20 | 6.80 |
| 2026-11-10 | 6 | 4.54 | 2.40 | +2.69 | 7.23 |
| 2026-11-11 | 27 | 11.54 | 3.13 | −5.06 | 6.48 |
| 2026-11-14 | 20 | 13.94 | 1.59 | −6.21 | 7.73 |

- Day medians of `back_true`: **median 7.12**, mean 7.88, min 3.64, max 19.13, spread 15.48 ms (n=17 days).
- Clean days (back_true in 5…10 ms): **n=11**, reference **`back_true_ref = 7.12 ms`**.
- Recent dense days (11-10 … 11-14): back_true ≈ **6.5…7.7 ms**.

**Are OMS and server-time the same clock?** **Yes, to within about 1 ms on clean fire days.** Stable `back_true ≈ 7.1 ms` means the one-way return delay from OMS stamp to our answer is constant once the day’s `raw_offset` (server-time − local) is added back — so the stamp clock and server-time share a timeline. Thin days with n≤2 and large IQR (e.g. 10-26, 10-28) inflate the spread; they do not overturn the recent cluster.

Achieved practical accuracy for planning: **~1 ms** day-to-day on dense mornings; hard bound from measure is half the best RTT (typically ~4–6 ms round trip → bound ~2–3 ms).

### (ب) By OMS partition (pod)

| partition | n | median back_true | mean |
|-----------|---|------------------|------|
| 0 | 60 | 6.95 | 8.45 |
| 1 | 8 | 8.17 | 7.88 |
| 2 | 15 | 7.17 | 7.72 |
| 4 | 2 | 5.97 | 5.97 |

Spread of partition medians: **2.21 ms**. No large pod skew beyond sample noise (p4 only n=2).

### (پ) createDateTime on the POST reject body?

**No.** Of 85 joined rejected shots, **0** had `createDateTime` on the fire-report POST shot row (11000 and sits alike for the POST path). Accepted sits get it from GET `/core/api/order`. Rejects get it from the order-history report (`oms-history`).

### (ت) Off-hours rejects (8702) in history?

**Yes.** 193 history rows with `createDateTime`, including **2026-11-10 ~17:54–17:55** (40 rows). 40 joinable with local answer times in reports; their back_true median ≈ 11.9 ms (different path/load than the gate). So a Stage 3 probe is **feasible via history after a reject**, not via the POST body alone.

## Stage 2–5 behaviour

- **measure**: 200 samples × 3 accounts sequential (50 ms spacing), keep lowest 10% RTT, median offset, `bound = rtt_min/2`, plus kernel `tcp_rtt`. Writes `logs/oms-clock.json` and appends `logs/oms-clock-YYYY-MM-DD.log`. `ok=false` if account spread >1 ms, bound >4 ms, fewer than 3 accounts, or absurd |offset|.
- **fire-time live**: calls measure; applies offset in start times; engine `--offset-ms 0`. If `ok=false`, uses last ok morning row ≤30 min old; else **stops** (does not fire the previous plan). If `--fire` starts >5 min early, remasures at **T−180 s** and rewrites the plan if Δ>0.5 ms **before** engines start. Stamps `logs/plan-offset.json`; `fire-tmux` merges `plan_offset_ms` / `plan_offset_measured_at` into each account report.
- **clock-check** rule 4: `|offset| ≤ 15 ms` and drift vs morning prior oms-clock ≤ 2 ms.
- **verify**: compares today’s `back_true` to `back_true_ref`; warns if |Δ|>1.5 ms; prints engine raw vs plan offset.

## Stage 3 (not executed)

Gated by `--send-probe-order`, off-hours only (outside 08:30–12:35 Tehran), typed `YES`. Send path is intentionally not armed until you ask: Stage 1 showed the POST reply lacks `createDateTime`, so a real probe must pull history after one reject.

## What was **not** proven

- Live Stage 2 bound/spread on this host in this session (measure not run in the fire window; run when you want a fresh `oms-clock.json`).
- Stage 3 OMS-stamp calibration vs server-time (not executed).
- That every OMS pod shares a clock tighter than ~2 ms (partition sample uneven).
- That afternoon 8702 back_true equals morning gate back_true (medians differ).
- Absolute chrony↔OMS coupling beyond the server-time bridge.

## Tests

```
python3 scripts/test_oms_clock.py
```

Covers: mock offsets (+40, −6.2, +11 with asymmetry), single-apply (E7-style), five `ok=false` modes and no stale-plan fire, probe refused in hours and without `YES`.
