//! Offline CLI checks for the clock-offset fix. No network, no sleeps.

use std::path::PathBuf;
use std::process::Command;
use std::sync::Mutex;

static ENV_LOCK: Mutex<()> = Mutex::new(());

fn bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_sarkhati-fire-engine"))
}

#[test]
fn offset_fix_help_lists_offset_ms_on_fire_and_probe() {
    for sub in ["fire", "probe"] {
        let out = Command::new(bin())
            .args([sub, "--help"])
            .output()
            .expect("help");
        assert!(out.status.success(), "{sub} --help failed");
        let text = String::from_utf8_lossy(&out.stdout);
        assert!(
            text.contains("--offset-ms"),
            "{sub} --help missing --offset-ms:\n{text}"
        );
    }
}

#[test]
fn offset_fix_offset_ms_accepts_negative_and_rejects_abc() {
    // Negative values must parse. We stop before network by omitting --dry-run/--confirm.
    let out = Command::new(bin())
        .args([
            "fire",
            "--offset-ms",
            "-12.5",
            "--symbol",
            "x",
            "--isin",
            "IRO1TEST0001",
        ])
        .output()
        .expect("fire neg");
    let stderr = String::from_utf8_lossy(&out.stderr);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let combined = format!("{stdout}{stderr}");
    assert!(
        !combined.to_lowercase().contains("invalid")
            || combined.contains("dry-run")
            || combined.contains("confirm")
            || combined.contains("engine_build="),
        "negative --offset-ms should parse; got:\n{combined}"
    );
    // clap accepted the flag; the run fails later for missing dry-run/confirm.
    assert!(
        combined.contains("dry-run")
            || combined.contains("confirm")
            || combined.contains("engine_build="),
        "expected a post-parse fire error, got:\n{combined}"
    );

    // `--offset-ms abc` must fail at clap parse time (no network).
    let out = Command::new(bin())
        .args([
            "fire",
            "--offset-ms",
            "abc",
            "--symbol",
            "x",
            "--isin",
            "IRO1TEST0001",
            "--dry-run",
            "--base-url",
            "http://127.0.0.1:9",
        ])
        .output()
        .expect("fire abc");
    assert!(!out.status.success(), "abc must be rejected");
    let err = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert!(
        err.to_lowercase().contains("invalid")
            || err.contains("offset-ms")
            || err.contains("parse"),
        "unclear rejection for --offset-ms abc:\n{err}"
    );
}

#[test]
fn offset_fix_invalid_env_fails_before_network() {
    let _lock = ENV_LOCK.lock().unwrap_or_else(|p| p.into_inner());
    let old = std::env::var_os("SARKHATI_OFFSET_MS");
    for bad in ["abc", "", "NaN", "inf"] {
        let mut cmd = Command::new(bin());
        cmd.env("SARKHATI_OFFSET_MS", bad).args([
            "fire",
            "--symbol",
            "x",
            "--isin",
            "IRO1TEST0001",
            "--dry-run",
            "--base-url",
            "http://127.0.0.1:9",
        ]);
        let out = cmd.output().expect("fire bad env");
        assert!(
            !out.status.success(),
            "SARKHATI_OFFSET_MS={bad:?} must fail fast"
        );
        let err = format!(
            "{}{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            err.contains("SARKHATI_OFFSET_MS") || err.contains("empty") || err.contains("finite"),
            "bad={bad:?} unclear error:\n{err}"
        );
        // Must not look like a connection attempt to the fake host.
        assert!(
            !err.to_lowercase().contains("connection refused")
                && !err.to_lowercase().contains("connect error")
                && !err.contains("127.0.0.1:9"),
            "network activity before fail-fast for {bad:?}:\n{err}"
        );
    }
    match old {
        Some(v) => std::env::set_var("SARKHATI_OFFSET_MS", v),
        None => std::env::remove_var("SARKHATI_OFFSET_MS"),
    }
}

#[test]
fn offset_fix_version_prints_engine_build() {
    let out = Command::new(bin())
        .arg("--version")
        .output()
        .expect("version");
    assert!(out.status.success());
    let text = String::from_utf8_lossy(&out.stdout);
    assert!(
        text.contains(env!("ENGINE_BUILD")) || text.contains("unknown"),
        "version missing build id: {text}"
    );
}
