//! Static policy locks. These never come from probe or OMS.

/// Live send clock: T0 exact. Never feed one_way / fire_offset into this.
pub const FIRE_EARLY_MS: f64 = 0.0;
pub const W1_OFFSET_MS: f64 = 0.0;
pub const W2_OFFSET_MS: f64 = 350.0;
pub const W3_OFFSET_MS: f64 = 700.0;
pub const WINDOW_OFFSETS_MS: [i64; 3] = [0, 350, 700];

/// Probe C: one-way jitter at or above this makes rank unpredictable.
pub const ONE_WAY_JITTER_MAX_MS: f64 = 10.0;
/// Approximate queue ranks per millisecond of one-way jitter (report-only).
pub const RANK_PER_MS: f64 = 17.5;
pub const RANK_UNCERTAINTY_PER_MS: f64 = RANK_PER_MS;

/// Library default stays 0 (disabled). CLI may pass 5000.
pub const PRE_QUEUE_MIN_MS: i64 = 2200;
pub const PRE_QUEUE_MAX_MS: i64 = 10_000;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn policy_locks_never_move() {
        assert_eq!(FIRE_EARLY_MS, 0.0);
        assert_eq!(W1_OFFSET_MS, 0.0);
        assert_eq!(W2_OFFSET_MS, 350.0);
        assert_eq!(W3_OFFSET_MS, 700.0);
        assert_eq!(WINDOW_OFFSETS_MS, [0, 350, 700]);
        assert_eq!(ONE_WAY_JITTER_MAX_MS, 10.0);
        assert_eq!(RANK_PER_MS, 17.5);
        assert_eq!(RANK_UNCERTAINTY_PER_MS, 17.5);
        assert_eq!(PRE_QUEUE_MIN_MS, 2200);
        assert_eq!(PRE_QUEUE_MAX_MS, 10_000);
    }

    #[test]
    fn window_offsets_are_the_named_locks() {
        let named = [
            W1_OFFSET_MS as i64,
            W2_OFFSET_MS as i64,
            W3_OFFSET_MS as i64,
        ];
        assert_eq!(WINDOW_OFFSETS_MS, named);
        let step = WINDOW_OFFSETS_MS[1] - WINDOW_OFFSETS_MS[0];
        assert_eq!(WINDOW_OFFSETS_MS[2] - WINDOW_OFFSETS_MS[1], step);
        assert!(step > 0);
        assert_eq!(WINDOW_OFFSETS_MS[0], 0);
        assert_eq!(FIRE_EARLY_MS, 0.0);
    }

    #[test]
    fn pre_queue_range_is_closed_and_holds_five_seconds() {
        const _: () = assert!(PRE_QUEUE_MIN_MS > 0);
        const _: () = assert!(PRE_QUEUE_MIN_MS < PRE_QUEUE_MAX_MS);
        for ms in [PRE_QUEUE_MIN_MS, 5_000, PRE_QUEUE_MAX_MS] {
            assert!(
                (PRE_QUEUE_MIN_MS..=PRE_QUEUE_MAX_MS).contains(&ms),
                "{ms} left the armed range"
            );
        }
        for ms in [0, PRE_QUEUE_MIN_MS - 1, PRE_QUEUE_MAX_MS + 1, -1] {
            assert!(
                !(PRE_QUEUE_MIN_MS..=PRE_QUEUE_MAX_MS).contains(&ms),
                "{ms} is inside the armed range"
            );
        }
    }
}
