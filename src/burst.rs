//! Sequential first-shot walk. W1=T0, W2=+350ms, W3=+700ms, max_inflight=1.

use crate::clock::{MIN_INTERVAL_MS, WINDOW_OFFSETS_MS};

#[derive(Clone, Debug, PartialEq)]
pub struct BurstWindow {
    pub index: i32,
    pub offset_ms: f64,
    pub role: &'static str,
}

#[derive(Clone, Debug, Default)]
pub struct BurstFireReply {
    pub ok: bool,
    pub order_id: Option<String>,
    pub message: String,
    pub qty: i64,
    pub ttfb_ms: Option<f64>,
    pub total_ms: Option<f64>,
}

#[derive(Clone, Debug)]
pub struct BurstWalkAttempt {
    pub window_index: i32,
    pub offset_ms: f64,
    pub started_at_ms: f64,
    pub finished_at_ms: f64,
    pub ok: bool,
    pub order_id: Option<String>,
    pub message: String,
    pub qty: i64,
    pub inflight_at_start: i32,
    pub ttfb_ms: Option<f64>,
    pub total_ms: Option<f64>,
}

#[derive(Clone, Debug)]
pub struct BurstWalkResult {
    pub attempts: Vec<BurstWalkAttempt>,
    pub max_inflight: i32,
    pub sat: bool,
    pub hard_fail: bool,
    pub sitting_qty: i64,
    pub sitting_order_ids: Vec<String>,
}

pub fn compute_first_shot_windows(min_interval_ms: f64) -> Vec<BurstWindow> {
    let gap = min_interval_ms.max(MIN_INTERVAL_MS as f64);
    WINDOW_OFFSETS_MS
        .iter()
        .enumerate()
        .map(|(i, off)| {
            let offset_ms = if i == 0 { 0.0 } else { (*off as f64).max(gap) };
            BurstWindow {
                index: (i as i32) + 1,
                offset_ms,
                role: match i {
                    0 => "t0_primary",
                    1 => "group_closed_hedge",
                    _ => "late_open_hedge",
                },
            }
        })
        .collect()
}

pub fn should_continue_burst(sat: bool, hard_fail: bool, windows_left: usize) -> bool {
    if sat || hard_fail {
        return false;
    }
    windows_left > 0
}

pub fn walk_first_shot_windows<F, N, W>(
    windows: &[BurstWindow],
    mut fire: F,
    mut now_ms: N,
    target_ms: f64,
    mut wait_until: W,
    is_hard: fn(&str) -> bool,
) -> BurstWalkResult
where
    F: FnMut(&BurstWindow) -> BurstFireReply,
    N: FnMut() -> f64,
    W: FnMut(f64),
{
    let mut attempts = Vec::new();
    let mut inflight = 0i32;
    let mut max_inflight = 0i32;
    let mut sat = false;
    let mut hard_fail = false;
    let mut sitting_qty = 0i64;
    let mut sitting_ids: Vec<String> = Vec::new();
    for (wi, window) in windows.iter().enumerate() {
        let deadline = target_ms + window.offset_ms;
        if now_ms() < deadline {
            wait_until(deadline);
        }
        let started = now_ms();
        inflight += 1;
        let here = inflight;
        max_inflight = max_inflight.max(inflight);
        let reply = fire(window);
        inflight -= 1;
        let finished = now_ms();
        attempts.push(BurstWalkAttempt {
            window_index: window.index,
            offset_ms: window.offset_ms,
            started_at_ms: started,
            finished_at_ms: finished,
            ok: reply.ok,
            order_id: reply.order_id.clone(),
            message: reply.message.clone(),
            qty: reply.qty,
            inflight_at_start: here,
            ttfb_ms: reply.ttfb_ms,
            total_ms: reply.total_ms,
        });
        if reply.ok {
            sat = true;
            sitting_qty += reply.qty;
            if let Some(id) = reply.order_id {
                sitting_ids.push(id);
            }
            break;
        }
        hard_fail = is_hard(&reply.message);
        if !should_continue_burst(false, hard_fail, windows.len() - wi - 1) {
            break;
        }
    }
    BurstWalkResult {
        attempts,
        max_inflight,
        sat,
        hard_fail,
        sitting_qty,
        sitting_order_ids: sitting_ids,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::oms::is_hard_oms_error;
    use std::cell::Cell;
    use std::rc::Rc;

    fn fake_clock() -> (impl FnMut() -> f64, impl FnMut(f64)) {
        let now = Rc::new(Cell::new(0.0f64));
        let now_ms = {
            let now = Rc::clone(&now);
            move || now.get()
        };
        let wait_until = {
            let now = Rc::clone(&now);
            move |d: f64| now.set(now.get().max(d))
        };
        (now_ms, wait_until)
    }

    #[test]
    fn windows_are_t0_350_700() {
        let w = compute_first_shot_windows(350.0);
        assert_eq!(
            w.iter().map(|x| x.offset_ms).collect::<Vec<_>>(),
            vec![0.0, 350.0, 700.0]
        );
        assert_eq!(w[0].role, "t0_primary");
        assert_eq!(w[0].index, 1);
    }

    #[test]
    fn first_sit_skips_remaining() {
        assert!(!should_continue_burst(true, false, 2));
        assert!(!should_continue_burst(false, true, 2));
        assert!(should_continue_burst(false, false, 2));
    }

    #[test]
    fn walk_stops_after_w1_sit() {
        let windows = compute_first_shot_windows(350.0);
        let (now_ms, wait_until) = fake_clock();
        let walk = walk_first_shot_windows(
            &windows,
            |_w| BurstFireReply {
                ok: true,
                order_id: Some("OID-W1".into()),
                message: "ok".into(),
                qty: 100,
                ttfb_ms: Some(22.0),
                total_ms: Some(40.0),
            },
            now_ms,
            0.0,
            wait_until,
            is_hard_oms_error,
        );
        assert_eq!(walk.attempts.len(), 1);
        assert_eq!(walk.max_inflight, 1);
        assert!(walk.sat);
        assert_eq!(walk.sitting_qty, 100);
        assert_eq!(walk.sitting_order_ids, ["OID-W1"]);
        assert_eq!(walk.attempts[0].ttfb_ms, Some(22.0));
        assert_eq!(walk.attempts[0].total_ms, Some(40.0));
    }

    #[test]
    fn walk_11000_then_sit_on_w2() {
        let windows = compute_first_shot_windows(350.0);
        let (now_ms, wait_until) = fake_clock();
        let walk = walk_first_shot_windows(
            &windows,
            |w| {
                if w.index == 1 {
                    BurstFireReply {
                        ok: false,
                        order_id: None,
                        message: "11000 GroupStateNotAllowError".into(),
                        qty: 100,
                        ..BurstFireReply::default()
                    }
                } else {
                    BurstFireReply {
                        ok: true,
                        order_id: Some("OID-W2".into()),
                        message: "ok".into(),
                        qty: 100,
                        ..BurstFireReply::default()
                    }
                }
            },
            now_ms,
            0.0,
            wait_until,
            is_hard_oms_error,
        );
        assert_eq!(walk.attempts.len(), 2);
        assert_eq!(walk.attempts[1].window_index, 2);
        assert!(walk.sat);
        assert!(!walk.hard_fail);
    }

    #[test]
    fn walk_hard_fail_stops() {
        let windows = compute_first_shot_windows(350.0);
        let (now_ms, wait_until) = fake_clock();
        let walk = walk_first_shot_windows(
            &windows,
            |_w| BurstFireReply {
                ok: false,
                order_id: None,
                message: "7002 MoneyBalance".into(),
                qty: 100,
                ..BurstFireReply::default()
            },
            now_ms,
            0.0,
            wait_until,
            is_hard_oms_error,
        );
        assert_eq!(walk.attempts.len(), 1);
        assert!(walk.hard_fail);
        assert!(!walk.sat);
    }
}
