# Stage 2 — response capture on a new recording build

Status: PROPOSAL ONLY. Do not apply this patch. Do not rebuild. Do not run.

This needs explicit USER approval, a **new** recording-engine binary (not
`sarkhati-fire-engine-11`, `-12`, or `-13`), and a run **outside the pre-open
window**. Pre-open here means Asia/Tehran 07:30–08:50 (no binary change; see
`docs/oms-clock.md` lines 27–28) and any real fire. Do not start this binary
in that window. Do not point it at a live open.

## What is dropped today

`RawResp` keeps every response header:

- `src/conn.rs:64-68` — `status`, `headers`, `body`, `connection_close`
- `src/conn.rs:92-98` — `RawResp::header` (case-insensitive)
- H2 copy: `src/conn.rs:2401-2418` (`header_pairs` at 2402, stored at 2414-2417)
- H1 copy: `src/conn.rs:2918-2929` then `RawResp` at `2945-2950`
- Secret headers are redacted only in `Debug`: `src/conn.rs:220-224`

`OrderNotice::Finished` has no header fields (`src/conn.rs:672-678`).
`forward_order` therefore drops them. Verified drop site `src/conn.rs:2258-2265`:

```2258:2265:src/conn.rs
        Ok(Ok(resp)) => {
            let _ = notice.send(OrderNotice::Finished {
                shot,
                conn_id,
                status: resp.status,
                body: resp.body,
                response_ms: crate::clock::server_now_ms(offset_ms),
            });
```

`resp.headers` is not moved into the notice. The live consumer
(`src/barrage.rs:1176-1184`) matches the same five fields and calls
`parse_order` (`src/barrage.rs:377-412`), which reads `isSuccessful` (line 389)
and `createDateTime` via `extract_server_create_datetime` (line 411) and does
not read `consumerIndex` or `partition`.

## Where the body is parsed

`src/oms.rs:81-124` `SubmitResult::from_http`:

- `src/oms.rs:97` — `isSuccessful` (bool, and HTTP ok)
- `src/oms.rs:99-105` — `omsError`, else `message`, else `code`

Not read there: `consumerIndex`, `partition`, `createDateTime`.
`omsError` may be a string or an object (`src/barrage.rs:319-336` flattens
`code` + `message`). The capture stores one string: the string itself, or
`code` when `omsError` is an object. Do not store the raw body.

## Patch proposal (not applied)

New binary only. Leave `-11`/`-12`/`-13` byte-identical.

1. `src/conn.rs` `OrderNotice::Finished` (`672-678`): add
   `hdr_date: Option<String>`, `hdr_envoy_upstream_service_time: Option<String>`.
2. `src/conn.rs:2259-2265`: before send, copy only
   `resp.header("date")` and `resp.header("x-envoy-upstream-service-time")`.
   Copy nothing else. `is_secret_header` (`220-224`) stays in force: never
   log `authorization`, `cookie`, `set-cookie`.
3. `src/oms.rs` next to `from_http` (`95-108`): a pure extractor returning
   `consumerIndex`, `partition`, `createDateTime`, `isSuccessful`, `omsError`.
   Do not change `classify_message` or `ok_flag`.
4. New-build log writer (called from the `Finished` arm, barrage `1176-1184`
   in that build only): append one JSON object per finished order response.
   Do not log order id, customer isin, token, or any other header.

H1 lowercases header names (`conn.rs:2919`); H2 keeps wire case (`2521-2529`).
Lookup stays case-insensitive via `RawResp::header`.

## Log schema

Append-only JSONL: `logs/oms-resp-capture-YYYY-MM-DD.jsonl` (UTC date).
One line per finished order response. No order id.

| field | type | source |
|---|---|---|
| `ts_local_ms` | number | host unix ms at write |
| `shot` | number | `OrderNotice` shot index |
| `conn_id` | number | connection slot |
| `http_status` | number | `resp.status` |
| `sent_ms` | number or null | matching `Flushed.sent_ms` |
| `response_ms` | number | `Finished.response_ms` |
| `hdr_date` | string or null | HTTP `date` raw |
| `hdr_envoy_upstream_service_time_ms` | number or null | header parsed as ms |
| `consumer_index` | number or null | body `consumerIndex` |
| `partition` | number or null | body `partition` |
| `create_datetime` | string or null | body `createDateTime` |
| `is_successful` | bool or null | body `isSuccessful` |
| `oms_error` | string or null | body `omsError` flattened |
| `rtt_min_ms` | number | anchor `rtt_min_ms` used for the pass test |

## Pass test

Quiet shot: exactly one order in flight, off-hours, this binary only, USER
already approved the shot. Define

```
queue_residence_ms = (response_local_ms - sent_local_ms) - rtt_min_ms
```

`response_local_ms` / `sent_local_ms` are the host stamps around that shot
(not the OMS `response_ms` clock). `rtt_min_ms` is the anchor minimum RTT.

PASS iff the envoy header is present, parses as a number, and

```
abs(hdr_envoy_upstream_service_time_ms - queue_residence_ms) <= 5
```

FAIL if the header is missing, non-numeric, or the absolute delta is > 5 ms.
A missing body field does not by itself fail this envoy check; it fails a
separate completeness check (all five body fields present on that line).

Do not run this test inside 07:30–08:50 Tehran and do not run it during a real fire.
