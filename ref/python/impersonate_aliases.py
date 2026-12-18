"""curl_cffi 0.15.0 alias map (light copy). Rust: src/impersonate.rs."""

DEFAULT_CHROME = "chrome146"
REAL_TARGET_MAP = {
    "chrome": "chrome146",
    "edge": "edge101",
    "safari": "safari2601",
    "safari_ios": "safari260_ios",
    "safari_beta": "safari2601",
    "safari_ios_beta": "safari260_ios",
    "chrome_android": "chrome131_android",
    "firefox": "firefox147",
    "tor": "tor145",
}


def normalize_browser_type(item: str) -> str:
    return REAL_TARGET_MAP.get(item, item)
