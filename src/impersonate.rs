//! Alias map locked to this repo's curl_cffi 0.15.0 (`requests/impersonate.py`).
//!
//! `impersonate="chrome"` is a rolling alias. Native libcurl wants the
//! versioned target (`chrome146` on 0.15.0).

pub const DEFAULT_ALIAS: &str = "chrome";
pub const DEFAULT_CHROME: &str = "chrome146";
pub const DEFAULT_EDGE: &str = "edge101";
pub const DEFAULT_SAFARI: &str = "safari2601";
pub const DEFAULT_SAFARI_IOS: &str = "safari260_ios";
pub const DEFAULT_CHROME_ANDROID: &str = "chrome131_android";
pub const DEFAULT_FIREFOX: &str = "firefox147";
pub const DEFAULT_TOR: &str = "tor145";

/// Resolve curl_cffi aliases the same way `normalize_browser_type` does.
pub fn resolve_impersonate_target(alias: &str) -> &str {
    match alias {
        "chrome" => DEFAULT_CHROME,
        "edge" => DEFAULT_EDGE,
        "safari" | "safari_beta" => DEFAULT_SAFARI,
        "safari_ios" | "safari_ios_beta" => DEFAULT_SAFARI_IOS,
        "chrome_android" => DEFAULT_CHROME_ANDROID,
        "firefox" => DEFAULT_FIREFOX,
        "tor" => DEFAULT_TOR,
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn chrome_alias_is_chrome146() {
        assert_eq!(resolve_impersonate_target("chrome"), "chrome146");
        assert_eq!(resolve_impersonate_target("chrome146"), "chrome146");
        assert_eq!(resolve_impersonate_target(DEFAULT_ALIAS), DEFAULT_CHROME);
    }
}
