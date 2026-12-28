"""北京时间与界面倒计时工具。

北京时间固定为 UTC+08:00，不使用夏令时，因此不依赖 Windows 上可能缺失的
IANA 时区数据库。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

BJT = timezone(timedelta(hours=8), "北京时间")


def now_ts() -> float:
    return datetime.now(tz=BJT).timestamp()


def from_ts(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=BJT)


def fmt_bjt(ts: float | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if ts is None:
        return "--"
    return from_ts(ts).strftime(fmt)


def fmt_clock(ts: float | None) -> str:
    return fmt_bjt(ts, "%H:%M:%S")


def fmt_duration(seconds: float | None, *, ceil: bool = True) -> str:
    """把秒数格式化成 HH:MM:SS（超过一天时显示“N天 HH:MM:SS”）。"""
    if seconds is None:
        return "--:--:--"
    total = max(0, int(math.ceil(seconds) if ceil else math.floor(seconds)))
    days, total = divmod(total, 86400)
    hours, total = divmod(total, 3600)
    minutes, secs = divmod(total, 60)
    if days:
        return f"{days}天 {hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def parse_bjt_fields(date_text: str, time_text: str) -> float:
    """解析北京时间的日期和 24 小时制时间，返回 UTC 时间戳。

    接受 ``YYYY-MM-DD`` / ``YYYY/MM/DD`` 以及 ``HH:MM`` / ``HH:MM:SS``。
    """
    date_text = date_text.strip().replace("/", "-")
    time_text = time_text.strip().replace("：", ":")
    value = datetime.strptime(f"{date_text} {time_text}", "%Y-%m-%d %H:%M" if time_text.count(":") == 1 else "%Y-%m-%d %H:%M:%S")
    return value.replace(tzinfo=BJT).timestamp()


def default_stop_at(now: float | None = None, hours: float = 8.0) -> float:
    """首次启动时的建议结束时间：从现在起若干小时，秒数归零。"""
    now = now_ts() if now is None else now
    value = from_ts(now + hours * 3600).replace(second=0, microsecond=0)
    return value.timestamp()


def stop_fields(ts: float) -> tuple[str, str]:
    value = from_ts(ts)
    return value.strftime("%Y-%m-%d"), value.strftime("%H:%M")


def remaining(ts: float | None, now: float | None = None) -> float | None:
    if ts is None:
        return None
    return ts - (now_ts() if now is None else now)

