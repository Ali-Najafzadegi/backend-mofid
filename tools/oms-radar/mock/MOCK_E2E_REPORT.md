# Mock OMS end-to-end regression

Loopback only. Engine binary `/tmp/oms-radar-mock/target/release/sarkhati-fire-engine`. Every `fire` was `fire --dry-run` against `http://127.0.0.1:<port>`. No `--confirm`. No `LIVE_*`. Token cache was the absent file `/tmp/oms-radar-mock/no-session.json` (loopback default token `lab`).

Engine runs: **851 bursts in 867.2 s**. Hung: 0. Signal crashes: 0. Nonzero exits: 0. Missed shots: 0.

## Commands

- `CARGO_TARGET_DIR=/tmp/oms-radar-mock/target nice -n 19 taskset -c 0,1 cargo test --offline -- --test-threads=2 --skip login_page_has_antiforgery_when_network_available --skip https_handshake_when_network_available --skip logs_and_reports_are_writable_and_disk_has_a_gigabyte`
- Integration binaries under `/tmp/oms-radar-mock/target/debug/deps/` (the `cargo test --tests` invocation compiled them, then stopped on the lib failure; they were executed directly with the same skips): `nice -n 19 taskset -c 0,1 <bin> --test-threads=2`
- Isolated timing recheck: `CARGO_TARGET_DIR=/tmp/oms-radar-mock/target taskset -c 2-7 cargo test --offline --lib <name> -- --test-threads=1`
- `CARGO_TARGET_DIR=/tmp/oms-radar-mock/target nice -n 19 taskset -c 0,1 cargo build --offline --release` (2m 37s, exit 0)
- `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp/oms-radar-mock/home nice -n 19 taskset -c 0,1 python3 -m pytest -p no:cacheprovider -q --tb=line tests/test_analyze.py tests/test_fire_time.py tests/test_mcp_logs_multileg.py` (cwd `/tmp/oms-radar-mock/pytest-cwd`)
- `python3 scripts/test_oms_clock.py ClusterTests DoubleApplyTests OkFalseTests`
- `python3 tools/oms-radar/test_estimator.py`
- `PYTHONDONTWRITEBYTECODE=1 taskset -c 0,1 python3 tools/oms-radar/mock/run_experiments.py`

The orchestrator was not niced, so child engines did not inherit niceness 19. Mock processes were `nice -n 19 taskset -c 0`. Each engine was `taskset -c 2` through `7`. Fire flags: `--dry-run --allow-late --offset-ms 0 --orders 8 --max-shots 4 --late-limit-ms 50 --rank-after-ms 0 --max-consecutive-unknown 0 --reserve-pct 0`, warm/ntp/ready 250/180/60, 8 NTP samples at 5 ms. `--orders 8` keeps an `ok` from stopping a 4-shot burst.

Stock mock (unmodified subprocess): `docs/engine-book/experiments/mock_oms.py`. Queue and connection-death: `tools/oms-radar/mock/queue_mock.py`.

## Table 1 — suites

| suite | passed | failed | not run | notes |
|---|---:|---:|---:|---|
| `cargo test --offline` lib, nice, CPUs 0,1 | 247 | 2 | 0 ignored | exit 101; cargo did not start integration tests |
| those 2 tests alone, CPUs 2–7, not niced, `--test-threads=1` | 2 | 0 | | both pass in isolation |
| integration binaries, nice, CPUs 0,1 | 54 | 49 | 1 ignored, 3 filtered | 48 fails are missing `lab.mock_oms`; 1 is the niced adaptive test, which passes unniced |
| pytest `test_analyze.py` + `test_fire_time.py` + `test_mcp_logs_multileg.py` | 44 | 19 | | 3.55 s after disabling the broken anyio plugin |
| `scripts/test_oms_clock.py` except `ProbeGateTests` | 6 | 0 | 2 | the 2 call `oms-clock.py measure` |
| `tools/oms-radar/test_estimator.py` | 10 | 0 | | includes the 2026-12-01 wave check |

### Cargo tests excluded on purpose

- `login_page_has_antiforgery_when_network_available` — GET `https://login.emofid.com/Login`.
- `https_handshake_when_network_available` — GET `https://example.com/`.
- `logs_and_reports_are_writable_and_disk_has_a_gigabyte` — writes `logs/.write-probe` and `reports/.write-probe`.
- `server_env::live_readonly_preflight` is `#[ignore]`. It was not run. No `--ignored`.

### Python tests not run

- `tests/test_fire_tmux_rerun.py` (11) and `tests/test_fire_tmux_layout.py` (7) execute `scripts/fire-tmux.sh`.
- `tests/test_oms_history.py` (14) executes `scripts/oms-history.py`.
- `tests/test_gate_sensor.py` (6) loads and calls `scripts/gate-sensor.py`.
- `ProbeGateTests` in `scripts/test_oms_clock.py` (2) runs `scripts/oms-clock.py measure --send-probe-order`.

The first pytest attempt died at collection: `ModuleNotFoundError: No module named '_pytest.scope'` from `anyio/pytest_plugin.py` on pytest 6.2.5. The numbers above are the rerun with `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`.

### Suite failures, verbatim

Lib, under nice and CPUs 0,1 (`/tmp/oms-radar-mock/cargo-test.log`):

```
test barrage::stress_1ms::stress_1ms_scheduler_under_cpu_load ... FAILED
STRESS_CPU calibrate cores=24 reserved=23 max_gap_us=623 isolates=true
STRESS_CPU cores=24 pin=off burners=23 missed=12067 submitted=933 max_late_us=997 p50=1 p99=976 handoff_max=998
STRESS_CPU cores=24 pin=23 burners=23 missed=11 submitted=12989 max_late_us=707 p50=0 p99=2 handoff_max=707
thread 'barrage::stress_1ms::stress_1ms_scheduler_under_cpu_load' panicked at src/stress_1ms.rs:922:9:
assertion `left == right` failed: pinned missed 11 max_late_us 707 p50 0 p99 2 handoff_max 707
  left: 11
 right: 0

test barrage::tests::slow_sender_does_not_slip_the_grid ... FAILED
thread 'barrage::tests::slow_sender_does_not_slip_the_grid' panicked at src/barrage.rs:3714:9:
assertion `left == right` failed: missed 3
  left: 3
 right: 0
```

Same two tests, alone, `taskset -c 2-7`, not niced, `--test-threads=1`: `test result: ok. 1 passed` each.

`adaptive_shadow::key_index_two_leaves_the_safety_shot_alone` under nice, CPUs 0,1:

```
miss index=0 branch=woke late_us=1751
miss index=1 branch=woke late_us=1771
miss index=2 branch=woke late_us=1768
miss index=3 branch=woke late_us=1761
assertion `left == right` failed
  left: 0
 right: 4
```

Late budget is 1000 µs. The scheduler woke ~1.7 ms late and dropped every shot. Same binary, `taskset -c 2-7`, not niced: `test result: ok. 1 passed`.

`lab.mock_oms` is not installed (`ModuleNotFoundError: No module named 'lab'`). Tests that spawn `python3 -m lab.mock_oms` then panic. Representative lines:

```
thread 'probe_one_way_against_mock_oms' panicked at tests/auth_probe.rs:134:13:
mock_oms did not become healthy at http://127.0.0.1:42817

thread 'burst_on_one_conn_counts_saturation' panicked at tests/warm_conn.rs:85:5:
mock_oms did not listen

thread 'unknown_streak_stops_at_the_limit' panicked at tests/barrage_fire.rs:44:31:
mock spawn: PoisonError { .. }
```

Counts: `barrage_fire` 2 passed / 25 failed, `mock_oms_post` 0/10, `warm_conn` 3/12, `auth_probe` 4 passed / 1 failed. The `PoisonError` rows are the flock/mutex poisoned by the first panic in that process, same missing module.

`clock_golden` 25, `conn_harden` 6, `offset_fix_cli` 4, `server_env` 4 passed / 1 ignored / 1 filtered, `shadow_grid` 2, `transport_http` 3 passed / 2 filtered. All passed.

Pytest (`--tb=line`):

```
FAILED tests/test_fire_time.py::test_live_prints_and_changes_nothing
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_live_write_puts_the_ladder_into_the_plan
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_live_follows_the_broker_clock
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_bad_measurements_leave_the_plan_alone
assert 'disagree' in 'boundary (broker clock)  rejected up to -80.0, accepted from -79.0  (2 days, 0 conflicts);  ladder zero -79.5 = 08:44...-clock offset from this morning within 30 minutes (logs/oms-clock-2026-11-14.log).\nThe previous plan was not fired.\n'
FAILED tests/test_fire_time.py::test_fire_writes_then_stops_the_old_session_then_starts
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_fire_with_a_bad_measurement_does_not_fire_the_old_plan
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_fire_does_not_start_over_running_engines
AssertionError: assert [] == ['stop']
FAILED tests/test_fire_time.py::test_fire_can_start_the_sensor
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_live_uses_create_times_when_there_are_any
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_target_create_moves_the_ladder
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_boundary_sends_ignores_the_create_times
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_live_warns_when_the_last_fire_day_has_no_create_times
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_scouts_leave_the_ladder_and_get_their_own_time
AssertionError: assert 1 == 0
FAILED tests/test_fire_time.py::test_production_plan_reads_as_legacy_and_rewrite_keeps_every_line
AssertionError: assert 'A1' == 'A9'
FAILED tests/test_mcp_logs_multileg.py::test_shared_index_stays_two_rows_and_sits_join_by_leg
FileNotFoundError: [Errno 2] No such file or directory: '/tmp/multi-symbol/review/cases/case-a.json'
FAILED tests/test_mcp_logs_multileg.py::test_summary_is_per_leg_including_a_dropped_leg
FileNotFoundError: [Errno 2] No such file or directory: '/tmp/multi-symbol/review/cases/case-d.json'
FAILED tests/test_mcp_logs_multileg.py::test_one_leg_report_is_one_summary_row
FileNotFoundError: [Errno 2] No such file or directory: '/tmp/multi-symbol/review/cases/case-f.json'
FAILED tests/test_mcp_logs_multileg.py::test_single_symbol_report_keeps_leg_null_and_old_columns
FileNotFoundError: [Errno 2] No such file or directory: '/tmp/multi-symbol/review/cases/case-g-13.json'
FAILED tests/test_mcp_logs_multileg.py::test_held_and_unknown_keys_do_not_break_readers
FileNotFoundError: [Errno 2] No such file or directory: '/tmp/multi-symbol/review/cases/case-a.json'
```

`test_analyze.py`: 6 passed. `test_fire_time.py`: 32 passed, 14 failed. `test_mcp_logs_multileg.py`: 1 passed, 5 failed. The `live`/`fire` failures are `fire-time.py` calling `{FIRE_ROOT}/scripts/oms-clock.py measure` inside the pytest temp root, which has no such script, so `main` returns 1. They did not execute the repo's `scripts/oms-clock.py`. `test_production_plan_reads_as_legacy_and_rewrite_keeps_every_line` read `fire-plan.conf` and expected the first account id `A9`; the file's first account is `A1`. The multi-leg tests copy fixtures from `/tmp/multi-symbol/review/cases/`, which is not on this machine.

## Table 2 — engine on the mock

Lateness is `late_us / 1000` (milliseconds). Spacing error is `(sent[i+1] - sent[i]) - spacing` for consecutive indices that were both sent. "class ok" is engine class versus the mock's logged kind. `429` matches `http_429`. `closed` matches `transport`. A `7002` body that the engine rewrote to `post-sit` counts as a mismatch in this column (see below).

| scenario | bursts | sched | sent | mock rx | missed | late p50 | late p99 | late max | space p50 | space p99 | space max-abs | rt p50 | class | hung | rc≠0 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| fast | 30 | 120 | 120 | 120 | 0 | 0.001 | 0.024 | 0.234 | 0 | 1 | 1 | 1 | 120/120 | 0 | 0 |
| split (hdr +50, body +150) | 24 | 96 | 96 | 96 | 0 | 0.001 | 0.013 | 0.020 | 0 | 1 | 1 | 152 | 96/96 | 0 | 0 |
| slowread | 16 | 64 | 64 | 64 | 0 | 0.001 | 0.017 | 0.033 | 0 | 1 | 1 | 1 | 64/64 | 0 | 0 |
| cycle 11000/ok/7002/429/13021 | 25 | 55 | 55 | 55 | 0 | 0.001 | 0.081 | 0.170 | 0 | 0.71 | 1 | 1 | 40/55 | 0 | 0 |
| interval 200 ms, rule 300 | 20 | 80 | 80 | 80 | 0 | 0.001 | 0.016 | 0.018 | 0 | 1 | 1 | 1 | 80/80 | 0 | 0 |
| gate opens between shot 2 and 3 | 24 | 96 | 96 | 96 | 0 | 0.001 | 0.019 | 0.144 | 0 | 1 | 1 | 1 | 96/96 | 0 | 0 |
| gate never opens | 20 | 80 | 80 | 80 | 0 | 0.001 | 0.006 | 0.011 | 0 | 1 | 1 | 1 | 80/80 | 0 | 0 |
| 6 accounts, stagger 40 ms, fast | 60 | 240 | 240 | 240 | 0 | 0.001 | 0.013 | 0.314 | 0 | 1 | 1 | 1 | 240/240 | 0 | 0 |
| 2 accounts, interval 300, stagger 40 | 16 | 64 | 64 | 64 | 0 | 0.001 | 0.086 | 0.189 | 0 | 1.53 | 2 | 1 | 64/64 | 0 | 0 |
| connection closed on POST | 16 | 48 | 48 | 48 | 0 | 0.001 | 0.002 | 0.002 | 0 | 0.69 | 1 | — | 48/48 | 0 | 0 |
| queue W(t), 6 accounts × 100 | 600 | 2400 | 2400 | 2400 | 0 | 0.000 | 0.010 | 0.279 | 0 | 1 | 1 | 607 | 2400/2400 | 0 | 0 |

Stop reasons: fast/split/slowread/interval/gate_mid/gate_never/multi/interval_cross/queue all `none` (ran the window; `--orders 8` so four `ok`s do not stop). Cycle: `post-sit` 15, `hard` 5, `http_429` 5. Connection death: `majority_dead` 16.

Confusion where it is not a single diagonal cell:

| scenario | mock kind | engine class | n |
|---|---|---|---:|
| cycle | 11000 | 11000 | 10 |
| cycle | ok | ok | 15 |
| cycle | 7002 | 7002 | 5 |
| cycle | 7002 | post-sit | 15 |
| cycle | 429 | http_429 | 5 |
| cycle | 13021 | 13021 | 5 |
| interval_200 | ok | ok | 20 |
| interval_200 | 13021 | 13021 | 60 |
| gate_mid | 11000 | 11000 | 48 |
| gate_mid | ok | ok | 48 |
| gate_never | 11000 | 11000 | 80 |
| interval_cross | ok | ok | 32 |
| interval_cross | 13021 | 13021 | 32 |
| conn_die | closed | transport | 48 |
| queue | 11000 | 11000 | 899 |
| queue | ok | ok | 1501 |

fast, split, slowread, multi_fast: every matched shot is `ok`/`ok`.

## Table 3 — tool versus queue-mock ground truth

100 waves, 6 accounts, stagger 20 ms, spacing 340 ms. Configured wait `W(s) = 150 + k·(s − (−900))` with `W(0) = 800`, so `k = 650/900 ≈ 0.722`. Jitter is gaussian σ = 19 ms. Reply lag is 9 ms and is not part of the stamp. True release `s*` solves `s + W(s) = 0` and is **−464.516 ms**. `solve_release` was called with `T=0`. `wave_level` saw only class `11000`. `k` is `doppler_k` on `(sent_gate_ms, create_gate_ms)` from the engine's `oms_create_datetime`. Denoise center is `wave_estimate` on the latest reject cluster (gap 40 ms). Gate edge is `gate_on_send_axis`.

All 2400 queue shots carried an engine stamp. `wave_level` skipped 0 waves. Gate location was `mixed` on all 100 waves.

| metric | n | signed p50 (ms) | abs p50 | abs p90 | abs max |
|---|---:|---:|---:|---:|---:|
| W_hat − W(s_wave) | 100 | +1.611 | 8.500 | 19.600 | 33.500 |
| s*_hat − s*_true | 100 | −1.021 | 4.721 | 11.216 | 19.403 |
| denoise center − median W | 100 | +1.611 | 8.500 | 19.600 | 33.500 |
| gate crossing − s*_true | 100 | −0.484 | 0.484 | 20.484 | 40.484 |
| k_hat − k_true | 100 | −0.001 | 0.007 | 0.015 | 0.030 |

Denoise matches `wave_level` because both report a median of the same reject cluster. The ~8 ms absolute-median W error is what σ = 19 ms leaves after a median of a handful of probes. The gate's p50 error is half a millisecond because the mixed wave straddles `s*` on a 20 ms stagger; the p90/max are one and two stagger steps when jitter flips a boundary shot.

## Bugs and anomalies

1. **`MOCK_MODE=slowread` does not slow a loopback order.** The 234-byte body arrives in the same `recv` as the headers, `read_body` already has `Content-Length` bytes, and the 2 ms-per-byte loop never runs. Mock log: `t_first_byte_ms == t_req_done_ms`, response 0–1 ms later, on all 64 orders (p50 delta 0, max 1). Engine rt p50 is 1 ms, the same as `fast`. Repro: `MOCK_MODE=slowread MOCK_LOG=/tmp/oms-radar-mock/mock/slowread-0.jsonl python3 docs/engine-book/experiments/mock_oms.py`, then one `fire --dry-run` from `run_experiments.py` (scenario `slowread`). The mode only bites if the body is still on the wire after the header read.

2. **A 7002 after any `ok` in the same burst is published as `post-sit`, not `7002`.** `finalize` in `src/barrage.rs` rewrites every `7002`/`7005` row when any row is `ok`. 15 of 20 mock `7002` answers came back as `post-sit`; the 5 that stayed `7002` were bursts whose first answer was already `7002` (`stop_reason=hard`). This matches the unit test `post_sit_reclassifies_when_any_ok_arrived`. It is not a mis-parse of the JSON. It does mean the report class is not the broker code once a sit exists. `429` is stored as `http_429` and stops the burst. `13021` and `11000` do not stop.

3. **An early stop deletes the rest of the grid.** Cycle bursts recorded 55 shot rows, not 100. Connection-death bursts recorded 3 rows each (48 total), then `stop_reason=majority_dead`, and the fourth index is absent rather than `missed`. Nothing hung: all 16 death bursts exited 0. rt is empty because there is no response timestamp. Repro: `MOCK_MODE=die python3 tools/oms-radar/mock/queue_mock.py` and one dry-run with `--conns 4 --spare-conns 2`.

4. **The stock mock's 300 ms rule is process-wide, not per account.** `_last_eval_ms` is one lock for every connection. Two engines staggered 40 ms, spacing 340, `MOCK_INTERVAL_MS=300`: account A (the earlier one) is `ok` on every shot, account B is `13021` on every shot (32 and 32). The gap from B to the next A is exactly 300 ms, and the mock refuses only when the gap is *strictly* under 300, so A escapes. The engine classified every one of those correctly. A single account at spacing 200 ms is the clean case: 20 `ok` + 60 `13021`, and the burst does not stop.

5. **Timing tests fail when the suite is niced onto two CPUs, and pass when given a core.** See the verbatim assertions above. On the idle dry-run (CPUs 2–7, not niced) send lateness p50 is 0.001 ms and the worst of the 3343 sent shots was 0.314 ms. Spacing error stays inside 2 ms, which is the millisecond stamp. That is the scheduler the dry-run actually has. The 1 ms late-limit tests are a different question, and they need an unshared core.

6. **`python3 -m lab.mock_oms` is not in this tree or on `PYTHONPATH`.** A large part of `tests/barrage_fire.rs`, `tests/mock_oms_post.rs`, `tests/warm_conn.rs`, and one test in `tests/auth_probe.rs` cannot run here. The panic text is above.

Nothing in the 851 bursts hung or crashed. Split's rt p50 is 152 ms against a designed 150 ms body. The gate that opens 500 ms after the first evaluation (between shot 2 and shot 3 at 340 ms spacing) is 48× `11000` then 48× `ok`. A gate that never opens is 80× `11000`. Six accounts on one fast mock stay `ok` and do not trip the 300 ms rule, because that scenario does not set `MOCK_INTERVAL_MS`.

## Paths

- `tools/oms-radar/mock/queue_mock.py`
- `tools/oms-radar/mock/run_experiments.py` (adapted from `docs/engine-book/experiments/run_experiments.py`; `--dry-run`; OUT and BIN under `/tmp/oms-radar-mock`)
- `tools/oms-radar/mock/MOCK_E2E_REPORT.md`
- `/tmp/oms-radar-mock/` — `target/release/sarkhati-fire-engine`, `reports/`, `logs/`, `mock/`, `summary.json`, suite logs

## Isolation

- No existing repo file was edited. New files are only under `tools/oms-radar/mock/`.
- Repo `target/release/sarkhati-fire-engine` mtime is still 2026-12-01 13:41 +0330. The build used `CARGO_TARGET_DIR=/tmp/oms-radar-mock/target` and `--offline`.
- Every listen and every `--base-url` is `127.0.0.1`. The queue mock drops a peer that is not `127.0.0.1` or `::1`.
- After the run, `pgrep -af 'mock_oms.py|queue_mock.py|sarkhati-fire-engine'` printed nothing.
