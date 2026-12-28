"""Codex 额度的规范化与解析。

支持两种来源：

* ``account/rateLimits/read`` 返回的 camelCase 实时快照；
* Codex rollout JSONL 中 ``token_count.rate_limits`` 的 snake_case 历史快照。

Codex 把 5 小时窗口放在 primary、把每周窗口放在 secondary；代码优先按窗口
时长识别，避免服务端交换字段顺序时把两种额度弄反。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def percent_text(value: float | int | None) -> str:
    if value is None:
        return "--"
    number = float(value)
    if abs(number - round(number)) < 0.005:
        return str(int(round(number)))
    return f"{number:.1f}".rstrip("0").rstrip(".")


@dataclass(frozen=True)
class RateWindow:
    used_percent: float
    window_minutes: int | None = None
    resets_at: int | None = None

    @property
    def remaining_percent(self) -> float:
        return max(0.0, min(100.0, 100.0 - self.used_percent))

    @property
    def used_text(self) -> str:
        return percent_text(self.used_percent)

    @property
    def remaining_text(self) -> str:
        return percent_text(self.remaining_percent)

    def to_dict(self) -> dict[str, Any]:
        return {
            "used_percent": self.used_percent,
            "window_minutes": self.window_minutes,
            "resets_at": self.resets_at,
        }


@dataclass(frozen=True)
class QuotaSnapshot:
    five_hour: RateWindow | None
    weekly: RateWindow | None
    ordinary_usage_allowed: bool | None = None
    spend_control_reached: bool | None = None
    rate_limit_reached_type: str | None = None
    plan_type: str | None = None
    limit_id: str | None = "codex"
    source: str = "live"
    fetched_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "five_hour": self.five_hour.to_dict() if self.five_hour else None,
            "weekly": self.weekly.to_dict() if self.weekly else None,
            "ordinary_usage_allowed": self.ordinary_usage_allowed,
            "spend_control_reached": self.spend_control_reached,
            "rate_limit_reached_type": self.rate_limit_reached_type,
            "plan_type": self.plan_type,
            "source": self.source,
        }
        return data


def _window(raw: Any) -> RateWindow | None:
    if not isinstance(raw, dict):
        return None
    used = _as_float(raw.get("usedPercent", raw.get("used_percent")))
    if used is None:
        return None
    minutes = _as_int(raw.get("windowDurationMins", raw.get("window_minutes")))
    resets_at = _as_int(raw.get("resetsAt", raw.get("resets_at")))
    return RateWindow(used_percent=used, window_minutes=minutes, resets_at=resets_at)


def _classify_windows(primary: Any, secondary: Any) -> tuple[RateWindow | None, RateWindow | None]:
    first = _window(primary)
    second = _window(secondary)
    five_hour: RateWindow | None = first
    weekly: RateWindow | None = second

    # 正常情况：primary=300 分钟，secondary=10080 分钟。以下处理边界和交换。
    if first and first.window_minutes == 10080:
        weekly, five_hour = first, second
    elif second and second.window_minutes == 300:
        five_hour, weekly = second, first
    elif first is None and second and second.window_minutes == 300:
        five_hour, weekly = second, None
    elif second is None and first and first.window_minutes == 10080:
        five_hour, weekly = None, first
    elif first and first.window_minutes is not None and first.window_minutes != 300:
        # 非标准套餐：primary 仍是短周期窗口，按“5 小时”展示。
        five_hour = first
    return five_hour, weekly


def _from_snapshot(raw: dict[str, Any], *, source: str, now: float) -> QuotaSnapshot:
    ordinary = raw.get("ordinaryUsageAllowed")
    if not isinstance(ordinary, bool):
        ordinary = None
    spend = raw.get("spendControlReached")
    if not isinstance(spend, bool):
        spend = None
    reached = raw.get("rateLimitReachedType")
    if reached is not None and not isinstance(reached, str):
        reached = str(reached)
    plan = raw.get("planType")
    if plan is not None and not isinstance(plan, str):
        plan = str(plan)
    five_hour, weekly = _classify_windows(raw.get("primary"), raw.get("secondary"))
    return QuotaSnapshot(
        five_hour=five_hour,
        weekly=weekly,
        ordinary_usage_allowed=ordinary,
        spend_control_reached=spend,
        rate_limit_reached_type=reached,
        plan_type=plan,
        limit_id=raw.get("limitId", raw.get("limit_id", "codex")),
        source=source,
        fetched_at=now,
    )


def quota_from_account_response(result: Any, now: float) -> QuotaSnapshot:
    """解析 ``account/rateLimits/read`` 的 result。"""
    if not isinstance(result, dict):
        raise ValueError("额度接口返回的不是对象")
    buckets = result.get("rateLimitsByLimitId")
    bucket: dict[str, Any] | None = None
    if isinstance(buckets, dict):
        candidate = buckets.get("codex")
        if isinstance(candidate, dict) and ("primary" in candidate or "secondary" in candidate):
            bucket = candidate
        elif not result.get("rateLimits"):
            for value in buckets.values():
                if isinstance(value, dict) and ("primary" in value or "secondary" in value):
                    bucket = value
                    break
    if bucket is None:
        top = result.get("rateLimits")
        if isinstance(top, dict):
            bucket = top
    if bucket is None:
        raise ValueError("额度接口没有返回 Codex 额度窗口")
    # ordinaryUsageAllowed / spendControlReached 等是账号级字段，位于 result 顶层；
    # 而 rateLimitsByLimitId.codex 里的同名桶只包含额度窗口和 planType。
    merged = dict(bucket)
    for key in (
        "ordinaryUsageAllowed",
        "spendControlReached",
        "rateLimitReachedType",
        "planType",
        "limitId",
        "limitName",
    ):
        if key not in merged or merged.get(key) is None:
            if result.get(key) is not None:
                merged[key] = result.get(key)
    return _from_snapshot(merged, source="live", now=now)


def quota_from_jsonl_rate_limits(raw: Any, now: float, source: str = "rollout") -> QuotaSnapshot:
    """解析 rollout 记录里的 ``rate_limits``（snake_case）。"""
    if not isinstance(raw, dict):
        raise ValueError("历史额度记录不是对象")
    return _from_snapshot(raw, source=source, now=now)


def quota_from_notification(params: Any, previous: QuotaSnapshot | None, now: float) -> QuotaSnapshot | None:
    """把 ``account/rateLimits/updated`` 通知合并到已有快照。

    额度通知可能是稀疏的，而且权限字段的 ``null`` 不能当成恢复：没有提供窗口就
    沿用旧窗口；缺失的权限字段沿用旧值；显式 null 只有在旧值本来就不阻塞时才
    降级为未知，未知由额度闸门按暂不可发送处理。
    本函数只做保守合并；调度引擎关键判断以完整 ``account/rateLimits/read`` 为准。
    """
    if not isinstance(params, dict):
        return None
    raw = params.get("rateLimits")
    if not isinstance(raw, dict):
        if "primary" in params or "secondary" in params:
            raw = params
        else:
            return None
    new_five, new_weekly = _classify_windows(raw.get("primary"), raw.get("secondary"))
    five = new_five if new_five is not None else (previous.five_hour if previous else None)
    weekly = new_weekly if new_weekly is not None else (previous.weekly if previous else None)

    if "ordinaryUsageAllowed" in raw:
        ordinary_value = raw.get("ordinaryUsageAllowed")
        if isinstance(ordinary_value, bool):
            ordinary = ordinary_value
        elif previous is not None and previous.ordinary_usage_allowed is False:
            ordinary = False
        else:
            ordinary = None  # 显式 null：即使之前是 True 也降级为未知并暂停发送
    else:
        ordinary = previous.ordinary_usage_allowed if previous is not None else None

    if "spendControlReached" in raw:
        spend_value = raw.get("spendControlReached")
        if isinstance(spend_value, bool):
            spend = spend_value
        elif previous is not None and previous.spend_control_reached is True:
            spend = True  # 稀疏通知的 null 不能清掉已知的花费控制阻塞
        else:
            spend = None
    else:
        spend = previous.spend_control_reached if previous is not None else None

    if "rateLimitReachedType" in raw:
        reached_value = raw.get("rateLimitReachedType")
        if reached_value:
            reached = str(reached_value)
        elif previous is not None and previous.rate_limit_reached_type:
            reached = previous.rate_limit_reached_type
        else:
            reached = None
    else:
        reached = previous.rate_limit_reached_type if previous is not None else None

    plan_value = raw.get("planType")
    plan = str(plan_value) if plan_value is not None else (previous.plan_type if previous is not None else None)
    limit_id = raw.get("limitId", raw.get("limit_id"))
    if limit_id is None and previous is not None:
        limit_id = previous.limit_id
    return QuotaSnapshot(
        five_hour=five,
        weekly=weekly,
        ordinary_usage_allowed=ordinary,
        spend_control_reached=spend,
        rate_limit_reached_type=reached,
        plan_type=plan,
        limit_id=limit_id or "codex",
        source="live",
        fetched_at=now,
    )
