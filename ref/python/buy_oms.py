"""Light copies of buy splice + OMS classify + burst windows (no credentials)."""

CDT_SENTINEL = "@@CDT@@"
ORDER_PATH = "/core/api/v2/order"
WINDOW_OFFSETS_MS = (0, 350, 700)
GROUP_STATE_CODES = ("11000", "GroupStateNotAllowError")
TRANSIENT_CODES = ("13021", "OrderIntervalError")


def order_create_datetime(dt) -> str:
    h = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{dt.month}/{dt.day}/{dt.year}, {h}:{dt.minute:02d}:{dt.second:02d} {ampm}"


def is_group_state_error(message: str) -> bool:
    return any(c in message for c in GROUP_STATE_CODES)


def is_transient_oms_error(message: str) -> bool:
    return any(c in message for c in TRANSIENT_CODES)


def is_hard_oms_error(message: str) -> bool:
    if is_transient_oms_error(message) or is_group_state_error(message):
        return False
    return "7002" in message or "7005" in message or "MoneyBalance" in message
