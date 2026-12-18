//! Native FFI for libcurl-impersonate (same symbols curl_cffi binds via cffi).

pub use std::ffi::{c_char, c_int, c_long, c_void};

pub const CURLOPTTYPE_LONG: c_int = 0;
pub const CURLOPTTYPE_OBJECTPOINT: c_int = 10_000;
pub const CURLOPTTYPE_FUNCTIONPOINT: c_int = 20_000;
pub const CURLINFO_LONG: c_int = 0x200000;
pub const CURLINFO_STRING: c_int = 0x100000;
pub const CURLINFO_SLIST: c_int = 0x400000;
pub const CURLINFO_OFF_T: c_int = 0x600000;
pub const CURLINFO_SOCKET: c_int = 0x500000;

pub const CURLOPT_WRITEDATA: c_int = CURLOPTTYPE_OBJECTPOINT + 1;
pub const CURLOPT_URL: c_int = CURLOPTTYPE_OBJECTPOINT + 2;
pub const CURLOPT_WRITEFUNCTION: c_int = CURLOPTTYPE_FUNCTIONPOINT + 11;
pub const CURLOPT_POSTFIELDS: c_int = CURLOPTTYPE_OBJECTPOINT + 15;
pub const CURLOPT_HTTPHEADER: c_int = CURLOPTTYPE_OBJECTPOINT + 23;
pub const CURLOPT_HEADERDATA: c_int = CURLOPTTYPE_OBJECTPOINT + 29;
pub const CURLOPT_CUSTOMREQUEST: c_int = CURLOPTTYPE_OBJECTPOINT + 36;
pub const CURLOPT_POST: c_int = CURLOPTTYPE_LONG + 47;
pub const CURLOPT_FOLLOWLOCATION: c_int = CURLOPTTYPE_LONG + 52;
pub const CURLOPT_POSTFIELDSIZE: c_int = CURLOPTTYPE_LONG + 60;
pub const CURLOPT_SSL_VERIFYPEER: c_int = CURLOPTTYPE_LONG + 64;
pub const CURLOPT_CAINFO: c_int = CURLOPTTYPE_OBJECTPOINT + 65;
pub const CURLOPT_MAXREDIRS: c_int = CURLOPTTYPE_LONG + 68;
pub const CURLOPT_HEADERFUNCTION: c_int = CURLOPTTYPE_FUNCTIONPOINT + 79;
pub const CURLOPT_HTTPGET: c_int = CURLOPTTYPE_LONG + 80;
pub const CURLOPT_SSL_VERIFYHOST: c_int = CURLOPTTYPE_LONG + 81;
pub const CURLOPT_NOSIGNAL: c_int = CURLOPTTYPE_LONG + 99;
pub const CURLOPT_ACCEPT_ENCODING: c_int = CURLOPTTYPE_OBJECTPOINT + 102;
pub const CURLOPT_TCP_NODELAY: c_int = CURLOPTTYPE_LONG + 121;
pub const CURLOPT_COOKIEFILE: c_int = CURLOPTTYPE_OBJECTPOINT + 31;
pub const CURLOPT_COOKIEJAR: c_int = CURLOPTTYPE_OBJECTPOINT + 82;
pub const CURLOPT_COOKIELIST: c_int = CURLOPTTYPE_OBJECTPOINT + 135;
pub const CURLOPT_TIMEOUT_MS: c_int = CURLOPTTYPE_LONG + 155;
pub const CURLOPT_CONNECTTIMEOUT_MS: c_int = CURLOPTTYPE_LONG + 156;
pub const CURLOPT_TCP_KEEPALIVE: c_int = CURLOPTTYPE_LONG + 213;
pub const CURLOPT_TCP_KEEPIDLE: c_int = CURLOPTTYPE_LONG + 214;
pub const CURLOPT_PROXY_CAINFO: c_int = CURLOPTTYPE_OBJECTPOINT + 246;
pub const CURLOPT_ERRORBUFFER: c_int = CURLOPTTYPE_OBJECTPOINT + 10;

pub const CURLINFO_RESPONSE_CODE: c_int = CURLINFO_LONG + 2;
/// How many new connections this transfer created. 0 = reused existing conn.
pub const CURLINFO_NUM_CONNECTS: c_int = CURLINFO_LONG + 55;
pub const CURLINFO_TOTAL_TIME_T: c_int = CURLINFO_OFF_T + 50;
pub const CURLINFO_NAMELOOKUP_TIME_T: c_int = CURLINFO_OFF_T + 51;
pub const CURLINFO_CONNECT_TIME_T: c_int = CURLINFO_OFF_T + 52;
pub const CURLINFO_PRETRANSFER_TIME_T: c_int = CURLINFO_OFF_T + 53;
pub const CURLINFO_STARTTRANSFER_TIME_T: c_int = CURLINFO_OFF_T + 54;
pub const CURLINFO_APPCONNECT_TIME_T: c_int = CURLINFO_OFF_T + 56;
pub const CURLINFO_ACTIVESOCKET: c_int = CURLINFO_SOCKET + 44;
pub const CURLINFO_EFFECTIVE_URL: c_int = CURLINFO_STRING + 1;
pub const CURLINFO_COOKIELIST: c_int = CURLINFO_SLIST + 2;

pub const CURL_GLOBAL_DEFAULT: c_long = 3;
pub const CURL_ERROR_SIZE: usize = 256;

/// Applied last, matching `collector.client.CURL_TCP_OPTIONS`.
pub const TCP_NODELAY: c_long = 1;
pub const TCP_KEEPALIVE: c_long = 1;
pub const TCP_KEEPIDLE: c_long = 30;

#[repr(C)]
pub struct CurlSlist {
    pub data: *mut c_char,
    pub next: *mut CurlSlist,
}

unsafe extern "C" {
    pub fn curl_global_init(flags: c_long) -> c_int;
    pub fn curl_easy_init() -> *mut c_void;
    pub fn curl_easy_cleanup(curl: *mut c_void);
    pub fn curl_easy_reset(curl: *mut c_void);
    pub fn curl_easy_setopt(curl: *mut c_void, option: c_int, ...) -> c_int;
    pub fn curl_easy_perform(curl: *mut c_void) -> c_int;
    pub fn curl_easy_getinfo(curl: *mut c_void, info: c_int, ...) -> c_int;
    pub fn curl_easy_impersonate(
        curl: *mut c_void,
        target: *const c_char,
        default_headers: c_int,
    ) -> c_int;
    pub fn curl_easy_strerror(code: c_int) -> *const c_char;
    pub fn curl_version() -> *const c_char;
    pub fn curl_slist_append(list: *mut CurlSlist, val: *const c_char) -> *mut CurlSlist;
    pub fn curl_slist_free_all(list: *mut CurlSlist);
}

pub unsafe extern "C" fn write_cb(
    ptr: *mut c_char,
    size: usize,
    nmemb: usize,
    userdata: *mut c_void,
) -> usize {
    let n = size.saturating_mul(nmemb);
    if userdata.is_null() || ptr.is_null() {
        return 0;
    }
    let buf = &mut *(userdata as *mut Vec<u8>);
    let slice = std::slice::from_raw_parts(ptr as *const u8, n);
    buf.extend_from_slice(slice);
    n
}
