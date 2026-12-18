# Stage 3 — partition-head visibility (non-FIFO probe)

Status: PROPOSAL ONLY. Do not run. Do not send. Do not open a broker connection
from this task.

This is a **read** (no extra order). It still contacts the broker, so it needs
explicit USER approval, must run **outside Asia/Tehran 08:30–12:35**, and must
**never** run during a real fire (no attachment to `fire-tmux` or a production
open). If the USER has not already approved the single POST being observed,
this experiment does not run and does not place an order to create one.

The tree has no `InOmsQueue` name. `orderState` is stored opaquely
(`scripts/oms-history.py:111`). This test **defines** `orderState == 28` as
InOmsQueue. Open-order GET today is `ORDER_LIST_PATH = "/core/api/order"`
(`src/account.rs:12`), fetched at `src/account.rs:370-377` and
`src/fire.rs:974-996`. Row walk is `src/fire.rs:828-838` (array, `orders`, or
`items`). That path reads id and `createDateTime` only. `consumerIndex` /
`partition` are read on the **history** report (`scripts/oms-history.py:114-115`),
which is a different call and is not this probe. POST orders go to
`/core/api/v2/order` (`src/conn.rs:226-233`), not to the GET path.

## Question

While one order POST is in flight (answer not back), does `GET /core/api/order`
for that account already show that order at the partition head with state 28
and a live `consumerIndex`? If the row appears only after the POST returns,
the open-order list is a post-accept view, not a live queue head. That is the
kill.

## Timing

Use a second connection. Do not put the GET on the order stream.

1. `t_flush`: `OrderNotice::Flushed` (`src/conn.rs:667-670`). GET is not sent
   before flush.
2. Send **one** `GET /core/api/order` within 1 ms after `t_flush`.
3. `t_get_done`: GET response fully read. `t_post_done`: `Finished` for that POST.
4. The sample is scorable only when `t_get_done < t_post_done`. If the POST
   answer wins the race, mark `invalid` and do not score. Do not retry the GET
   on that shot.
5. GET timeout 80 ms. On timeout with the POST still outstanding: `invalid`.
6. Kill classifier only: if the in-flight GET completed first and the order was
   absent, **one** confirmatory `GET /core/api/order` may start after
   `t_post_done` (within 50 ms). Still a read. Still the same window rules.
   No third GET. No order.

Match the row in memory. The log stores `seen` and the fields below. It does
not store order id, customer isin, token, cookie, or `Authorization`.

## Fields

Per attempt, one JSONL line in `logs/oms-queue-head-YYYY-MM-DD.jsonl`:

| field | meaning |
|---|---|
| `t_flush_local_ms` | host ms at POST flush |
| `t_get_sent_local_ms` | host ms at GET send |
| `t_get_done_local_ms` | host ms at GET complete |
| `t_post_done_local_ms` | host ms at POST `Finished` |
| `get_before_post` | `t_get_done < t_post_done` |
| `seen_inflight` | row present on the in-flight GET |
| `order_state` | `orderState` integer, or null |
| `consumer_index` | `consumerIndex` number, or null |
| `partition` | `partition` number, or null |
| `create_datetime` | `createDateTime` string, or null |
| `log_tail_index` | that row's `consumerIndex` (the log tail assigned at enqueue) |
| `last_processed_index` | max `consumerIndex` on the same GET whose `orderState` is not 28; else the previous line's watermark for this `partition` |
| `service_rate_per_ms` | orders per ms on this partition from a prior off-hours sample of Δindex / Δ`createDateTime`; null if no sample |
| `queue_depth_ms` | `(log_tail_index - last_processed_index) / service_rate_per_ms` when both indexes and the rate exist; else null |
| `seen_after` | confirmatory GET only; else null |
| `verdict` | `pass`, `fail`, `kill`, or `invalid` |

`consumerIndex` is **live** when it is a number and strictly greater than
`last_processed_index`. On the first sample for a partition, if no processed
row and no watermark exist, live means present and numeric; later samples
must advance past the watermark.

Do not invent `service_rate_per_ms`. Depth is reported, not the pass gate.

## Pass / fail / kill

Score only when `get_before_post` is true.

- **PASS:** `seen_inflight` and `order_state == 28` and `consumer_index` is live.
- **FAIL:** in-flight GET completed first, but the row is missing, or state is
  not 28, or `consumerIndex` is missing or not live. A FAIL does not become a
  kill unless the confirmatory GET then shows the row.
- **KILL:** not seen on the in-flight GET, and the confirmatory GET shows the
  row (any state). The order appeared only after the POST returned.
- **INVALID:** GET did not finish before the POST answer, or the GET timed out.
  Do not count invalid toward pass or kill.

One quiet account, one POST, off-hours. Stop after a single kill or a single
pass; do not loop into the cash session.

## Lightstreamer alternative (passive)

The repo has no Lightstreamer client. This is a design, not a wired call.

Subscribe to the account `order` push and record updates. Do not GET and do
not place an order. Capture `orderState`, `consumerIndex`, `partition`,
`createDateTime`, plus host ms of the push. PASS if a push with state 28 and
a live `consumerIndex` arrives after `t_flush` and before `t_post_done`.
KILL if the first push for that order arrives only after `t_post_done`.
INVALID if no push arrives before a 80 ms deadline and the POST is still out.

The stream still contacts the broker. Same USER approval, same ban on
08:30–12:35 Tehran, same ban on a real fire. Prefer this alternative when the
goal is to see state 28 without an extra HTTP read.
