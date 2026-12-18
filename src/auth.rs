//! Read a session Python already wrote. This module never opens `.env`.
//!
//! Accepts:
//! - sidecar `{ "access_token", "expires_at", "cookies"? }` (unix ms)
//! - `collector.session_store.SessionState` (`tokens.access_token`,
//!   `variables.expires_in` / `token_obtained_at`, `cookies`)
//!
//! Do not log `access_token` or cookie values.

use serde_json::Value;
use std::collections::HashMap;
use std::fs;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

const VALID_SKEW_MS: u64 = 60_000;
pub const DEFAULT_ORIGIN: &str = "https://d.easytrader.ir";
pub const DEFAULT_REFERER: &str = "https://d.easytrader.ir/";

#[derive(Debug)]
pub enum AuthError {
    Io(std::io::Error),
    Json(serde_json::Error),
    MissingToken,
}

impl std::fmt::Display for AuthError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            AuthError::Io(e) => write!(f, "auth cache io: {e}"),
            AuthError::Json(e) => write!(f, "auth cache json: {e}"),
            AuthError::MissingToken => write!(f, "no access_token in cache"),
        }
    }
}

impl std::error::Error for AuthError {}

impl From<std::io::Error> for AuthError {
    fn from(e: std::io::Error) -> Self {
        AuthError::Io(e)
    }
}

impl From<serde_json::Error> for AuthError {
    fn from(e: serde_json::Error) -> Self {
        AuthError::Json(e)
    }
}

/// Python `latest.json` plus optional sidecar `{access_token, expires_at}`.
#[derive(Clone)]
pub struct SessionCache {
    pub access_token: String,
    /// Unix epoch milliseconds.
    pub expires_at: u64,
    pub cookies: HashMap<String, String>,
    pub origin: String,
    pub referer: String,
}

/// Back-compat name used by the CLI and tests.
pub type AuthToken = SessionCache;

impl Default for SessionCache {
    fn default() -> Self {
        Self {
            access_token: String::new(),
            expires_at: 0,
            cookies: HashMap::new(),
            origin: DEFAULT_ORIGIN.to_string(),
            referer: DEFAULT_REFERER.to_string(),
        }
    }
}

impl std::fmt::Debug for SessionCache {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SessionCache")
            .field("access_token", &"<redacted>")
            .field("expires_at", &self.expires_at)
            .field("cookies", &self.cookies.len())
            .field("origin", &self.origin)
            .field("referer", &self.referer)
            .finish()
    }
}

impl SessionCache {
    pub fn from_python_cache(path: &Path) -> Result<Self, AuthError> {
        Self::from_cache(path)
    }

    /// Read a cache file Python (or a sidecar writer) already produced.
    pub fn from_cache(path: &Path) -> Result<Self, AuthError> {
        let json = fs::read_to_string(path)?;
        let val: Value = serde_json::from_str(&json)?;
        let access_token = extract_access_token(&val).ok_or(AuthError::MissingToken)?;
        Ok(Self {
            access_token,
            expires_at: extract_expires_at_ms(&val),
            cookies: extract_cookies(&val),
            origin: DEFAULT_ORIGIN.to_string(),
            referer: DEFAULT_REFERER.to_string(),
        })
    }

    pub fn is_valid(&self) -> bool {
        let now_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_millis() as u64;
        self.expires_at > now_ms + VALID_SKEW_MS
    }

    pub fn cookie_header(&self) -> String {
        let mut parts: Vec<(&String, &String)> = self
            .cookies
            .iter()
            .filter(|(_, v)| !v.is_empty())
            .collect();
        parts.sort_by(|a, b| a.0.cmp(b.0));
        parts
            .into_iter()
            .map(|(k, v)| format!("{k}={v}"))
            .collect::<Vec<_>>()
            .join("; ")
    }

    /// Authorization + Origin/Referer + Cookie. Values stay off logs.
    pub fn request_headers(&self) -> Vec<(String, String)> {
        let mut h = vec![
            (
                "Authorization".into(),
                format!("Bearer {}", self.access_token),
            ),
            ("Origin".into(), self.origin.clone()),
            ("Referer".into(), self.referer.clone()),
        ];
        let cookie = self.cookie_header();
        if !cookie.is_empty() {
            h.push(("Cookie".into(), cookie));
        }
        h
    }
}

fn as_u64_flex(v: &Value) -> Option<u64> {
    v.as_u64()
        .or_else(|| v.as_i64().map(|x| x.max(0) as u64))
        .or_else(|| v.as_f64().map(|x| x.max(0.0) as u64))
}

fn extract_access_token(val: &Value) -> Option<String> {
    val.get("access_token")
        .and_then(|x| x.as_str())
        .or_else(|| val.pointer("/tokens/access_token").and_then(|x| x.as_str()))
        .or_else(|| val.get("token").and_then(|x| x.as_str()))
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
}

fn extract_cookies(val: &Value) -> HashMap<String, String> {
    let Some(obj) = val.get("cookies").and_then(|c| c.as_object()) else {
        return HashMap::new();
    };
    obj.iter()
        .filter_map(|(k, v)| {
            let s = v.as_str()?.to_string();
            if s.is_empty() {
                None
            } else {
                Some((k.clone(), s))
            }
        })
        .collect()
}

fn extract_expires_at_ms(val: &Value) -> u64 {
    if let Some(ms) = val.get("expires_at").and_then(as_u64_flex) {
        return if ms > 1_000_000_000_000 {
            ms
        } else if ms > 1_000_000_000 {
            ms.saturating_mul(1000)
        } else {
            ms
        };
    }
    let expires_in_s = val
        .pointer("/variables/expires_in")
        .and_then(as_u64_flex)
        .or_else(|| val.get("expires_in").and_then(as_u64_flex))
        .unwrap_or(0);
    let obtained_s = val
        .pointer("/variables/token_obtained_at")
        .and_then(|x| x.as_f64().or_else(|| as_u64_flex(x).map(|n| n as f64)))
        .unwrap_or(0.0);
    if obtained_s > 0.0 && expires_in_s > 0 {
        return (obtained_s as u64).saturating_mul(1000) + expires_in_s.saturating_mul(1000);
    }
    if expires_in_s > 0 {
        if let Some(updated) = val.get("updated_at").and_then(|x| x.as_str()) {
            if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(updated) {
                return dt.timestamp_millis() as u64 + expires_in_s.saturating_mul(1000);
            }
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn test_token_cache_read() {
        let tmp = tempfile::NamedTempFile::new().unwrap();
        serde_json::to_writer(
            &tmp,
            &json!({
                "access_token": "test_token_123",
                "expires_at": u64::MAX,
            }),
        )
        .unwrap();
        let auth = SessionCache::from_python_cache(tmp.path()).unwrap();
        assert_eq!(auth.access_token, "test_token_123");
        assert!(auth.is_valid());
        assert!(auth.cookies.is_empty());
        assert_eq!(auth.origin, DEFAULT_ORIGIN);
    }

    #[test]
    fn python_session_shape_with_cookies() {
        let tmp = tempfile::NamedTempFile::new().unwrap();
        serde_json::to_writer(
            &tmp,
            &json!({
                "cookies": { "sid": "mock-cookie", "other": "x" },
                "tokens": { "access_token": "sess-token" },
                "variables": {
                    "expires_in": 43200,
                    "token_obtained_at": 4_000_000_000.0
                },
                "updated_at": "2026-09-18T12:00:00+00:00"
            }),
        )
        .unwrap();
        let auth = SessionCache::from_cache(tmp.path()).unwrap();
        assert_eq!(auth.access_token, "sess-token");
        assert!(auth.expires_at > 4_000_000_000_000);
        assert!(auth.is_valid());
        assert_eq!(auth.cookies.len(), 2);
        let hdr = auth.cookie_header();
        assert!(hdr.contains("sid=mock-cookie"));
        assert!(hdr.contains("other=x"));
        let dbg = format!("{auth:?}");
        assert!(!dbg.contains("mock-cookie"), "{dbg}");
        assert!(!dbg.contains("sess-token"), "{dbg}");
    }

    #[test]
    fn expired_token_is_invalid() {
        let auth = SessionCache {
            access_token: "x".into(),
            expires_at: 1,
            ..Default::default()
        };
        assert!(!auth.is_valid());
    }
}
