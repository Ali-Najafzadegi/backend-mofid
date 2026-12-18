//! Offline CLI checks. No broker, no token file, no --confirm.

use std::process::Command;

fn fire(args: &[&str]) -> (i32, String) {
    let bin = env!("CARGO_BIN_EXE_sarkhati-fire-engine");
    let out = Command::new(bin)
        .args(args)
        .env_remove("SARKHATI_OFFSET_MS")
        .output()
        .expect("spawn fire");
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    (out.status.code().unwrap_or(1), text)
}

#[test]
fn invalid_adaptive_flags_are_rejected() {
    let (code, text) = fire(&[
        "fire",
        "--adaptive",
        "live",
        "--offset-ms",
        "0",
        "--isin",
        "IRO1TEST0001",
        "--symbol",
        "x",
        "--token-cache",
        "/tmp/sarkhati-token-absent.json",
    ]);
    assert_ne!(code, 0, "{text}");
    assert!(text.contains("only `shadow`") || text.contains("only shadow"), "{text}");

    let (code, text) = fire(&[
        "fire",
        "--adaptive",
        "shadow",
        "--adaptive-model",
        "bogus",
        "--offset-ms",
        "0",
        "--isin",
        "IRO1TEST0001",
        "--symbol",
        "x",
        "--token-cache",
        "/tmp/sarkhati-token-absent.json",
    ]);
    assert_ne!(code, 0, "{text}");
    assert!(text.contains("--adaptive-model"), "{text}");
}

#[test]
fn shadow_grid_for_key_minus_175_is_logged_and_not_moved() {
    let (code, text) = fire(&[
        "fire",
        "--adaptive",
        "shadow",
        "--key-index",
        "2",
        "--offset-ms",
        "0",
        "--gate",
        "08:45:00",
        "--spacing-ms",
        "340",
        "--burst-start",
        "08:44:59.145",
        "--burst-end",
        "08:45:00.400",
        "--isin",
        "IRO1TEST0001",
        "--symbol",
        "x",
        "--token-cache",
        "/tmp/sarkhati-token-absent.json",
    ]);
    assert!(text.contains("ADAPT_SHADOW schedule index=0 role=probe rel_ms=-855"), "{text}");
    assert!(text.contains("ADAPT_SHADOW schedule index=1 role=probe rel_ms=-515"), "{text}");
    assert!(text.contains("ADAPT_SHADOW schedule index=2 role=key rel_ms=-175"), "{text}");
    assert!(text.contains("ADAPT_SHADOW schedule index=3 role=safety rel_ms=165"), "{text}");
    assert!(text.contains("ADAPT_PARAMS sha256=none"), "{text}");
    assert!(text.contains("ADAPT_PRIOR sha256=none"), "{text}");
    assert!(text.contains("pass --dry-run or --confirm"), "{text}");
    assert!(!text.contains("ADAPT_ACTIVE moved_from"), "{text}");
    assert_ne!(code, 0, "{text}");
}
