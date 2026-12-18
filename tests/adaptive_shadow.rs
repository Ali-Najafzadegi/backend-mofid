//! Adaptive SHADOW against a local h2 peer. No broker, no orders outside this process.
//!
//! The same grid is fired twice — once plain, once with `--adaptive shadow` and a
//! `--peer-dir` seeded by two fake accounts — and every scheduled_ms must match.

use bytes::Bytes;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use rustls::{RootCertStore, ServerConfig};
use sarkhati_fire_engine::adapt::{
    estimate, last_grid_index, validate_key_index, AdaptiveMode, AdaptiveModel, AdaptiveOpts,
    PeerStore,
    ProbePoint, BASE_RTT_MS,
};
use sarkhati_fire_engine::barrage::{run_barrage, test_park, BarrageConfig, SplitOpts};
use sarkhati_fire_engine::buy::{prepare_lab_buy, BuyFields};
use sarkhati_fire_engine::clock::server_now_ms;
use sarkhati_fire_engine::conn::Roots;
use serde_json::Value;
use std::sync::Arc;
use std::time::Duration;
use tokio::net::TcpListener;

struct Lab {
    port: u16,
    cert: CertificateDer<'static>,
}

/// Every order is answered `11000` after `hold_ms`: a closed gate with a server wait.
async fn spawn_lab(hold_ms: u64) -> Lab {
    rustls::crypto::ring::default_provider()
        .install_default()
        .ok();
    let certified = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
    let cert = CertificateDer::from(certified.cert.der().to_vec());
    let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(
        certified.signing_key.serialize_der(),
    ));
    let mut server_cfg = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(vec![cert.clone()], key)
        .unwrap();
    server_cfg.alpn_protocols = vec![b"h2".to_vec()];
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server_cfg));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    tokio::spawn(async move {
        loop {
            let Ok((tcp, _)) = listener.accept().await else {
                break;
            };
            let acceptor = acceptor.clone();
            tokio::spawn(async move {
                let Ok(tls) = acceptor.accept(tcp).await else {
                    return;
                };
                let mut builder = h2::server::Builder::new();
                builder.max_concurrent_streams(20);
                let Ok(mut conn) = builder.handshake::<_, Bytes>(tls).await else {
                    return;
                };
                while let Some(Ok((req, mut respond))) = conn.accept().await {
                    let is_order = req.uri().path() == "/core/api/v2/order";
                    let mut recv = req.into_body();
                    while let Some(Ok(chunk)) = recv.data().await {
                        let _ = recv.flow_control().release_capacity(chunk.len());
                    }
                    tokio::spawn(async move {
                        let body: &[u8] = if is_order {
                            tokio::time::sleep(Duration::from_millis(hold_ms)).await;
                            br#"{"isSuccessful":false,"omsError":"11000 GroupStateNotAllowError"}"#
                        } else {
                            br#"{"ok":true}"#
                        };
                        let resp = http::Response::builder()
                            .status(200)
                            .header("content-type", "application/json")
                            .body(())
                            .unwrap();
                        if let Ok(mut send) = respond.send_response(resp, false) {
                            let _ = send.send_data(Bytes::copy_from_slice(body), true);
                        }
                    });
                }
            });
        }
    });
    Lab { port, cert }
}

fn roots_for(cert: CertificateDer<'static>) -> Roots {
    let mut store = RootCertStore::empty();
    store.add(cert).unwrap();
    Roots::Custom(store)
}

const SPACING_MS: i64 = 100;
const SPAN_MS: i64 = 1_000;

fn cfg(base: &str, roots: Roots, start: i64, adaptive: Option<AdaptiveOpts>) -> BarrageConfig {
    BarrageConfig {
        base_url: base.into(),
        warm_path: "/health".into(),
        bearer: Some("lab-token".into()),
        extra_headers: Vec::new(),
        conns: 2,
        keepalive_ms: 60_000,
        roots,
        prepared: prepare_lab_buy(base, "lab-token", &BuyFields::default()),
        burst_start_ms: start,
        burst_end_ms: start + SPAN_MS,
        spacing_ms: SPACING_MS,
        max_shots: 400,
        warm_ahead_ms: 60_000,
        ntp_ahead_ms: 0,
        ready_ahead_ms: 200,
        ntp_samples: 1,
        ntp_spacing_ms: 1,
        skip_ntp: true,
        fixed_offset_ms: 0.0,
        split: SplitOpts::fixed(1),
        allow_late: true,
        max_consecutive_unknown: 0,
        detach_writes: true,
        pin_scheduler_core: None,
        min_live_conns: Some(1),
        spare_conns: 0,
        max_inflight: 8,
        stall_ms: 0,
        adaptive,
        forced_offset: None,
        read_delay_ms: 0,
        late_rank: None,
        late_limit: std::time::Duration::from_millis(1),
        scheduler_fifo: None,
        pump: sarkhati_fire_engine::barrage::PumpMode::Spin,
        io_cpus: "off".into(),
    }
}

fn grid(report: &Value) -> Vec<(u64, i64)> {
    let mut out: Vec<(u64, i64)> = report["shots"]
        .as_array()
        .expect("shots")
        .iter()
        .map(|s| {
            (
                s["index"].as_u64().unwrap(),
                s["scheduled_ms"].as_i64().unwrap(),
            )
        })
        .collect();
    out.sort();
    out
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn shadow_never_moves_a_shot_and_uses_peer_points() {
    let _park = test_park();
    let lab = spawn_lab(40).await;
    let roots = roots_for(lab.cert);
    let base = format!("https://localhost:{}", lab.port);

    // Plain burst: the reference grid.
    let start = server_now_ms(0.0) + 1_500;
    let plain = run_barrage(cfg(&base, roots.clone(), start, None))
        .await
        .expect("plain barrage");
    let plain_grid = grid(&plain);
    assert!(plain_grid.len() >= 8, "{plain}");
    for (index, scheduled) in &plain_grid {
        assert_eq!(*scheduled, start + (*index as i64) * SPACING_MS);
    }
    assert_eq!(plain["adaptive_mode"], "off");
    assert!(plain.get("adaptive_s_star").is_none());

    // Two other accounts on this host already wrote a heavy-day history today.
    let peer_dir = tempfile::tempdir().unwrap();
    let gate = start + SPAN_MS + 300;
    for i in 0..40u64 {
        let prefix = if i % 2 == 0 { "acct_b" } else { "acct_c" };
        let t = -60_000.0 + i as f64 * 1_000.0;
        let d = 330.0 + BASE_RTT_MS;
        let point = ProbePoint {
            send_rel_ms: t,
            resp_rel_ms: t + d,
            d,
        };
        PeerStore::new(peer_dir.path().to_path_buf(), prefix.into())
            .write_point(i / 2, &point)
            .unwrap();
    }

    // Same grid, shadow on. Same start so every scheduled_ms must be identical.
    let start2 = server_now_ms(0.0) + 1_500;
    let key_shot = last_grid_index(start2, start2 + SPAN_MS, SPACING_MS, 400);
    assert_eq!(key_shot, Some((SPAN_MS / SPACING_MS - 1) as u64));
    let opts = AdaptiveOpts {
        mode: AdaptiveMode::Shadow,
        gate_ms: gate + (start2 - start),
        peer_dir: Some(peer_dir.path().to_path_buf()),
        account_prefix: "acct_a".into(),
        key_shot,
        target_ms: 80.0,
        model: AdaptiveModel::Linear,
        coeffs: None,
        jump_j: None,
        params_sha256: None,
        prior_w: None,
        prior_sha256: None,
        prior_interval80: None,
        shot_clock: None,
    };
    let shadow = run_barrage(cfg(&base, roots, start2, Some(opts.clone())))
        .await
        .expect("shadow barrage");
    let shadow_grid = grid(&shadow);

    // 1. Shadow never moves a shot: identical index → scheduled offsets.
    let plain_rel: Vec<(u64, i64)> = plain_grid.iter().map(|(i, s)| (*i, s - start)).collect();
    let shadow_rel: Vec<(u64, i64)> = shadow_grid.iter().map(|(i, s)| (*i, s - start2)).collect();
    assert_eq!(plain_rel, shadow_rel, "shadow changed the grid");
    assert_eq!(shadow["adaptive_moved_shots"], 0);
    assert_eq!(shadow["adaptive_mode"], "shadow");
    assert_eq!(shadow["adaptive_key_shot"], key_shot.unwrap());

    // 2. The report carries s*, known_at and n_points.
    let n_points = shadow["adaptive_n_points"].as_u64().expect("n_points") as usize;
    let s_star = shadow["adaptive_s_star"].as_f64().expect("s_star");
    let known_at = shadow["adaptive_known_at"].as_f64().expect("known_at");
    let probes: Vec<&Value> = shadow["shots"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|s| s["response_ms"].is_number() && s["index"].as_u64() != key_shot)
        .collect();
    assert!(!probes.is_empty(), "{shadow}");
    // All 40 peer points plus every local probe response (never the key shot).
    assert_eq!(n_points, 40 + probes.len(), "{shadow}");
    assert!(s_star.is_finite());
    assert!(known_at < 0.0, "known_at={known_at} must be before the gate");

    // 3. Our own files landed next to the peers', atomically named, key shot excluded.
    let mine = PeerStore::new(peer_dir.path().to_path_buf(), "acct_a".into());
    let all = mine.read_today(None);
    assert_eq!(all.len(), n_points, "{all:?}");
    assert!(!mine.path_for(key_shot.unwrap()).exists());
    assert!(std::fs::read_dir(peer_dir.path())
        .unwrap()
        .flatten()
        .all(|e| !e.file_name().to_str().unwrap().starts_with('.')));

    // 4. The fit is the fit over the union, not the local points alone.
    let union: Vec<ProbePoint> = all.iter().map(|(_, _, p)| *p).collect();
    let expected = estimate(&union, 80.0).unwrap();
    assert!((expected.s_star_ms - s_star).abs() < 1e-6, "{expected:?} vs {s_star}");
    let local_only: Vec<ProbePoint> = all
        .iter()
        .filter(|(p, _, _)| p == "acct_a")
        .map(|(_, _, p)| *p)
        .collect();
    let alone = estimate(&local_only, 80.0).unwrap();
    assert!(
        (alone.s_star_ms - s_star).abs() > 1.0,
        "peer points did not change the fit: alone={alone:?} merged={expected:?}"
    );
}

/// The live plan: 4 shots at 500 ms, key at index 2, safety at index 3.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn key_index_two_leaves_the_safety_shot_alone() {
    let _park = test_park();
    let lab = spawn_lab(30).await;
    let roots = roots_for(lab.cert);
    let base = format!("https://localhost:{}", lab.port);
    let peer_dir = tempfile::tempdir().unwrap();
    let start = server_now_ms(0.0) + 1_500;
    let spacing = 500;
    let end = start + 2_000;
    let last = last_grid_index(start, end, spacing, 400);
    assert_eq!(last, Some(3));
    let key = validate_key_index(2, last).unwrap();
    let mut cfg = cfg(
        &base,
        roots,
        start,
        Some(AdaptiveOpts {
            mode: AdaptiveMode::Shadow,
            gate_ms: end + 100,
            peer_dir: Some(peer_dir.path().to_path_buf()),
            account_prefix: "plan".into(),
            key_shot: Some(key),
            target_ms: 80.0,
            model: AdaptiveModel::Linear,
            coeffs: None,
            jump_j: None,
            params_sha256: None,
            prior_w: None,
            prior_sha256: None,
            prior_interval80: None,
            shot_clock: None,
        }),
    );
    cfg.spacing_ms = spacing;
    cfg.burst_end_ms = end;
    let report = run_barrage(cfg).await.expect("barrage");
    let g = grid(&report);
    assert_eq!(
        g,
        (0..4).map(|i| (i, start + i as i64 * spacing)).collect::<Vec<_>>(),
        "{report}"
    );
    assert_eq!(report["adaptive_key_shot"], 2);
    assert_eq!(report["adaptive_probe_shots"], 2);
    assert_eq!(report["adaptive_safety_shots"], 1);
    assert_eq!(report["adaptive_moved_shots"], 0);
    let answered = report["shots"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|s| s["response_ms"].is_number())
        .count();
    assert_eq!(answered, 4, "{report}");
    assert_eq!(report["adaptive_n_points"], 2, "only shots 0 and 1 are probes");
    let mine = PeerStore::new(peer_dir.path().to_path_buf(), "plan".into());
    assert!(mine.path_for(0).is_file());
    assert!(mine.path_for(1).is_file());
    assert!(!mine.path_for(2).exists());
    assert!(!mine.path_for(3).exists());
}
