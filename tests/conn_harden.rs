//! Local h2 peer. No broker, no orders outside this process.

use bytes::Bytes;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use rustls::{RootCertStore, ServerConfig};
use sarkhati_fire_engine::barrage::{run_barrage, test_park, BarrageConfig, LateRank, SplitOpts};
use sarkhati_fire_engine::buy::{prepare_lab_buy, BuyFields};
use sarkhati_fire_engine::clock::server_now_ms;
use sarkhati_fire_engine::conn::{fault_retires_conn, Roots};
use serde_json::Value;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::net::TcpListener;

#[derive(Clone, Copy)]
enum Role {
    Normal,
    RstHalf,
    KillTcp,
    Goaway,
    Stall,
    /// The first queue-place read after the early one finds its connection dead.
    KillLatePlace,
}

struct ConnStat {
    orders: AtomicUsize,
    inflight: AtomicUsize,
    max_in: AtomicUsize,
    first_ms: AtomicU64,
    last_ms: AtomicU64,
}

impl ConnStat {
    fn new() -> Self {
        Self {
            orders: AtomicUsize::new(0),
            inflight: AtomicUsize::new(0),
            max_in: AtomicUsize::new(0),
            first_ms: AtomicU64::new(0),
            last_ms: AtomicU64::new(0),
        }
    }

    fn note(&self, t0: Instant) {
        let ms = t0.elapsed().as_millis() as u64 + 1;
        self.orders.fetch_add(1, Ordering::AcqRel);
        let now = self.inflight.fetch_add(1, Ordering::AcqRel) + 1;
        self.max_in.fetch_max(now, Ordering::AcqRel);
        let _ = self
            .first_ms
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |cur| {
                if cur == 0 || ms < cur {
                    Some(ms)
                } else {
                    None
                }
            });
        self.last_ms.fetch_max(ms, Ordering::AcqRel);
    }

    fn done(&self) {
        let _ = self
            .inflight
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| n.checked_sub(1));
    }
}

struct Lab {
    port: u16,
    cert: CertificateDer<'static>,
    stats: Arc<Vec<ConnStat>>,
    place_reads: Arc<AtomicUsize>,
}

struct BurstShape {
    conns: usize,
    spares: usize,
    budget: usize,
    stall_ms: u64,
    span_ms: i64,
    spacing_ms: i64,
}

async fn spawn_lab(roles: Vec<Role>) -> Lab {
    rustls::crypto::ring::default_provider()
        .install_default()
        .ok();
    let certified = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
    let cert = CertificateDer::from(certified.cert.der().to_vec());
    let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(certified.signing_key.serialize_der()));
    let mut server_cfg = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(vec![cert.clone()], key)
        .unwrap();
    server_cfg.alpn_protocols = vec![b"h2".to_vec()];
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server_cfg));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let stats = Arc::new((0..128).map(|_| ConnStat::new()).collect::<Vec<_>>());
    let t0 = Instant::now();
    let roles = Arc::new(roles);
    // Queue-place reads seen by this lab. The first one is the read right after the burst.
    let place_reads = Arc::new(AtomicUsize::new(0));
    let late_killed = Arc::new(AtomicBool::new(false));
    let place_reads_lab = Arc::clone(&place_reads);
    let stats_task = Arc::clone(&stats);
    let t0_task = t0;
    tokio::spawn(async move {
        let mut accept_n = 0usize;
        loop {
            let Ok((tcp, _)) = listener.accept().await else {
                break;
            };
            let idx = accept_n;
            accept_n += 1;
            let role = roles.get(idx).copied().unwrap_or(Role::Normal);
            let acceptor = acceptor.clone();
            let stats = Arc::clone(&stats_task);
            let place_reads = Arc::clone(&place_reads);
            let late_killed = Arc::clone(&late_killed);
            let _ = socket2::SockRef::from(&tcp).set_linger(Some(Duration::from_secs(0)));
            tokio::spawn(async move {
                let Ok(tls) = acceptor.accept(tcp).await else {
                    return;
                };
                let mut builder = h2::server::Builder::new();
                builder.max_concurrent_streams(20);
                let Ok(mut conn) = builder.handshake::<_, Bytes>(tls).await else {
                    return;
                };
                let mut orders_on_conn = 0usize;
                loop {
                    let Some(incoming) = conn.accept().await else {
                        break;
                    };
                    let Ok((req, mut respond)) = incoming else {
                        break;
                    };
                    let path = req.uri().path().to_string();
                    let header = req
                        .headers()
                        .get("order-id")
                        .and_then(|v| v.to_str().ok())
                        .unwrap_or("")
                        .to_string();
                    let mut recv = req.into_body();
                    while let Some(chunk) = recv.data().await {
                        let Ok(chunk) = chunk else { break };
                        let _ = recv.flow_control().release_capacity(chunk.len());
                    }
                    let is_order = path == "/core/api/v2/order";
                    if is_order {
                        orders_on_conn += 1;
                        if idx < stats.len() {
                            stats[idx].note(t0_task);
                        }
                    }
                    if matches!(role, Role::KillTcp) && is_order {
                        return;
                    }
                    let place_read = if path.contains("order-place") {
                        place_reads.fetch_add(1, Ordering::AcqRel) + 1
                    } else {
                        0
                    };
                    if matches!(role, Role::KillLatePlace)
                        && place_read >= 2
                        && !late_killed.swap(true, Ordering::AcqRel)
                    {
                        return;
                    }
                    if matches!(role, Role::Goaway) && is_order {
                        // Flush a real GOAWAY before the socket dies. A RST + drop
                        // races to a plain broken-pipe on 1-core hosts.
                        conn.abrupt_shutdown(h2::Reason::ENHANCE_YOUR_CALM);
                        let _ = tokio::time::timeout(Duration::from_millis(500), async {
                            while conn.accept().await.is_some() {}
                        })
                        .await;
                        tokio::time::sleep(Duration::from_millis(50)).await;
                        return;
                    }
                    let rst = matches!(role, Role::RstHalf) && is_order && orders_on_conn % 2 == 1;
                    let stall = matches!(role, Role::Stall) && is_order;
                    let stat = (idx < stats.len()).then(|| Arc::clone(&stats));
                    tokio::spawn(async move {
                        if rst {
                            respond.send_reset(h2::Reason::CANCEL);
                        } else if stall {
                            tokio::time::sleep(Duration::from_millis(1000)).await;
                            send_json(
                                &mut respond,
                                br#"{"isSuccessful":true,"id":"lab-stall","message":"","omsError":null}"#,
                            );
                        } else if path.contains("order-place") {
                            let first = header.split(',').next().unwrap_or("").trim();
                            // Right after the burst the queue place is 0. A later read has it.
                            let (place, ahead) = if place_read <= 1 { (0, 3) } else { (7, 4_200) };
                            let body = format!(
                                r#"{{"orderPlaces":[{{"orderId":"{first}","orderPlace":{place},"volumeAhead":{ahead}}}]}}"#
                            );
                            send_json(&mut respond, body.as_bytes());
                        } else {
                            let body: &[u8] = if is_order {
                                br#"{"isSuccessful":true,"id":"lab-ok","message":"","omsError":null}"#
                            } else {
                                br#"{"ok":true}"#
                            };
                            send_json(&mut respond, body);
                        }
                        if is_order {
                            if let Some(stats) = stat {
                                stats[idx].done();
                            }
                        }
                    });
                }
            });
        }
    });
    Lab {
        port,
        cert,
        stats,
        place_reads: place_reads_lab,
    }
}

fn send_json(respond: &mut h2::server::SendResponse<Bytes>, body: &[u8]) {
    let resp = http::Response::builder()
        .status(200)
        .header("content-type", "application/json")
        .body(())
        .unwrap();
    let Ok(mut send) = respond.send_response(resp, false) else {
        return;
    };
    let _ = send.send_data(Bytes::copy_from_slice(body), true);
}

fn barrage_cfg(base: &str, roots: Roots, shape: BurstShape) -> BarrageConfig {
    barrage_cfg_ahead(base, roots, shape, 4_000)
}

fn barrage_cfg_ahead(
    base: &str,
    roots: Roots,
    shape: BurstShape,
    ahead_ms: i64,
) -> BarrageConfig {
    let now = server_now_ms(0.0);
    let start = now + ahead_ms;
    BarrageConfig {
        base_url: base.into(),
        warm_path: "/health".into(),
        bearer: Some("lab-token".into()),
        extra_headers: Vec::new(),
        conns: shape.conns,
        keepalive_ms: 60_000,
        roots,
        prepared: prepare_lab_buy(base, "lab-token", &BuyFields::default()),
        burst_start_ms: start,
        burst_end_ms: start + shape.span_ms,
        spacing_ms: shape.spacing_ms,
        max_shots: 400,
        warm_ahead_ms: 60_000,
        ntp_ahead_ms: 0,
        ready_ahead_ms: 200,
        ntp_samples: 1,
        ntp_spacing_ms: 1,
        skip_ntp: true,
        fixed_offset_ms: 0.0,
        split: SplitOpts::fixed(80),
        allow_late: true,
        max_consecutive_unknown: 0,
        detach_writes: true,
        pin_scheduler_core: None,
        min_live_conns: Some(1),
        spare_conns: shape.spares,
        max_inflight: shape.budget,
        stall_ms: shape.stall_ms,
        adaptive: None,
        forced_offset: None,
        read_delay_ms: 0,
        late_rank: None,
        late_limit: std::time::Duration::from_millis(1),
        scheduler_fifo: None,
        pump: sarkhati_fire_engine::barrage::PumpMode::Spin,
        io_cpus: "off".into(),
    }
}

fn roots_for(cert: CertificateDer<'static>) -> Roots {
    let mut store = RootCertStore::empty();
    store.add(cert).unwrap();
    Roots::Custom(store)
}

fn assert_grid(report: &Value, start: i64, spacing: i64) {
    let shots = report["shots"].as_array().expect("shots");
    assert!(!shots.is_empty(), "no shots");
    for shot in shots {
        let index = shot["index"].as_u64().unwrap() as i64;
        let scheduled = shot["scheduled_ms"].as_i64().unwrap();
        assert_eq!(
            scheduled,
            start + index * spacing,
            "grid slipped at {index}"
        );
    }
}

fn assert_sits(report: &Value) {
    let sits = report["sits"].as_array().unwrap();
    for sit in sits {
        let rank = &sit["rank"];
        let reason = sit["reason"].as_str();
        let numbered = rank.as_i64().is_some();
        assert!(
            numbered || reason.is_some(),
            "sit has neither rank nor reason: {sit}"
        );
        if rank.as_i64() == Some(0) {
            let snippet = sit["order_place_snippet"].as_str().unwrap_or("");
            assert!(
                snippet.contains("\"orderPlace\":0"),
                "rank 0 without the broker field: {snippet}"
            );
        }
        let snippet = sit["order_place_snippet"].as_str().unwrap_or("");
        assert!(!snippet.contains("lab-token"));
        assert!(!snippet.to_ascii_lowercase().contains("bearer"));
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rst_stream_does_not_retire_and_the_next_shot_is_sent() {
    let _park = test_park();
    let lab = spawn_lab(vec![Role::RstHalf, Role::RstHalf]).await;
    let roots = roots_for(lab.cert);
    let base = format!("https://localhost:{}", lab.port);
    let cfg = barrage_cfg(
        &base,
        roots,
        BurstShape {
            conns: 2,
            spares: 1,
            budget: 4,
            stall_ms: 150,
            span_ms: 360,
            spacing_ms: 20,
        },
    );
    let start = cfg.burst_start_ms;
    let report = run_barrage(cfg).await.expect("barrage");
    assert_grid(&report, start, 20);
    assert_eq!(report["closes"], 0, "{report}");
    let gens = report["conn_generations"].as_array().unwrap();
    assert!(gens.iter().all(|g| g.as_u64() == Some(0)), "{gens:?}");
    let shots = report["shots"].as_array().unwrap();
    let rst: Vec<&Value> = shots
        .iter()
        .filter(|s| s["transport"]["kind"] == "rst_stream")
        .collect();
    assert!(!rst.is_empty(), "no RST_STREAM shot");
    assert!(rst.iter().all(|s| s["conn_gen"].as_u64() == Some(0)));
    let conn = rst[0]["conn_id"].as_u64().unwrap();
    let rst_index = rst[0]["index"].as_u64().unwrap();
    assert!(
        shots.iter().any(|s| {
            s["conn_id"].as_u64() == Some(conn)
                && s["index"].as_u64().unwrap() > rst_index
                && s["conn_gen"].as_u64() == Some(0)
                && s["class"] != "missed"
                && s["class"] != "saturated"
        }),
        "no later shot on the RST connection"
    );
    assert_sits(&report);
    assert!(report["sits"].as_array().unwrap().iter().any(|s| s["rank"].as_i64() == Some(0) || s["reason"] == "not_found"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dead_conns_are_replaced_from_spares_with_a_new_generation() {
    let _park = test_park();
    for (label, kill) in [("30pct", 3usize), ("80pct", 8usize)] {
        let mut roles = vec![Role::Normal; 10];
        for role in roles.iter_mut().take(kill) {
            *role = Role::KillTcp;
        }
        roles.extend([Role::Normal; 8]);
        let lab = spawn_lab(roles).await;
        let roots = roots_for(lab.cert);
        let base = format!("https://localhost:{}", lab.port);
        let cfg = barrage_cfg(
            &base,
            roots,
            BurstShape {
                conns: 10,
                spares: 8,
                budget: 4,
                stall_ms: 150,
                span_ms: 400,
                spacing_ms: 20,
            },
        );
        let start = cfg.burst_start_ms;
        let report = run_barrage(cfg).await.expect(label);
        assert_grid(&report, start, 20);
        let gens = report["conn_generations"].as_array().unwrap();
        assert_eq!(gens.len(), 10, "{label}");
        for (id, gen) in gens.iter().take(kill).enumerate() {
            assert!(
                gen.as_u64().unwrap() >= 1,
                "{label} slot {id} stayed on generation 0"
            );
        }
        for (id, gen) in gens.iter().enumerate().skip(kill) {
            assert_eq!(gen.as_u64(), Some(0), "{label} slot {id}");
        }
        assert!(report["spare_promotions"].as_u64().unwrap() >= kill as u64, "{label}");
        let shots = report["shots"].as_array().unwrap();
        for id in 0..kill {
            let mut gen0 = 0u64;
            for shot in shots {
                if shot["conn_id"].as_u64() != Some(id as u64) {
                    continue;
                }
                if shot["class"] == "missed" || shot["class"] == "saturated" {
                    continue;
                }
                let gen = shot["conn_gen"].as_u64().unwrap_or(0);
                if gen == 0 {
                    gen0 += 1;
                    let kind = shot["transport"]["kind"].as_str().unwrap_or("");
                    assert!(
                        fault_retires_conn(kind),
                        "{label} gen0 shot on killed slot {id} kind {kind}"
                    );
                }
            }
            assert!(gen0 <= 1, "{label} slot {id} took {gen0} shots after death");
        }
        for stat in lab.stats.iter().take(10) {
            assert!(stat.max_in.load(Ordering::Acquire) <= 4, "{label} inflight");
        }
        assert_sits(&report);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn goaway_still_stops_and_the_slot_takes_a_spare() {
    let _park = test_park();
    let lab = spawn_lab(vec![Role::Goaway, Role::Normal, Role::Normal]).await;
    let roots = roots_for(lab.cert);
    let base = format!("https://localhost:{}", lab.port);
    let cfg = barrage_cfg(
        &base,
        roots,
        BurstShape {
            conns: 2,
            spares: 1,
            budget: 4,
            stall_ms: 150,
            span_ms: 300,
            spacing_ms: 20,
        },
    );
    let report = run_barrage(cfg).await.expect("goaway");
    let reason = report["stop_reason"].as_str().unwrap_or("");
    assert!(reason.starts_with("goaway"), "{reason} {report}");
    let gens = report["conn_generations"].as_array().unwrap();
    assert!(gens[0].as_u64().unwrap() >= 1, "{gens:?}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_and_stall_keep_shots_off_a_full_or_silent_conn() {
    let _park = test_park();
    let lab = spawn_lab(vec![Role::Stall, Role::Normal]).await;
    let roots = roots_for(lab.cert);
    let base = format!("https://localhost:{}", lab.port);
    let cfg = barrage_cfg(
        &base,
        roots,
        BurstShape {
            conns: 2,
            spares: 0,
            budget: 16,
            stall_ms: 150,
            span_ms: 500,
            spacing_ms: 10,
        },
    );
    let start = cfg.burst_start_ms;
    let report = run_barrage(cfg).await.expect("stall");
    assert_grid(&report, start, 10);
    let slow = &lab.stats[0];
    let fast = &lab.stats[1];
    assert!(slow.max_in.load(Ordering::Acquire) <= 16, "slow inflight");
    assert!(fast.max_in.load(Ordering::Acquire) <= 16, "fast inflight");
    let slow_n = slow.orders.load(Ordering::Acquire);
    let fast_n = fast.orders.load(Ordering::Acquire);
    assert!(slow_n <= 10, "stalled conn took {slow_n}");
    assert!(fast_n > slow_n, "fast {fast_n} slow {slow_n}");
    let span = slow.last_ms.load(Ordering::Acquire).saturating_sub(slow.first_ms.load(Ordering::Acquire));
    assert!(span < 400, "stalled conn kept receiving for {span} ms");
    assert_sits(&report);
}

/// 32 warm live + 16 hot spares. Half the live sockets die on first order;
/// spares promote, generations bump, grid holds under a denser burst.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn heavy_32_warm_with_spares_survive_mass_tcp_death() {
    let _park = test_park();
    const LIVE: usize = 32;
    const SPARES: usize = 16;
    const KILL: usize = 16;
    // Accept order: live slots first, then spares, then refill sockets.
    let mut roles = Vec::with_capacity(LIVE + SPARES + 48);
    roles.extend(std::iter::repeat_n(Role::KillTcp, KILL));
    roles.extend(std::iter::repeat_n(Role::Normal, LIVE - KILL));
    roles.extend(std::iter::repeat_n(Role::Normal, SPARES + 48));
    let lab = spawn_lab(roles).await;
    let roots = roots_for(lab.cert);
    let base = format!("https://localhost:{}", lab.port);
    let cfg = barrage_cfg_ahead(
        &base,
        roots,
        BurstShape {
            conns: LIVE,
            spares: SPARES,
            budget: 4,
            stall_ms: 150,
            span_ms: 800,
            spacing_ms: 5,
        },
        14_000,
    );
    let start = cfg.burst_start_ms;
    let report = run_barrage(cfg).await.expect("heavy-32");
    assert_grid(&report, start, 5);
    assert_eq!(report["conns"].as_u64(), Some(LIVE as u64), "{report}");
    let closes = report["closes"].as_u64().unwrap();
    let promotions = report["spare_promotions"].as_u64().unwrap();
    let live_n = report["live_conns"].as_u64().unwrap();
    let gens = report["conn_generations"].as_array().unwrap();
    assert_eq!(gens.len(), LIVE, "{gens:?}");
    for (id, gen) in gens.iter().take(KILL).enumerate() {
        assert!(
            gen.as_u64().unwrap() >= 1,
            "killed slot {id} stayed on gen 0: {gens:?}"
        );
    }
    assert!(
        promotions >= KILL as u64,
        "promotions {promotions} kill {KILL} closes {closes}"
    );
    assert!(closes >= KILL as u64, "closes {closes}");
    assert!(
        live_n >= (LIVE - KILL) as u64,
        "live {live_n} after mass kill"
    );
    assert_eq!(
        live_n,
        LIVE as u64 - closes + promotions,
        "live {live_n} closes {closes} promotions {promotions}"
    );
    let shots = report["shots"].as_array().unwrap();
    let fired: usize = shots
        .iter()
        .filter(|s| {
            let c = s["class"].as_str().unwrap_or("");
            c != "missed" && c != "saturated"
        })
        .count();
    assert!(fired >= 40, "too few fired shots: {fired}");
    let gen1_ok = shots.iter().any(|s| {
        s["conn_gen"].as_u64().unwrap_or(0) >= 1
            && s["class"] != "missed"
            && s["class"] != "saturated"
            && s["class"] != "transport"
    });
    assert!(gen1_ok, "no successful shot on a promoted generation");
    for stat in lab.stats.iter().take(LIVE) {
        assert!(stat.max_in.load(Ordering::Acquire) <= 4, "inflight budget");
    }
    let reason = report["stop_reason"].as_str().unwrap_or("");
    assert_ne!(reason, "majority_dead", "{report}");
    assert_ne!(reason, "min_live", "{report}");
    assert_sits(&report);
    eprintln!(
        "HEAVY32 live={} spares={} kill={} closes={} promotions={} live_conns={} fired={} stop={reason} spare_ready={}",
        LIVE,
        SPARES,
        KILL,
        closes,
        promotions,
        live_n,
        fired,
        report["spare_ready"],
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn late_rank_read_replaces_the_early_zero_over_h2() {
    let _park = test_park();
    for (label, role, slowest_ms, reads) in [
        ("plain", Role::Normal, 400, 2),
        ("dead-conn", Role::KillLatePlace, 2_000, 3),
    ] {
        let lab = spawn_lab(vec![role; 8]).await;
        let place_reads = Arc::clone(&lab.place_reads);
        let roots = roots_for(lab.cert);
        let base = format!("https://localhost:{}", lab.port);
        let dir = std::env::temp_dir().join(format!("late-rank-{label}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let early = dir.join("report.json");
        let mut cfg = barrage_cfg(
            &base,
            roots,
            BurstShape {
                conns: 2,
                spares: 1,
                budget: 4,
                stall_ms: 150,
                span_ms: 100,
                spacing_ms: 20,
            },
        );
        cfg.late_rank = Some(LateRank {
            after_ms: 1_500,
            early_report: Some(early.clone()),
        });
        let report = run_barrage(cfg).await.expect(label);
        let sits = report["sits"].as_array().unwrap();
        assert!(!sits.is_empty(), "{label}: no sit");
        for sit in sits {
            assert_eq!(sit["rank"], 7, "{label}: {sit}");
            assert_eq!(sit["volume_ahead"], 4_200, "{label}: {sit}");
            assert!(sit["reason"].is_null(), "{label}: {sit}");
            assert_eq!(sit["rank_early"], 0, "{label}: {sit}");
            assert_eq!(sit["volume_ahead_early"], 3, "{label}: {sit}");
        }
        let read = &report["rank_read"];
        assert_eq!(read["done"], true, "{label}: {read}");
        assert_eq!(read["ok"], true, "{label}: {read}");
        assert_eq!(read["after_ms"], 1_500);
        let last_shot = report["shots"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|shot| shot["sent_local_ms"].as_i64())
            .max()
            .unwrap();
        assert_eq!(read["last_shot_ms"], last_shot);
        let took = read["read_ms"].as_i64().unwrap() - last_shot;
        assert!((1_500..=1_500 + slowest_ms).contains(&took), "{label}: late read after {took} ms");
        assert_eq!(report["rank_captured"], true);
        // One early read, one late read, and one retry only when the late read died.
        assert_eq!(place_reads.load(Ordering::Acquire), reads, "{label}");

        // What a process killed during the wait leaves behind.
        let before: Value = serde_json::from_str(&std::fs::read_to_string(&early).unwrap()).unwrap();
        assert_eq!(before["rank_read"]["done"], false);
        assert_eq!(before["sits"].as_array().unwrap().len(), sits.len());
        assert_eq!(before["sits"][0]["rank"], 0);
        assert!(before["sits"][0].get("rank_early").is_none());
        assert_eq!(before["shots"], report["shots"]);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
