"""One civil-time setting per workspace. Async jobs and thread workers inherit the right context."""
from contextvars import ContextVar
from functools import wraps
from inspect import iscoroutinefunction
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT = ZoneInfo("Europe/London")
_CURRENT = ContextVar("companion_clock", default=DEFAULT)


def resolve(name):
    key = name.strip()
    if not key:
        from PySide6.QtCore import QTimeZone

        key = bytes(QTimeZone.systemTimeZoneId()).decode("ascii", "replace") or "UTC"
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f"无法识别时区 {key}。请输入 IANA 时区名称，例如 Europe/London。") from error


def zone():
    return _CURRENT.get()


def time_label():
    key = zone().key
    return "伦敦时间" if key == "Europe/London" else key + " 时间"


def bound(tz, callback):
    """Set the zone when the callback runs, even on a different task, without changing system time."""
    if iscoroutinefunction(callback):
        @wraps(callback)
        async def call(*args, **kwargs):
            token = _CURRENT.set(tz)
            try:
                return await callback(*args, **kwargs)
            finally:
                _CURRENT.reset(token)
    else:
        @wraps(callback)
        def call(*args, **kwargs):
            token = _CURRENT.set(tz)
            try:
                return callback(*args, **kwargs)
            finally:
                _CURRENT.reset(token)
    return call


def localized(fn):
    @wraps(fn)
    def run(owner, /, *args, **kwargs):
        ws = getattr(owner, "ws", owner)
        return bound(ws.zone, fn)(owner, *args, **kwargs)
    return run
