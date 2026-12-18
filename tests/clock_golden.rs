//! Golden vectors from `ref/python/test_server_clock.py` + engine policy locks.

use sarkhati_fire_engine::*;
use std::time::{SystemTime, UNIX_EPOCH};

fn sample(diff: i64, rtt: f64) -> ClockSample {
    ClockSample {
        client_ms: 0,
        server_timestamp_ms: 0,
        diff_ms: diff,
        rtt_ms: rtt,
        curl_timing: None,
    }
}

fn clk(diff: i64, rtt: f64, pre: f64, start: f64) -> ClockSample {
    ClockSample {
        client_ms: 1_000_000,
        server_timestamp_ms: 1_000_000 + diff,
        diff_ms: diff,
        rtt_ms: rtt,
        curl_timing: Some(CurlTiming {
            namelookup_ms: Some(0.0),
            connect_ms: Some(0.0),
            appconnect_ms: Some(0.0),
            pretransfer_ms: Some(pre),
            starttransfer_ms: Some(start),
            total_ms: Some(rtt),
        }),
    }
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
}

#[test]
fn policy_fire_early_is_zero() {
    assert_eq!(FIRE_EARLY_MS, 0.0);
    assert_eq!(SEQUENTIAL_RESYNC_THRESHOLDS_S, [5.0, 0.3]);
    assert!(!SEQUENTIAL_RESYNC_THRESHOLDS_S.contains(&2.0));
    assert!(CLOCK_SANITY_MAX_MS <= 400.0);
    assert_eq!(RESYNC_SKIP_RTT_MS, 30.0);
    assert_eq!(WAIT_RESYNC_BUDGET_MS, 200.0);
    assert_eq!(WINDOW_OFFSETS_MS, [0, 350, 700]);
    assert_eq!(MIN_INTERVAL_MS, 350);
}

#[test]
fn fire_deadline_t0_exact() {
    let t0 = 1_788_153_300_000;
    assert_eq!(fire_deadline_ns(t0, 0.0), t0 * 1_000_000);
    assert_eq!(w1_wait_target_ms(t0, 0), t0);
    assert_eq!(w1_wait_target_ms(1_000_000, 12), 999_988);
}

#[test]
fn robust_offset_single_sample() {
    let (offset, rtt, n) = robust_offset_from_samples(&[sample(12, 80.0)]).unwrap();
    assert_eq!(offset, 12.0);
    assert_eq!(rtt, 80.0);
    assert_eq!(n, 1);
}

#[test]
fn robust_offset_drops_high_rtt() {
    let mut batch: Vec<ClockSample> = (0..16).map(|_| sample(10, 50.0)).collect();
    batch.push(sample(56, 200.0));
    batch.push(sample(56, 220.0));
    let (offset, rtt, n_kept) = robust_offset_from_samples(&batch).unwrap();
    assert_eq!(n_kept, 16);
    assert_eq!(offset, 10.0);
    assert_eq!(rtt, 50.0);
}

#[test]
fn robust_offset_all_equal_keeps_all() {
    let batch: Vec<ClockSample> = (0..18).map(|_| sample(7, 60.0)).collect();
    let (offset, rtt, n_kept) = robust_offset_from_samples(&batch).unwrap();
    assert_eq!(n_kept, 18);
    assert_eq!(offset, 7.0);
    assert_eq!(rtt, 60.0);
}

#[test]
fn robust_offset_empty_err() {
    assert!(robust_offset_from_samples(&[]).is_err());
}

#[test]
fn wait_past_target_keeps_offset() {
    let past = now_ms() - 5_000;
    let cfg = WaitConfig {
        fire_early_ms: 0.0,
        ..WaitConfig::default()
    };
    let (elapsed, offset) = wait_until_server_ms(past, 21.5, &cfg, None);
    assert_eq!(offset, 21.5);
    assert!(elapsed >= 0.0);
}

#[test]
fn wait_returns_on_final_offset() {
    let target = now_ms() + 120;
    let cfg = WaitConfig {
        fire_early_ms: 0.0,
        resync_thresholds_s: vec![5.0],
        resync_budget_ms: 0.0,
        forced_offset: None,
    };
    let mut cb = |_rem: f64| Some(44.0);
    let (elapsed, offset) = wait_until_server_ms(target, 10.0, &cfg, Some(&mut cb));
    assert_eq!(offset, 44.0);
    assert!(elapsed > 0.0);
}

#[test]
fn wait_rejects_an_out_of_range_resync_and_keeps_the_previous_offset() {
    let target = now_ms() + 120;
    let cfg = WaitConfig {
        fire_early_ms: 0.0,
        resync_thresholds_s: vec![5.0],
        resync_budget_ms: 0.0,
        forced_offset: None,
    };
    let mut cb = |_rem: f64| Some(582.0);
    let (_, offset) = wait_until_server_ms(target, 3.0, &cfg, Some(&mut cb));
    assert_eq!(offset, 3.0);
}

#[test]
fn wait_resync_cannot_move_a_forced_offset() {
    let target = now_ms() + 120;
    let cfg = WaitConfig {
        fire_early_ms: 0.0,
        resync_thresholds_s: vec![5.0],
        resync_budget_ms: 0.0,
        forced_offset: Some(ForcedOffset {
            ms: -7.0,
            from: ForcedFrom::Cli,
        }),
    };
    let mut cb = |_rem: f64| Some(4.0);
    let (_, offset) = wait_until_server_ms(target, -7.0, &cfg, Some(&mut cb));
    assert_eq!(offset, -7.0);
}

#[test]
fn tehran_hms_golden_2026_08_31_0845() {
    let day = sarkhati_fire_engine::clock::tehran_civil(2026, 8, 31, 18, 18, 43, 0);
    let t = tehran_hms_to_server_ms("08:45:00", 0.0, Some(day)).unwrap();
    assert_eq!(t, 1_788_153_300_000);
}

#[test]
fn ms_past_evening_is_hours_past_0845() {
    let day = sarkhati_fire_engine::clock::tehran_civil(2026, 8, 31, 18, 18, 43, 0);
    let lag = ms_past_tehran_hms(
        "08:45:00",
        0.0,
        Some(day.timestamp_millis()),
        Some(day),
    )
    .unwrap();
    assert!(lag > 9.0 * 3600.0 * 1000.0);
}

#[test]
fn ms_past_0840_is_ahead_of_0845() {
    let day = sarkhati_fire_engine::clock::tehran_civil(2026, 8, 31, 8, 40, 0, 0);
    let lag = ms_past_tehran_hms(
        "08:45:00",
        0.0,
        Some(day.timestamp_millis()),
        Some(day),
    )
    .unwrap();
    assert!(lag < 0.0);
    assert!(lag > -6.0 * 60.0 * 1000.0);
}

#[test]
fn ms_past_hair_late_is_small_positive() {
    let day = sarkhati_fire_engine::clock::tehran_civil(2026, 8, 31, 8, 45, 0, 500_000);
    let lag = ms_past_tehran_hms(
        "08:45:00",
        0.0,
        Some(day.timestamp_millis()),
        Some(day),
    )
    .unwrap();
    assert!(lag > 0.0);
    assert!(lag < 1000.0);
}

#[test]
fn observe_gate_inside_today_does_not_roll() {
    let now = sarkhati_fire_engine::clock::tehran_civil(2026, 8, 30, 8, 35, 0, 0);
    let (start, end) =
        observe_gate_window_ms("08:30:00", "08:46:00", Some(now), false).unwrap();
    let now_ms = now.timestamp_millis();
    assert!(start < now_ms);
    assert!(end > now_ms);
}

#[test]
fn observe_gate_closed_rolls_only_with_next_session() {
    let now = sarkhati_fire_engine::clock::tehran_civil(2026, 8, 29, 15, 41, 0, 0);
    let (_start, end) =
        observe_gate_window_ms("08:30:00", "08:46:00", Some(now), false).unwrap();
    assert!(end < now.timestamp_millis());
    let (start2, end2) =
        observe_gate_window_ms("08:30:00", "08:46:00", Some(now), true).unwrap();
    assert!(start2 > now.timestamp_millis());
    assert!(end2 > start2);
    assert_eq!(start2, 1_788_066_000_000);
    assert_eq!(end2, 1_788_066_960_000);
}

#[test]
fn network_rtt_is_ttfb_minus_pretransfer() {
    let s = clk(-427, 49.0, 0.4, 49.0);
    assert!((sample_network_rtt_ms(&s) - 48.6).abs() < 1e-9);
}

#[test]
fn network_rtt_falls_back_without_curl() {
    let s = sample(-427, 49.0);
    assert_eq!(sample_network_rtt_ms(&s), 49.0);
}

#[test]
fn min_delay_ignores_high_rtt_spike() {
    let batch = vec![
        clk(-427, 49.0, 0.36, 48.9),
        clk(-426, 50.0, 0.36, 50.1),
        clk(-351, 144.0, 0.40, 143.8),
    ];
    let winner = min_delay_sample(&batch).unwrap();
    assert_eq!(winner.diff_ms, -427);
    let report = infra_clock_from_samples(&batch).unwrap();
    assert_eq!(report.min_index, 1);
    assert!((report.network_rtt_ms - 48.54).abs() < 0.01);
    assert!((report.one_way_ms - 24.27).abs() < 0.01);
    assert!((report.ntp_drift_ms - (-427.0 - report.one_way_ms)).abs() < 0.01);
    assert_ne!(report.mofid_diff_ms, -351.0);
}

#[test]
fn sanitize_keeps_healthy_offset() {
    assert_eq!(apply_sanitize_offset(12.0, None, None, None).final_ms, 12.0);
    let edge = apply_sanitize_offset(CLOCK_SANITY_MAX_MS, None, None, None);
    assert_eq!(edge.final_ms, CLOCK_SANITY_MAX_MS);
    assert_eq!(edge.source, OffsetSource::Measured);
    assert!(!offset_needs_reprobe(12.0));
    assert!(offset_needs_reprobe(120.0));
    assert!(offset_needs_reprobe(CLOCK_SANITY_MAX_MS + 600.0));
}

#[test]
fn sanitize_uses_reprobe_or_zeroes_on_failure() {
    let bad = CLOCK_SANITY_MAX_MS + 600.0;
    let d = apply_sanitize_offset(bad, Some(Ok(8.0)), None, None);
    assert_eq!(d.final_ms, 8.0);
    assert_eq!(d.source, OffsetSource::Reprobe);
    let worse = -CLOCK_SANITY_MAX_MS - 900.0;
    let d = apply_sanitize_offset(worse, Some(Err(())), None, None);
    assert_eq!(d.final_ms, 0.0);
    assert_eq!(d.source, OffsetSource::Zeroed);
    assert_eq!(d.reason, Some("out_of_range_zeroed"));
}

#[test]
fn skip_resync_rtt_threshold() {
    assert!(!should_skip_resync_rtt(None));
    assert!(!should_skip_resync_rtt(Some(30.0)));
    assert!(should_skip_resync_rtt(Some(30.1)));
}

#[test]
fn past_gate_abort_only_live_confirm() {
    assert!(!should_abort_live_for_past_gate(5000.0, false, false, false));
    assert!(!should_abort_live_for_past_gate(5000.0, true, true, false));
    assert!(!should_abort_live_for_past_gate(5000.0, true, false, true));
    assert!(!should_abort_live_for_past_gate(1000.0, true, false, false));
    assert!(should_abort_live_for_past_gate(2000.1, true, false, false));
}

#[test]
fn probe_jitter_gate_does_not_move_fire_early() {
    assert_eq!(FIRE_EARLY_MS, 0.0);
    assert_eq!(ONE_WAY_JITTER_MAX_MS, 10.0);
    assert_eq!(RANK_PER_MS, 17.5);
    assert_eq!(RANK_UNCERTAINTY_PER_MS, 17.5);
    assert!(probe_metrics_valid(20.0, 5.0));
    assert!(!probe_metrics_valid(30.0, 1.0));
    assert!(!probe_metrics_valid(10.0, 10.0));
    assert!((rank_uncertainty_ms(2.0) - 35.0).abs() < 1e-9);
}

#[test]
fn fire_clock_samples_chrony_without_moving_fire_early() {
    assert_eq!(FIRE_EARLY_MS, 0.0);
    let st = refresh_chrony_clock();
    assert!(st.note.contains("FIRE_EARLY_MS stays 0"), "{}", st.note);
    let t0 = 1_788_153_300_000i64;
    assert_eq!(fire_deadline_ns(t0, FIRE_EARLY_MS), t0 * 1_000_000);
    assert_eq!(WINDOW_OFFSETS_MS, [0, 350, 700]);
    let realtime = clock_realtime_ns();
    let wall = wall_time_ns();
    let drift = (wall - realtime).abs();
    assert!(
        drift <= 50_000_000,
        "chrony residual applied to wait clock must stay within 50ms cap, got {drift} ns"
    );
}
