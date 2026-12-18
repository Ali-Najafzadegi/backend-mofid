//! Fetch + statically link libcurl-impersonate v1.5.2 (curl_cffi 0.15.0).

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

const VERSION: &str = "v1.5.2";
const ARCHIVE: &str = "libcurl-impersonate-v1.5.2.x86_64-linux-gnu.tar.gz";
const URL: &str = "https://github.com/lexiforest/curl-impersonate/releases/download/v1.5.2/libcurl-impersonate-v1.5.2.x86_64-linux-gnu.tar.gz";

fn main() {
    let manifest = PathBuf::from(std::env::var("CARGO_MANIFEST_DIR").unwrap());
    emit_git_describe(&manifest);
    let vendor = manifest.join("vendor");
    let libdir = vendor.join("libcurl-impersonate");
    let archive = vendor.join(ARCHIVE);
    let static_lib = libdir.join("libcurl-impersonate.a");

    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-env-changed=CURL_IMPERSONATE_LIB");
    println!("cargo:rerun-if-changed={}", static_lib.display());
    emit_engine_build(&manifest);

    let lib_path = if let Ok(p) = std::env::var("CURL_IMPERSONATE_LIB") {
        PathBuf::from(p)
    } else {
        if !static_lib.exists() {
            fetch_and_extract(&vendor, &libdir, &archive);
        }
        static_lib.clone()
    };

    if !lib_path.exists() {
        panic!(
            "libcurl-impersonate not found at {}. Need {VERSION} (curl_cffi 0.15.0).",
            lib_path.display()
        );
    }

    let search = lib_path.parent().unwrap_or(Path::new("."));
    println!("cargo:rustc-link-search=native={}", search.display());
    // Fat archive (BoringSSL + nghttp2 + curl). Pull the whole member.
    println!("cargo:rustc-link-arg=-Wl,--whole-archive");
    println!("cargo:rustc-link-arg={}", lib_path.display());
    println!("cargo:rustc-link-arg=-Wl,--no-whole-archive");
    // After the archive: --as-needed + lld drops an earlier -lstdc++ before any
    // C++ symbol is referenced, then __gxx_personality_v0 is undefined.
    println!("cargo:rustc-link-arg=-lstdc++");
    println!("cargo:rustc-link-lib=dylib=pthread");
    println!("cargo:rustc-link-lib=dylib=dl");
    println!("cargo:rustc-link-lib=dylib=m");
}

/// `SARKHATI_GIT_DESCRIBE` = short SHA plus `-dirty` when tracked source differs.
/// Shown by `--version`. Falls back to `unknown` outside a git checkout.
fn emit_git_describe(manifest: &Path) {
    println!("cargo:rerun-if-changed=.git/HEAD");
    println!("cargo:rerun-if-changed=.git/index");
    let sha = git_stdout(manifest, &["rev-parse", "--short=10", "HEAD"]).unwrap_or_else(|| "unknown".into());
    let dirty = git_stdout(
        manifest,
        &[
            "status",
            "--porcelain",
            "--untracked-files=no",
            "--",
            "src",
            "tests",
            "build.rs",
            "Cargo.toml",
        ],
    )
    .map(|s| !s.is_empty())
    .unwrap_or(false);
    let describe = if dirty { format!("{sha}-dirty") } else { sha };
    println!("cargo:rustc-env=SARKHATI_GIT_DESCRIBE={describe}");
}

/// Short git SHA plus `-dirty` when the worktree has uncommitted changes.
/// `scripts/verify_offset_fix.sh` looks for this `engine_build` symbol.
fn emit_engine_build(manifest: &Path) {
    println!("cargo:rerun-if-changed=.git/HEAD");
    println!("cargo:rerun-if-changed=.git/index");
    let sha = git_stdout(manifest, &["rev-parse", "--short", "HEAD"]);
    let build = match sha {
        Some(sha) => {
            let dirty = git_stdout(
                manifest,
                &[
                    "status",
                    "--porcelain",
                    "--untracked-files=no",
                    "--",
                    "src",
                    "tests",
                    "build.rs",
                    "Cargo.toml",
                ],
            )
            .map(|s| !s.trim().is_empty())
            .unwrap_or(false);
            if dirty {
                format!("{sha}-dirty")
            } else {
                sha
            }
        }
        None => "unknown".into(),
    };
    println!("cargo:rustc-env=ENGINE_BUILD={build}");
}

fn git_stdout(manifest: &Path, args: &[&str]) -> Option<String> {
    let out = Command::new("git")
        .args(args)
        .current_dir(manifest)
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8(out.stdout).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() && args.contains(&"rev-parse") {
        return None;
    }
    Some(trimmed.to_string())
}

fn fetch_and_extract(vendor: &Path, libdir: &Path, archive: &Path) {
    fs::create_dir_all(vendor).unwrap();
    if !archive.exists() {
        eprintln!("downloading {URL}");
        let status = Command::new("curl")
            .args(["-L", "--fail", "--retry", "3", "-o"])
            .arg(archive)
            .arg(URL)
            .status()
            .expect("curl must be installed to fetch libcurl-impersonate");
        if !status.success() {
            panic!("failed to download {URL}");
        }
    }
    fs::create_dir_all(libdir).unwrap();
    let status = Command::new("tar")
        .args(["-xzf"])
        .arg(archive)
        .arg("-C")
        .arg(libdir)
        .status()
        .expect("tar");
    if !status.success() {
        panic!("failed to extract {}", archive.display());
    }
}
