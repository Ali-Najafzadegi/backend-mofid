# OMS-radar estimator

Offline helpers that turn reject round-trips into a broker-clock send time.
Times are milliseconds relative to 08:45:00. `k` is the extra wait per
millisecond of send. The module is pure Python (`statistics` only) and does
no I/O.

| Function | Result |
| --- | --- |
| `wave_level(shots)` | `(W, s_wave)` of the latest send cluster with at least two rejects. Clusters split on a gap above 180 ms. `W = median(rt_ms - 9)`. |
| `predict_W(s, W, s_wave, k)` | `W + k * (s - s_wave)` |
| `solve_release(W, s_wave, k, T=80)` | `s*` with `s + predict_W(s) = T` |
| `silence_bound(p, t_now, k, T=80, lag=9)` | `(W_lb, s_cap)`, a lower bound on wait and a loose upper bound on `s*` |
| `doppler_k(stamp_pairs)` | `median(Δstamp / Δsend) - 1` over pairs with `\|Δsend\| > 40`, clipped to `[0, 2]` |
| `fit_k(history_slopes, default=0.27)` | median prior slope, clipped to `[0.15, 2]` |
| `release_decision(...)` | `(s_release, reason)`. Stays on `plan_s` unless `W_lb >= 150` and `s_cap < plan_s`. Then aims at `min(s_pt, s_cap)`, never later than `plan_s`, and never more than 80 ms earlier. |

`release_decision` reasons are `hold_plan`, `pull`, and `pull_capped`.

## Safety

This library does not open sockets, read credentials, or talk to a broker
or exchange. It does not place, amend, or cancel orders. Callers pass
numbers they already have. Do not import it into the live fire path.
