"""自动续做调度引擎。

这里不依赖 Tkinter，所有等待都可以被暂停/停止唤醒，并通过 emit 回调向界面
报告状态。关键规则：

* 每次发送前都读取实时额度；5 小时窗口耗尽只等待，不自动结束；
* 周可用额度从低于 100% 恢复为 100%（或周窗口推进到下一周期）时结束；
* 到用户指定的北京时间立即结束并中断当前轮；
* 暂停不会打断当前轮；停止、固定截止、周额度恢复会中断当前轮。
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from .arbiter import TaskArbiter
from .codex_client import (
    CodexClient,
    CodexConnectionError,
    CodexError,
    CodexEventGapError,
    CodexRequestCancelled,
    CodexRPCError,
    CodexTimeoutError,
)
from .quota import QuotaSnapshot, RateWindow
from .timeutil import fmt_bjt

QUOTA_POLL_SECONDS = 30.0
ACTIVE_QUOTA_POLL_SECONDS = 20.0
RESET_GRACE_SECONDS = 2.0
INTERRUPT_CONFIRM_SECONDS = 12.0

ACTIVE_STATES = {
    "starting",
    "running",
    "interval",
    "waiting_quota",
    "waiting_retry",
    "pausing",
    "stopping",
    "paused",
}
TERMINAL_STATES = {"ended", "stopped", "error"}


@dataclass(frozen=True)
class RunConfig:
    thread_id: str
    thread_title: str
    cwd: str
    prompt: str
    interval_seconds: int
    stop_at: float | None
    stop_on_weekly_full: bool
    autonomous_no_approval: bool
    mode: str = "goal"


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    code: str
    reset_at: float | None = None


def evaluate_gate(
    quota: QuotaSnapshot | None,
    weekly_required: bool,
    *,
    hold_until: float | None = None,
    now: float | None = None,
) -> GateDecision:
    """判断现在是否允许发送下一轮。

    任何无法确认额度安全的情况都返回不允许，宁可等待也不盲目发送。
    """
    if quota is None:
        return GateDecision(False, "missing")
    five = quota.five_hour
    weekly = quota.weekly
    if five is None:
        return GateDecision(False, "missing_five_hour")
    if (
        quota.limit_id != "codex" or five.window_minutes != 300
        or (weekly is not None and weekly.window_minutes != 10080)
        or any(not math.isfinite(w.used_percent) or not 0 <= w.used_percent <= 100
               for w in (five, weekly) if w is not None)
    ):
        return GateDecision(False, "unexpected_quota")
    primary_reset = float(five.resets_at) if five.resets_at is not None else None
    weekly_reset = float(weekly.resets_at) if weekly is not None and weekly.resets_at is not None else None
    if quota.ordinary_usage_allowed is not True:
        # null 表示后端没有确认普通额度可用，不能从 usedPercent 推断已经恢复。
        code = "usage_not_allowed" if quota.ordinary_usage_allowed is False else "usage_unavailable"
        return GateDecision(False, code, primary_reset or weekly_reset)
    if weekly_required and weekly is None:
        return GateDecision(False, "missing_weekly")
    if weekly is not None and weekly.used_percent >= 100.0:
        return GateDecision(False, "weekly_exhausted", weekly_reset)
    if five.used_percent >= 100.0:
        return GateDecision(False, "five_hour_exhausted", primary_reset)
    if quota.rate_limit_reached_type:
        return GateDecision(False, "rate_limit_reached", primary_reset or weekly_reset)
    if quota.spend_control_reached is True:
        return GateDecision(False, "spend_control", primary_reset or weekly_reset)
    if quota.spend_control_reached is not False:
        # 只有后端明确报告 spendControlReached=false 才放行；未知同样不发送。
        return GateDecision(False, "spend_control_unknown", primary_reset or weekly_reset)
    if hold_until is not None and now is not None and now < hold_until:
        return GateDecision(False, "rate_error_hold", hold_until)
    return GateDecision(True, "allow")


class WeeklyStopTracker:
    """记录周额度是否曾被动用，检测“恢复到 100%”的结束指标。

    如果任务开始时周可用额度已经是 100%，不能立刻结束；一旦观察到周额度被消耗
    过，再回到 100% 就结束。即使消耗比例一直四舍五入为 0，只要服务端把
    ``resetsAt`` 推进到下一个周期且周可用为 100%，也会结束。
    """

    def __init__(self) -> None:
        self.baseline_resets_at: int | None = None
        self.seen_consumption = False
        self.restored = False
        self.spent_week_end: int | None = None

    def observe(self, weekly: RateWindow | None, now: float | None = None) -> bool:
        if weekly is None:
            return self.restored
        if self.baseline_resets_at is None and weekly.resets_at is not None:
            self.baseline_resets_at = int(weekly.resets_at)
        if (now is not None and self.spent_week_end is not None and now >= self.spent_week_end
                and weekly.resets_at is not None and weekly.resets_at > self.spent_week_end + 86400):
            # 周边界刚过时别的客户端可能已经使用了新周额度，不能要求恰好读到 0%。
            self.restored = True
        if weekly.used_percent > 0:
            self.seen_consumption = True
            if self.spent_week_end is None and weekly.resets_at:
                self.spent_week_end = weekly.resets_at
        if self.restored:
            return True
        if weekly.used_percent <= 0 and self.seen_consumption:
            self.restored = True
        elif (
            weekly.used_percent <= 0
            and self.baseline_resets_at is not None
            and weekly.resets_at is not None
            and int(weekly.resets_at) > self.baseline_resets_at + 60
            and (now is None or now >= self.baseline_resets_at)
        ):
            self.restored = True
        return self.restored


class _RunTerminated(Exception):
    def __init__(self, state: str, reason_code: str, message: str, **extra: Any):
        super().__init__(message)
        self.state = state
        self.reason_code = reason_code
        self.message = message
        self.extra = extra


class _FatalRunError(Exception):
    def __init__(self, reason_code: str, message: str, **extra: Any):
        super().__init__(message)
        self.reason_code = reason_code
        self.message = message
        self.extra = extra


QUOTA_TRANSIENT_CODES = {
    "usagelimitexceeded",
    "ratelimitexceeded",
    "apikeyspendlimitexceeded",
    "projectspendlimitexceeded",
    "organizationspendlimitexceeded",
    "gatewayspendlimitexceeded",
}
TRANSIENT_ERROR_CODES = {
    "serveroverloaded",
    "internalservererror",
    "flexunavailable",
    "other",
    "httpconnectionfailed",
    "responsestreamconnectionfailed",
    "responsestreamdisconnected",
    "responsetoomanyfailedattempts",
    "responseStreamConnectionFailed".lower(),
}


def _normalize_error_code(error: dict[str, Any]) -> tuple[str | None, int | None]:
    info = error.get("codexErrorInfo")
    status: int | None = None
    code: str | None = None
    if isinstance(info, str):
        code = info.lower()
    elif isinstance(info, dict):
        if info:
            key = next(iter(info))
            code = str(key).lower()
            nested = info.get(key)
            if isinstance(nested, dict):
                for name in ("httpStatusCode", "http_status_code"):
                    value = nested.get(name)
                    if isinstance(value, int):
                        status = value
    message = str(error.get("message") or "")
    lowered = message.lower()
    if status is None:
        for candidate in (429, 401, 403, 500, 502, 503, 504):
            if str(candidate) in lowered:
                status = candidate
                break
    return code, status


def classify_turn_error(error: dict[str, Any] | None) -> str:
    """返回 quota / auth / context / transient / fatal 之一。"""
    if not isinstance(error, dict):
        return "transient"
    code, status = _normalize_error_code(error)
    message = str(error.get("message") or "").lower()
    if code in QUOTA_TRANSIENT_CODES or status == 429 or any(
        token in message
        for token in ("usage limit", "rate limit", "too many requests", "quota exceeded", "额度已用完", "额度用尽")
    ):
        return "quota"
    if code == "unauthorized" or status in (401, 403) or "not logged in" in message or "unauthorized" in message:
        return "auth"
    if code == "contextwindowexceeded" or "context window" in message:
        return "context"
    if code in TRANSIENT_ERROR_CODES:
        return "transient"
    if code is None and not error.get("codexErrorInfo"):
        return "transient"
    return "fatal"


def _error_summary(error: dict[str, Any] | None) -> str:
    if not isinstance(error, dict):
        return "未知错误"
    message = " ".join(str(error.get("message") or "").split())
    info = error.get("codexErrorInfo")
    extra = ""
    if isinstance(info, str):
        extra = info
    elif isinstance(info, dict) and info:
        extra = str(next(iter(info)))
    if extra and extra.lower() not in message.lower():
        message = f"{extra}: {message}" if message else extra
    return message[:500] or "未知错误"


def gate_message(decision: GateDecision, now: float) -> str:
    code = decision.code
    if code == "unexpected_quota":
        return "额度分组、窗口时长或用量异常，暂停发送并等待有效的 Codex 额度。"
    if code == "five_hour_exhausted":
        when = fmt_bjt(decision.reset_at, "%m-%d %H:%M:%S") if decision.reset_at else "等待服务端刷新"
        return f"5 小时额度已用完，已停止发送；预计北京时间 {when} 刷新。"
    if code == "weekly_exhausted":
        when = fmt_bjt(decision.reset_at, "%m-%d %H:%M:%S") if decision.reset_at else "等待服务端刷新"
        return f"周额度已用完，已停止发送；预计北京时间 {when} 刷新。"
    if code == "rate_error_hold":
        when = fmt_bjt(decision.reset_at, "%H:%M:%S") if decision.reset_at else "稍后"
        return f"Codex 刚刚报告额度受限，暂不重试；将在北京时间 {when} 后重新检查额度。"
    if code == "usage_not_allowed":
        return "账号暂时不能使用普通额度，已停止发送；等待额度刷新后自动重新检查。"
    if code == "usage_unavailable":
        return "Codex 暂未确认账号可以使用普通额度（状态未知），为安全起见已停止发送并等待重新确认。"
    if code == "spend_control":
        return "已触达花费控制上限，已停止发送；等待额度状态恢复。"
    if code == "spend_control_unknown":
        return "Codex 暂未确认花费控制状态，为安全起见已停止发送并等待重新确认。"
    if code == "rate_limit_reached":
        return "Codex 返回了额度受限状态，已停止发送；等待刷新后自动重试。"
    if code == "missing_weekly":
        return "没有读到周额度，无法执行周额度结束条件；暂不发送，稍后重试。"
    if code == "missing_five_hour":
        return "没有读到 5 小时额度，为安全起见暂不发送；稍后重试。"
    return "暂时无法确认可用额度，暂不发送新消息；稍后自动重试。"


def _probe_delay(decision: GateDecision, now: float) -> float:
    delay = QUOTA_POLL_SECONDS
    if decision.reset_at is not None:
        until = decision.reset_at + RESET_GRACE_SECONDS - now
        if until > 0:
            delay = min(delay, max(1.0, until))
        else:
            delay = min(delay, 10.0)
    return delay


def _extract_agent_excerpt(turn: dict[str, Any], limit: int = 520) -> str:
    items = turn.get("items")
    if not isinstance(items, list):
        return ""
    for item in reversed(items):
        if isinstance(item, dict) and item.get("type") == "agentMessage":
            text = " ".join(str(item.get("text") or "").split())
            if text:
                return text[: limit - 1] + "…" if len(text) > limit else text
    return ""


class ContinueEngine:
    def __init__(
        self,
        client: CodexClient,
        config: RunConfig,
        emit: Callable[[dict[str, Any]], None],
        *,
        now_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.monotonic,
        arbiter: TaskArbiter | None = None,
    ):
        self.client = client
        self.config = config
        self._emit_cb = emit
        self._now = now_fn
        self._mono = mono_fn
        self._arbiter = arbiter
        self._cv = threading.Condition()
        self._thread: threading.Thread | None = None
        self._started = False
        self._finished = False
        self._stop_requested = False
        self._pause_requested = False
        self._paused = False
        self._state = "idle"
        self._state_message = ""
        self._event_cursor = 0
        self._last_quota: QuotaSnapshot | None = None
        self._weekly = WeeklyStopTracker()
        self._quota_hold_until: float | None = None
        self._thread_resumed = False
        self._thread_system_error = False
        self._original_approval_policy: Any = None
        self._approval_change_notified = False
        self._active_turn_id: str | None = None
        self._turn_unresolved = False
        self._active_turn_started_at: float | None = None
        self._turn_seq = 0
        self._completed_turns = 0
        self._consecutive_failures = 0
        self._last_throttle: dict[str, tuple[float, float]] = {}
        self._pause_announced = False
        self._last_error: str | None = None

    # ------------------------------------------------------------------ public
    def start(self) -> None:
        with self._cv:
            if self._started:
                raise RuntimeError("引擎只能启动一次")
            self._started = True
        if self._arbiter is not None:
            self._arbiter.begin_continuation()
        self._thread = threading.Thread(target=self._run_guard, name="codex-continue-engine", daemon=True)
        try:
            self._thread.start()
        except Exception:
            if self._arbiter is not None:
                self._arbiter.end_continuation()
            raise

    def run_blocking(self) -> None:
        """同步运行（测试使用，界面应调用 start）。"""
        with self._cv:
            if self._started:
                raise RuntimeError("引擎只能启动一次")
            self._started = True
        if self._arbiter is not None:
            self._arbiter.begin_continuation()
        self._run_guard()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    @property
    def finished(self) -> bool:
        with self._cv:
            return self._finished

    @property
    def state(self) -> str:
        with self._cv:
            return self._state

    @property
    def completed_turns(self) -> int:
        return self._completed_turns

    def request_pause(self) -> None:
        with self._cv:
            if not self._finished and not self._paused and not self._stop_requested:
                self._pause_requested = True
                self._cv.notify_all()

    def resume(self) -> None:
        with self._cv:
            if self._paused and not self._stop_requested:
                self._paused = False
                self._pause_requested = False
                self._cv.notify_all()

    def request_stop(self) -> None:
        with self._cv:
            if self._finished:
                return
            self._stop_requested = True
            self._paused = False
            self._pause_requested = False
            self._cv.notify_all()

    # ------------------------------------------------------------------ emit
    def _emit(self, event: dict[str, Any]) -> None:
        event.setdefault("at", self._now())
        try:
            self._emit_cb(event)
        except Exception:
            pass

    def _set_state(self, state: str, message: str, **extra: Any) -> None:
        with self._cv:
            self._state = state
            self._state_message = message
        event = {"type": "state", "state": state, "message": message}
        event.update(extra)
        self._emit(event)

    def _log(self, message: str, level: str = "info", **extra: Any) -> None:
        event = {"type": "log", "level": level, "message": message}
        event.update(extra)
        self._emit(event)

    def _log_throttled(self, key: str, message: str, level: str = "warning", interval: float = 60.0) -> None:
        now_m = self._mono()
        previous = self._last_throttle.get(key)
        if previous is not None and previous[0] == message and now_m - previous[1] < interval:
            return
        self._last_throttle[key] = (message, now_m)
        self._log(message, level)

    def _emit_quota(self) -> None:
        if self._last_quota is not None:
            self._emit({"type": "quota", "quota": self._last_quota})

    def _observe_quota(self, quota: QuotaSnapshot) -> bool:
        self._last_quota = quota
        if evaluate_gate(quota, True).code in ("unexpected_quota", "missing_five_hour"):
            return self._weekly.restored
        return self._weekly.observe(quota.weekly, now=self._now())

    def _week_due(self) -> bool:
        end = self._weekly.spent_week_end
        return bool(self.config.stop_on_weekly_full and end is not None and self._now() >= end)

    def _quota_probe_delay(self, default: float) -> float:
        """在不晚于周额度预计重置点（加宽限）+2 秒时主动探测一次。

        这样即使正在跑一轮很长的任务或暂停、间隔等待，周额度恢复到 100% 也能
        被及时发现并停止，而不必等满一个 20/30 秒轮询周期。
        """
        if not self.config.stop_on_weekly_full or self._last_quota is None:
            return default
        weekly = self._last_quota.weekly
        if weekly is None or weekly.resets_at is None:
            return default
        now = self._now()
        until = float(weekly.resets_at) + RESET_GRACE_SECONDS - now
        if until > 0:
            return min(default, max(1.0, until))
        # 预计重置时刻已过但服务端快照仍是旧周期：密集探测直到拿到新数据。
        if now - float(weekly.resets_at) < 180.0:
            return min(default, 5.0)
        return default

    def _waiting_probe_delay(self, decision: GateDecision, now: float) -> float:
        return self._quota_probe_delay(_probe_delay(decision, now))

    # ------------------------------------------------------------------ controls
    def _is_stopped(self) -> bool:
        with self._cv:
            return self._stop_requested

    def _is_pause_requested(self) -> bool:
        with self._cv:
            return self._pause_requested

    def _control_cancel_requested(self) -> bool:
        """额度读取等待期间若出现了必须立即处理的停止/截止条件，就放弃等待响应。"""
        if self._is_stopped():
            return True
        deadline = self.config.stop_at
        if deadline is not None and self._now() >= deadline:
            return True
        return bool(self.config.stop_on_weekly_full and self._weekly.restored)

    def _raise_if_control_cancelled(self) -> None:
        """读取被主动取消后，抛出对应的停止/截止终态。"""
        self._raise_if_stopped()
        self._check_fixed_deadline()
        self._check_weekly_full()

    def _raise_if_stopped(self) -> None:
        if self._is_stopped():
            raise _RunTerminated("stopped", "manual_stop", "已手动停止，未再发送新消息。")

    def _pause_if_requested(self) -> bool:
        """在安全的等待点进入暂停；返回 True 表示确实暂停过且现已恢复。"""
        self._raise_if_stopped()
        with self._cv:
            if not self._pause_requested or self._paused:
                return False
            self._paused = True
            self._pause_requested = False
        self._pause_announced = False
        self._set_state("paused", "已暂停。点击“继续”恢复；到达结束条件时仍会自动结束任务。")
        self._log("任务已暂停。", "info")
        self._wait_while_paused()
        self._log("已从暂停恢复。", "info")
        return True

    def _wait_while_paused(self) -> None:
        next_quota_check = self._mono() + self._quota_probe_delay(30.0)
        while True:
            self._raise_if_stopped()
            with self._cv:
                if not self._paused:
                    return
            self._check_fixed_deadline()
            self._check_weekly_full()
            mono = self._mono()
            if self.config.stop_on_weekly_full and mono >= next_quota_check:
                next_quota_check = mono + self._quota_probe_delay(30.0)
                self._read_quota_while_idle()
                self._weekly_check_point()
            self._pump_events(0.25)
            self._weekly_check_point()
            with self._cv:
                if self._paused and not self._stop_requested:
                    self._cv.wait(timeout=0.1)

    # ------------------------------------------------------------------ guard
    def _run_guard(self) -> None:
        final_state = "error"
        final_reason = "unexpected"
        final_message = "发生未知错误。"
        final_extra: dict[str, Any] = {}
        try:
            self._run()
        except _RunTerminated as exc:
            final_state, final_reason, final_message, final_extra = exc.state, exc.reason_code, exc.message, exc.extra
        except _FatalRunError as exc:
            final_state, final_reason, final_message, final_extra = "error", exc.reason_code, exc.message, exc.extra
        except Exception as exc:  # 保证界面总能收到终态
            final_state = "error"
            final_reason = "unexpected"
            final_message = f"程序内部错误：{type(exc).__name__}: {exc}"
            final_extra = {}
        finally:
            if self._arbiter is not None:
                if self._turn_unresolved:
                    self._arbiter.block("续航轮次结束未确认，请核对聊天后重新打开助手。")
                    self._log(f"中止交接。原停止信息为 {final_message}", "warning")
                    if self._active_turn_id and self.client.alive:
                        try:
                            self.client.close()
                        except Exception:
                            pass
                    final_state, final_reason, final_message = "error", "turn_unconfirmed", self._arbiter.blocked
                self._arbiter.end_continuation(
                    weekly_reset=final_state == "ended" and final_reason == "weekly_full" and not self._is_stopped()
                )
            self._active_turn_id = None
            self._last_error = final_message if final_state == "error" else None
            event = {
                "type": "state",
                "state": final_state,
                "reason_code": final_reason,
                "message": final_message,
                "completed_turns": self._completed_turns,
            }
            event.update(final_extra)
            with self._cv:
                self._finished = True
                self._state = final_state
                self._state_message = final_message
                self._cv.notify_all()
            self._emit(event)

    # ------------------------------------------------------------------ main loop
    def _run(self) -> None:
        cfg = self.config
        self._event_cursor = self.client.current_event_seq()
        self._set_state("starting", "正在连接固定聊天并检查额度…", next_at=None)
        self._log(f"开始自动继续：{cfg.thread_title}（项目目录 {cfg.cwd}）")
        self._log(
            "结束条件："
            + ("北京时间 " + fmt_bjt(cfg.stop_at) if cfg.stop_at is not None else "")
            + ("；" if cfg.stop_at is not None and cfg.stop_on_weekly_full else "")
            + ("周额度重置" if cfg.stop_on_weekly_full else "")
        )
        self._wait_for_priority_gate()
        self._ensure_resumed()

        while True:
            self._raise_if_stopped()
            if self._pause_if_requested():
                continue
            self._check_fixed_deadline()
            self._check_weekly_full()

            quota = self._read_quota_main()
            if quota is None:
                continue
            self._observe_quota(quota)
            self._emit_quota()

            if self._pause_if_requested():
                continue
            self._check_fixed_deadline()
            self._check_weekly_full()
            if self._week_due():
                delay = 3 if self._now() - self._weekly.spent_week_end < 180 else 30
                self._set_state("waiting_quota", "已到预计周重置时间，暂停续发并等待服务端确认…",
                                next_at=self._now() + delay, gate_code="weekly_boundary")
                self._wait_retry(self._mono() + delay, key="weekly_boundary")
                continue
            decision = evaluate_gate(
                quota,
                cfg.stop_on_weekly_full,
                hold_until=self._quota_hold_until,
                now=self._now(),
            )
            if not decision.allowed:
                self._wait_for_quota(decision)
                continue
            if self._quota_hold_until is not None and self._now() >= self._quota_hold_until:
                self._quota_hold_until = None

            # 距发送只有一次 RPC 的窗口，再检查一次静态截止。
            self._raise_if_stopped()
            self._check_fixed_deadline()
            self._check_weekly_full()
            turn = self._start_and_wait_turn()
            self._handle_turn_result(turn)

    # ------------------------------------------------------------------ quota reads
    def _read_quota_main(self) -> QuotaSnapshot | None:
        try:
            return self.client.read_rate_limits(should_cancel=self._control_cancel_requested)
        except CodexRequestCancelled:
            self._raise_if_control_cancelled()
            return None
        except CodexConnectionError as exc:
            raise _FatalRunError("connection_lost", f"Codex 连接已断开：{exc}") from exc
        except CodexError as exc:
            message = f"读取实时额度失败，暂不发送新消息；将自动重试。{exc}"
            self._log_throttled("quota-main-error", message, "warning", 60.0)
            self._set_state("waiting_quota", message, next_at=self._now() + 15.0, gate_code="quota_read_error")
            self._wait_retry(self._mono() + 15.0, key="quota_read_error")
            return None

    def _read_quota_while_idle(self) -> bool:
        try:
            quota = self.client.read_rate_limits(should_cancel=self._control_cancel_requested)
        except CodexRequestCancelled:
            self._raise_if_control_cancelled()
            return False
        except CodexConnectionError as exc:
            raise _FatalRunError("connection_lost", f"Codex 连接已断开：{exc}") from exc
        except CodexError as exc:
            self._log_throttled("quota-idle-error", f"读取额度失败，稍后重试：{exc}", "warning")
            return False
        self._observe_quota(quota)
        self._emit_quota()
        return True

    def _refresh_after_turn(self) -> None:
        # 先吃掉队列里已经到达的通知，避免旧额度覆盖刚刚读取的新值。
        self._pump_events(0.0)
        try:
            quota = self.client.read_rate_limits(should_cancel=self._control_cancel_requested)
        except CodexRequestCancelled:
            self._raise_if_control_cancelled()
            return
        except CodexConnectionError as exc:
            raise _FatalRunError("connection_lost", f"Codex 连接已断开：{exc}") from exc
        except CodexError as exc:
            self._log_throttled("quota-after-turn", f"本轮结束后的额度刷新失败，稍后重试：{exc}", "warning")
            return
        self._observe_quota(quota)
        self._emit_quota()

    # ------------------------------------------------------------------ stop rules
    def _check_fixed_deadline(self) -> None:
        deadline = self.config.stop_at
        if deadline is not None and self._now() >= deadline:
            self._abort(
                "fixed_time",
                f"已到固定结束时间（北京时间 {fmt_bjt(deadline)}），自动停止。",
            )

    def _check_weekly_full(self) -> None:
        if self.config.stop_on_weekly_full and self._weekly.restored:
            self._abort(
                "weekly_full",
                "已确认周额度重置，续航结束。已启动的刷新小窗将按北京时间设定时段检查。",
            )

    def _weekly_check_point(self) -> None:
        if self.config.stop_on_weekly_full and self._weekly.restored:
            raise _RunTerminated(
                "ended",
                "weekly_full",
                "已确认周额度重置，续航结束。已启动的刷新小窗将按北京时间设定时段检查。",
            )

    def _hold_from_last_quota(self) -> float:
        now = self._now()
        quota = self._last_quota
        if quota is not None:
            if quota.weekly is not None and quota.weekly.used_percent >= 100.0 and quota.weekly.resets_at:
                return max(now + 30.0, float(quota.weekly.resets_at) + RESET_GRACE_SECONDS)
            if quota.five_hour is not None and quota.five_hour.resets_at and quota.five_hour.resets_at + RESET_GRACE_SECONDS > now:
                return float(quota.five_hour.resets_at) + RESET_GRACE_SECONDS
        return now + 60.0

    def _abort(self, reason_code: str, message: str) -> None:
        active = self._active_turn_id
        if active:
            self._set_state("stopping", "正在中断当前轮并结束任务…", reason_code=reason_code)
            self._interrupt_active_turn(active)
        raise _RunTerminated("stopped" if reason_code == "manual_stop" else "ended", reason_code, message)

    # ------------------------------------------------------------------ resume thread
    def _wait_for_priority_gate(self) -> None:
        """续航任务优先：如果刷新任务正在发送唤醒轮次，等它让位后再继续。"""
        arbiter = self._arbiter
        if arbiter is None:
            return
        if arbiter.wait_until_refresh_idle(self._control_cancel_requested):
            if arbiter.blocked:
                raise _FatalRunError("turn_unconfirmed", arbiter.blocked)
            return
        self._raise_if_control_cancelled()

    def _ensure_resumed(self) -> None:
        # 先在完全不改审批策略的前提下恢复并校验，避免选错/忙碌的聊天被先改设置。
        params: dict[str, Any] = {"threadId": self.config.thread_id, "excludeTurns": True}
        try:
            result = self.client.request(
                "thread/resume", params, timeout=90.0, should_cancel=self._control_cancel_requested
            )
        except CodexRequestCancelled:
            self._raise_if_control_cancelled()
            return
        except CodexConnectionError as exc:
            raise _FatalRunError("connection_lost", f"连接 Codex 时断开：{exc}") from exc
        except CodexRPCError as exc:
            lowered = str(exc).lower()
            if "active writer" in lowered or "already has" in lowered or "in use" in lowered:
                raise _FatalRunError(
                    "thread_busy",
                    "这个聊天正被 Codex 桌面版打开着，或者正在执行其他任务；同一个聊天同一时间只允许一个写入进程。"
                    "自动工具还没有发送任何消息。请完全退出 Codex 桌面版（左上角“文件”→“退出 ChatGPT”），"
                    "回到本工具点“刷新数据”后再开始；或改选一条没有被占用的聊天。",
                ) from exc
            raise _FatalRunError("resume_failed", f"无法恢复这个聊天：{exc}") from exc
        except CodexError as exc:
            raise _FatalRunError("resume_failed", f"无法恢复这个聊天：{exc}") from exc
        if not isinstance(result, dict):
            raise _FatalRunError("resume_failed", "Codex 没有返回被恢复聊天的信息。")
        thread = result.get("thread") or {}
        status = thread.get("status") if isinstance(thread, dict) else None
        if isinstance(status, dict) and status.get("type") == "active":
            raise _FatalRunError(
                "thread_busy",
                "这个聊天正在运行其他任务，未发送新消息。请等该轮结束或点停止后再开始自动继续。",
            )
        is_system_error = isinstance(status, dict) and status.get("type") == "systemError"
        actual_cwd = thread.get("cwd") or result.get("cwd")
        if actual_cwd and self.config.cwd:
            from .catalog import norm_path

            if norm_path(str(actual_cwd)) != norm_path(self.config.cwd):
                raise _FatalRunError("project_mismatch", "该聊天的项目目录与列表记录不一致，已取消发送以防选错项目。")
        self._thread_resumed = True
        self._thread_system_error = is_system_error
        self._original_approval_policy = result.get("approvalPolicy")
        if self.config.autonomous_no_approval:
            self._log("已恢复固定聊天；模型和沙盒沿用原设置。无人值守选项已开启，开始轮次会把该聊天的审批策略设为 never。")
        else:
            self._log("已恢复固定聊天；沿用该聊天的审批与沙盒设置。若 Codex 请求人工交互，任务会停止。")
        if is_system_error:
            self._log(
                "Codex 当前把这个聊天报告为 systemError（常见于上一轮中途遇到额度上限）。"
                "本工具不会仅凭这个状态退出：会先等实时额度确认可用，再尝试发起一个独立的新轮次来自动恢复；"
                "如果 Codex 拒绝启动新轮次，会再停止并报告原因。",
                "warning",
            )

    # ------------------------------------------------------------------ notifications
    def _thread_idle_preflight(self) -> str | None:
        """每次发送前确认聊天没有被其他轮次占用，并返回发送前最后一个轮次 ID。"""
        thread_id = self.config.thread_id
        try:
            read = self.client.request(
                "thread/read",
                {"threadId": thread_id, "includeTurns": False},
                timeout=15.0,
                should_cancel=self._control_cancel_requested,
            )
        except CodexRequestCancelled:
            self._raise_if_control_cancelled()
            raise _FatalRunError("preflight_failed", "发送前确认聊天空闲时被取消。")
        except CodexConnectionError as exc:
            raise _FatalRunError("connection_lost", f"发送前确认聊天状态时连接断开：{exc}") from exc
        except CodexError as exc:
            raise _FatalRunError("preflight_failed", f"发送前无法确认这个聊天是否空闲，未发送新消息：{exc}") from exc
        thread = read.get("thread") if isinstance(read, dict) else None
        status = (thread or {}).get("status") or {}
        status_type = status.get("type") if isinstance(status, dict) else None
        if status_type == "systemError":
            # 实测描述：一轮因 usageLimitExceeded 失败后线程会被标 systemError，但额度恢复后
            # 新的普通轮次仍可启动并让状态恢复。这里只允许这种已知可恢复状态；active 永远拒绝，
            # 未知状态也不盲目发送。
            self._thread_system_error = True
        elif status_type != "idle":
            if status_type == "active":
                raise _FatalRunError(
                    "thread_busy",
                    "发送前发现这个聊天正在执行另一轮任务，未发送“继续”。请等它结束后再开始，避免把指令并入别人的轮次。",
                )
            raise _FatalRunError(
                "preflight_failed",
                f"Codex 没有确认这个聊天空闲（状态：{status_type or '未知'}），为安全起见未发送新消息。",
            )
        try:
            listed = self.client.request(
                "thread/turns/list",
                {"threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"},
                timeout=15.0,
                should_cancel=self._control_cancel_requested,
            )
        except CodexRequestCancelled:
            self._raise_if_control_cancelled()
            raise _FatalRunError("preflight_failed", "发送前检查最近轮次时被取消。")
        except CodexConnectionError as exc:
            raise _FatalRunError("connection_lost", f"发送前检查最近轮次时连接断开：{exc}") from exc
        except CodexError as exc:
            raise _FatalRunError("preflight_failed", f"发送前无法读取最近轮次记录，未发送新消息：{exc}") from exc
        data = listed.get("data") if isinstance(listed, dict) else None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            latest = data[0].get("id")
            return str(latest) if latest else None
        return None

    def _pump_events(self, timeout: float, *, active_turn: bool = False) -> dict[str, Any] | None:
        try:
            events, cursor, alive = self.client.wait_events(self._event_cursor, timeout)
        except CodexEventGapError as exc:
            raise _FatalRunError(
                "event_gap",
                "Codex 通知积压超过缓冲上限，无法确认当前轮是否已经结束，为安全起见已停止。请重新开始。",
            ) from exc
        self._event_cursor = cursor
        completed: dict[str, Any] | None = None
        for message in events:
            method = message.get("method")
            params = message.get("params") or {}
            if not isinstance(params, dict):
                params = {}
            # 额度通知可能是稀疏、乱序或滞后的，不参与放行/周恢复判定。
            # 关键额度状态一律以完整 account/rateLimits/read 响应为准。
            if method == "turn/completed" and active_turn:
                turn = params.get("turn")
                if (
                    isinstance(turn, dict)
                    and params.get("threadId") == self.config.thread_id
                    and turn.get("id") == self._active_turn_id
                ):
                    completed = turn
            elif method == "error" and active_turn:
                if params.get("threadId") == self.config.thread_id and params.get("turnId") == self._active_turn_id:
                    error = params.get("error") or {}
                    if not params.get("willRetry"):
                        self._log_throttled(
                            "server-error-message",
                            f"Codex 报告错误：{_error_summary(error)}",
                            "warning",
                            20.0,
                        )
        if not alive:
            raise _FatalRunError("connection_lost", "Codex app-server 进程已意外退出。请重新打开程序并重试。")
        return completed

    def _discard_unconfirmed_turn(self, seq: int, detail: str) -> None:
        """轮次已发出但归属/状态无法确认时，断开自己的 app-server，避免留下孤儿轮次。"""
        self._log(
            f"第 {seq} 轮已发送，但归属/启动状态尚未确认（{detail}）。"
            "为防留下无人管理的轮次，已断开本工具自己的 Codex 连接；点击“刷新数据”可重连。",
            "warning",
        )
        try:
            self.client.close()
        except Exception:
            pass

    def _verify_turn_ownership(self, seq: int, turn_id: str, client_message_id: str) -> None:
        """核对 ``turn/start`` 返回的确是本工具新建的轮次，而不是并入他人的 active 轮。

        preflight 与 turn/start 之间仍有极短的无锁窗口。这里用本次唯一
        ``clientUserMessageId`` 对照 Codex 已保存的该轮 userMessage.clientId：
        新轮必须恰好只有一条用户消息，且 clientId 等于本次 marker。若消息被
        追加进一个已存在的轮次，该轮会有其他用户消息，立即拒绝继续。
        """
        # 实测 Codex 的 turns/list 投影在 turn/start 返回后约 1–2 秒才出现本次
        # userMessage marker，因此没有 project 出来时只能重试，不能当成“不是我们的”。
        deadline = time.monotonic() + 6.0
        while True:
            if self._control_cancel_requested():
                # 归属尚未确认就遇到停止/截止：先终止自己的子进程，再抛出原本的终态。
                self._discard_unconfirmed_turn(seq, "触发停止/截止条件时仍在核对消息标记")
                self._raise_if_control_cancelled()
                raise _FatalRunError("turn_ownership_unconfirmed", "核对轮次归属时被取消。")
            try:
                listed = self.client.request(
                    "thread/turns/list",
                    {
                        "threadId": self.config.thread_id,
                        "limit": 5,
                        "sortDirection": "desc",
                        "itemsView": "summary",
                    },
                    timeout=4.0,
                    should_cancel=self._control_cancel_requested,
                )
            except CodexRequestCancelled as exc:
                # 查询可能在取消回调命中时尚未返回；轮次已存在但归属未确认，按安全路径收尾。
                self._discard_unconfirmed_turn(seq, "核对消息标记的请求被停止/截止条件取消")
                self._raise_if_control_cancelled()
                raise _FatalRunError("turn_ownership_unconfirmed", f"核对轮次归属时被取消：{exc}") from exc
            except CodexConnectionError as exc:
                raise _FatalRunError("connection_lost", f"核对新轮次归属时连接断开：{exc}") from exc
            except CodexError as exc:
                # turn/start 已经成功返回；turns/list 超时或 RPC 异常时不能留下未知轮次。
                self._discard_unconfirmed_turn(seq, f"无法读取最近轮次：{exc}")
                raise _FatalRunError(
                    "turn_ownership_unconfirmed",
                    f"本轮已发送，但无法读取最近轮次确认它是否为独立新轮。"
                    f"已断开本工具的 Codex 连接并停止任务，不会自动重发：{exc}",
                ) from exc
            records = listed.get("data") if isinstance(listed, dict) else None
            if not isinstance(records, list):
                self._discard_unconfirmed_turn(seq, "Codex 返回了无法解析的历史列表")
                raise _FatalRunError(
                    "turn_ownership_unconfirmed",
                    "本轮已发送，但 Codex 返回了无法解析的历史列表。已断开本工具的 Codex 连接并停止任务，不会自动重发。",
                )
            record = None
            for candidate in records:
                if isinstance(candidate, dict) and str(candidate.get("id")) == turn_id:
                    record = candidate
                    break
            if record is not None:
                items = record.get("items") if isinstance(record.get("items"), list) else []
                user_messages = [
                    item for item in items if isinstance(item, dict) and item.get("type") == "userMessage"
                ]
                if user_messages:
                    own_message = (
                        len(user_messages) == 1 and user_messages[0].get("clientId") == client_message_id
                    )
                    if own_message:
                        return
                    raise _FatalRunError(
                        "steer_detected",
                        "发送后核对发现返回的轮次不是本工具新建的独立轮次，"
                        "“继续”可能被并入了他人的正在运行的轮次。已停止自动续发，未中断该轮；请到 Codex 检查这个聊天。",
                    )
            # 查询返回后控制条件可能刚好到达；在睡下一次轮询前先按取消处理。
            if self._control_cancel_requested():
                self._discard_unconfirmed_turn(seq, "触发停止/截止条件时仍在核对消息标记")
                self._raise_if_control_cancelled()
                raise _FatalRunError("turn_ownership_unconfirmed", "核对轮次归属时被取消。")
            if time.monotonic() >= deadline:
                # 记录存在但没有在宽限内出现本次 marker，无法证明是新的独立轮次。
                # 关闭本工具自己的 app-server，确保不会留下无人管理的继续执行。
                self._discard_unconfirmed_turn(seq, "6 秒内历史中没有出现本次唯一消息标记")
                raise _FatalRunError(
                    "turn_ownership_unconfirmed",
                    "本轮已发送，但 6 秒内无法确认它是不是本工具新建的独立轮次。"
                    "已断开本工具的 Codex 连接并停止任务，避免误认、重复发送或留下继续运行的轮次；"
                    "请点击“刷新数据”重连，并到 Codex 检查这个聊天后再决定是否重试。",
                )
            time.sleep(0.05)

    # ------------------------------------------------------------------ quota waiting
    def _announce_gate(self, decision: GateDecision, now: float, log: bool = True) -> None:
        message = gate_message(decision, now)
        self._set_state(
            "waiting_quota",
            message,
            reset_at=decision.reset_at,
            next_at=self._now() + self._waiting_probe_delay(decision, now),
            gate_code=decision.code,
        )
        if log:
            self._log(message, "warning")

    def _wait_for_quota(self, decision: GateDecision) -> None:
        next_probe = self._mono()
        last_signature: tuple[str, float | None] | None = None
        self._announce_gate(decision, self._now(), log=True)
        last_signature = (decision.code, decision.reset_at)
        while True:
            self._raise_if_stopped()
            if self._pause_if_requested():
                next_probe = self._mono()
                self._log("恢复后重新检查额度，不会在未确认额度的情况下发送。", "info")
            self._check_fixed_deadline()
            self._check_weekly_full()
            mono = self._mono()
            # 等待期间收到的 account/rateLimits/updated 可能提前解除限制。
            if self._last_quota is not None:
                live = evaluate_gate(
                    self._last_quota,
                    self.config.stop_on_weekly_full,
                    hold_until=self._quota_hold_until,
                    now=self._now(),
                )
                if live.allowed:
                    self._log("额度已恢复，继续发送下一轮。", "success")
                    return
                signature = (live.code, live.reset_at)
                if signature != last_signature:
                    last_signature = signature
                    decision = live
                    self._announce_gate(decision, self._now(), log=True)
                    next_probe = min(next_probe, self._mono() + self._waiting_probe_delay(decision, self._now()))
            if mono >= next_probe:
                ok = self._read_quota_while_idle()
                if ok:
                    self._weekly_check_point()
                    self._check_fixed_deadline()
                    current = evaluate_gate(
                        self._last_quota,
                        self.config.stop_on_weekly_full,
                        hold_until=self._quota_hold_until,
                        now=self._now(),
                    )
                    if current.allowed:
                        self._quota_hold_until = None
                        self._log("额度已刷新并确认可用，继续自动继续。", "success")
                        return
                    signature = (current.code, current.reset_at)
                    if signature != last_signature:
                        last_signature = signature
                        decision = current
                        self._announce_gate(decision, self._now(), log=True)
                    else:
                        decision = current
                    next_probe = self._mono() + self._waiting_probe_delay(decision, self._now())
                    self._set_state(
                        "waiting_quota",
                        gate_message(decision, self._now()),
                        reset_at=decision.reset_at,
                        next_at=self._now() + self._waiting_probe_delay(decision, self._now()),
                        gate_code=decision.code,
                    )
                else:
                    next_probe = self._mono() + 15.0
                    self._set_state(
                        "waiting_quota",
                        "额度读取暂时失败；为安全起见没有发送新消息，稍后自动重试。",
                        next_at=self._now() + 15.0,
                        gate_code="quota_read_error",
                    )
                continue
            self._pump_events(min(0.25, max(0.01, next_probe - mono)))

    # ------------------------------------------------------------------ turn lifecycle
    def _close_after_unconfirmed_turn_start(self, seq: int) -> None:
        """turn/start 已发出但尚不能确认结果时，直接结束本工具自己的 app-server 子进程。

        这样即使服务端正准备启动一个轮次，它也会随着该子进程退出而停止；不会留下
        一个在任务已经结束之后还继续写文件的“孤儿轮次”，也不会影响 Codex 桌面版
        自己的进程。代价是用户下次开始前需要点击“刷新数据”重连。
        """
        self._log(
            f"第 {seq} 轮的启动请求已发出但尚未确认，此时触发了停止/截止条件。"
            "为确保不会留下继续运行的轮次，已断开本工具自己的 Codex 连接；"
            "稍后点击“刷新数据”即可重连。",
            "warning",
        )
        try:
            self.client.close()
        except Exception:
            pass

    def _start_and_wait_turn(self) -> dict[str, Any]:
        cfg = self.config
        self._raise_if_stopped()
        self._check_fixed_deadline()
        self._check_weekly_full()
        self._wait_for_priority_gate()
        # 清除之前可能残留的交互请求标记。
        self.client.take_interactive_request()
        previous_latest_turn_id = self._thread_idle_preflight()
        self._raise_if_stopped()
        self._check_fixed_deadline()
        self._check_weekly_full()
        if self._week_due():
            return {}
        self._turn_seq += 1
        seq = self._turn_seq
        client_message_id = str(uuid.uuid4())
        turn_request_started_at = self._now()
        params: dict[str, Any] = {
            "threadId": cfg.thread_id,
            "input": [{"type": "text", "text": cfg.prompt, "text_elements": []}],
            "clientUserMessageId": client_message_id,
        }
        if cfg.autonomous_no_approval:
            params["approvalPolicy"] = "never"
        self._turn_unresolved = True
        try:
            result = self.client.request(
                "turn/start", params, timeout=45.0, should_cancel=self._control_cancel_requested
            )
        except CodexRequestCancelled as exc:
            self._turn_unresolved = exc.sent
            if exc.sent:
                self._close_after_unconfirmed_turn_start(seq)
            self._raise_if_control_cancelled()
            raise _FatalRunError(
                "start_cancelled",
                f"第 {seq} 轮的启动等待被取消，但当前没有命中停止或截止条件；任务已停止以防重复发送。",
            ) from exc
        except CodexConnectionError as exc:
            raise _FatalRunError("connection_lost", f"发送第 {seq} 轮时连接断开：{exc}") from exc
        except CodexTimeoutError as exc:
            # 服务端可能已经收到 turn/start，只是响应超时。此时自动重发有重复执行风险。
            self._close_after_unconfirmed_turn_start(seq)
            raise _FatalRunError(
                "start_timeout",
                f"发送第 {seq} 轮时等待响应超时（{exc}）。为避免留下无人管理的轮次或重复发送，已断开本工具的 Codex 连接并停止任务；请点击“刷新数据”重连，并到 Codex 查看该聊天后再决定是否重新开始。",
            ) from exc
        except CodexRPCError as exc:
            self._turn_unresolved = False
            lowered = str(exc).lower()
            if "active writer" in lowered or "already has an active" in lowered:
                raise _FatalRunError(
                    "thread_busy",
                    f"发送第 {seq} 轮时发现聊天正被 Codex 的另一个任务占用，未发送新消息。请等它结束后再试。",
                ) from exc
            if self._is_quota_text(str(exc)):
                self._log(f"发送第 {seq} 轮被额度限制：{exc}", "warning")
                self._quota_hold_until = self._hold_from_last_quota()
                return {}
            if self._is_transient_text(str(exc)):
                self._consecutive_failures += 1
                self._log_throttled("start-transient", f"发送第 {seq} 轮失败，稍后重试：{exc}", "warning", 15.0)
                self._backoff_and_wait("发送失败，等待后重试本轮…")
                return {}
            raise _FatalRunError("start_failed", f"Codex 拒绝开始第 {seq} 轮：{exc}") from exc
        except CodexError as exc:
            raise _FatalRunError("start_failed", f"发送第 {seq} 轮失败：{exc}") from exc
        if not isinstance(result, dict) or not isinstance(result.get("turn"), dict):
            self._discard_unconfirmed_turn(seq, "Codex 没有返回有效的本轮开始状态")
            raise _FatalRunError("start_failed", "Codex 没有返回本轮的开始状态。")
        turn = result["turn"]
        turn_id = turn.get("id")
        if not turn_id:
            self._discard_unconfirmed_turn(seq, "Codex 返回的轮次没有 ID")
            raise _FatalRunError("start_failed", "Codex 返回的轮次没有 ID，已停止以防重复发送。")
        if previous_latest_turn_id is not None and str(turn_id) == previous_latest_turn_id:
            raise _FatalRunError(
                "steer_detected",
                "Codex 把这一轮返回成了发送前就已存在的轮次，说明“继续”可能被并入其他轮次。已立即停止；请到 Codex 检查这个聊天后再决定是否重新开始。",
            )
        # 覆盖 preflight 与 turn/start 之间的无锁窗口：即使对方轮次是在两次
        # RPC 之间新启动的，只要它被并入，消息列表就一定不止本次 marker 一条。
        self._verify_turn_ownership(seq, str(turn_id), client_message_id)
        if cfg.autonomous_no_approval and not self._approval_change_notified:
            self._approval_change_notified = True
            original = self._original_approval_policy
            if not (isinstance(original, str) and original.lower() == "never"):
                self._log(
                    "无人值守：该聊天的审批策略已由 Codex 保存为 never，之后的轮次都生效。"
                    "本工具没有协议接口把它自动还原（可在 Codex 聊天设置中手动改回）；沙盒权限保持不变。",
                    "warning",
                )
        self._active_turn_id = str(turn_id)
        self._active_turn_started_at = turn_request_started_at
        # 核对期间可能到了固定截止或点击了停止；此时已确认是本工具的轮次，可安全中断。
        if self._is_stopped():
            self._abort("manual_stop", "已手动停止，并已中断当前轮。")
        self._check_fixed_deadline()
        self._check_weekly_full()
        self._set_state(
            "running",
            f"第 {seq} 轮：GPT 正在工作…",
            turn=seq,
            turn_id=str(turn_id),
            turn_started_at=self._active_turn_started_at,
        )
        self._log(f"已发送第 {seq} 轮指令（{len(cfg.prompt)} 字）。")
        completed = self._wait_for_active_turn(seq, str(turn_id))
        self._turn_unresolved = False
        self._active_turn_id = None
        return completed

    def _wait_for_active_turn(self, seq: int, turn_id: str) -> dict[str, Any]:
        next_quota_refresh = self._mono() + self._quota_probe_delay(ACTIVE_QUOTA_POLL_SECONDS)
        pause_announced = False
        while True:
            now = self._now()
            if self.config.stop_at is not None and now >= self.config.stop_at:
                self._abort(
                    "fixed_time",
                    f"已到固定结束时间（北京时间 {fmt_bjt(self.config.stop_at)}），已中断当前轮并停止。",
                )
            if self.config.stop_on_weekly_full and self._weekly.restored:
                self._abort(
                    "weekly_full",
                    "已确认周额度重置，已中断当前轮并结束续航。",
                )
            if self._is_stopped():
                self._abort("manual_stop", "已手动停止，并已中断当前轮，未再发送新消息。")
            if self._week_due():
                self._set_state("stopping", "已到预计周重置时间，先结束旧轮次再核实周额度…")
                self._interrupt_active_turn(turn_id)
                if self._turn_unresolved:
                    raise _FatalRunError("turn_unconfirmed", "续航轮次结束未确认，已停止交接。")
                return {}
            if self._is_pause_requested() and not pause_announced:
                pause_announced = True
                self._pause_announced = True
                self._set_state(
                    "pausing",
                    "已请求暂停；不会打断当前轮，将在本轮完成后暂停。",
                    turn=seq,
                    turn_id=turn_id,
                )
                self._log("已请求暂停：等当前轮结束后暂停，不会中断正在进行的操作。", "info")
            mono = self._mono()
            timeout = max(0.01, min(0.25, next_quota_refresh - mono))
            completed = self._pump_events(timeout, active_turn=True)
            if completed is not None:
                return completed
            # 通知可能已经更新了周额度，立即检查。
            if self.config.stop_on_weekly_full and self._weekly.restored:
                self._abort(
                    "weekly_full",
                    "已确认周额度重置，已中断当前轮并结束续航。",
                )
            if self._mono() >= next_quota_refresh:
                next_quota_refresh = self._mono() + self._quota_probe_delay(ACTIVE_QUOTA_POLL_SECONDS)
                try:
                    quota = self.client.read_rate_limits(
                        should_cancel=lambda: self._control_cancel_requested() or self._week_due()
                    )
                except CodexRequestCancelled:
                    # 回到循环顶部立即处理停止/固定截止/周恢复，不等待慢 RPC 返回。
                    continue
                except CodexConnectionError as exc:
                    raise _FatalRunError("connection_lost", f"本轮运行中 Codex 连接已断开：{exc}") from exc
                except CodexError as exc:
                    self._log_throttled("quota-active-error", f"本轮运行中读取额度失败，稍后重试：{exc}", "warning")
                else:
                    self._observe_quota(quota)
                    self._emit_quota()
                    if self.config.stop_on_weekly_full and self._weekly.restored:
                        self._abort(
                            "weekly_full",
                            "已确认周额度重置，已中断当前轮并结束续航。",
                        )

    def _interrupt_active_turn(self, turn_id: str) -> None:
        thread_id = self.config.thread_id
        try:
            self.client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=12.0)
        except CodexConnectionError as exc:
            self._log(f"中断请求未能发出：{exc}", "warning")
            return
        except CodexError as exc:
            self._log(f"中断请求返回异常，将继续确认本轮是否已结束：{exc}", "warning")
        deadline = self._mono() + INTERRUPT_CONFIRM_SECONDS
        while self._mono() < deadline:
            try:
                events, cursor, alive = self.client.wait_events(self._event_cursor, 0.25)
            except CodexEventGapError:
                self._log("中断后的通知缓冲丢失，无法确认本轮是否结束；请到 Codex 中检查这个聊天。", "warning")
                return
            except Exception:
                return
            self._event_cursor = cursor
            for message in events:
                if message.get("method") == "turn/completed":
                    params = message.get("params") or {}
                    turn = params.get("turn") or {}
                    if params.get("threadId") == thread_id and turn.get("id") == turn_id:
                        self._active_turn_id = None
                        self._turn_unresolved = False
                        self._log("当前轮已确认中断/结束。", "info")
                        return
            if not alive:
                return
        self._log(
            "已发送中断请求，但 12 秒内没有收到本轮结束确认；请到 Codex 中检查这个聊天。",
            "warning",
        )

    def _handle_turn_result(self, turn: dict[str, Any]) -> None:
        if not turn:
            return
        seq = self._turn_seq
        status = str(turn.get("status") or "")
        if status == "completed":
            if self._thread_system_error:
                self._thread_system_error = False
                self._log("新的独立轮次已成功完成，聊天已从 Codex 的 systemError 状态恢复。", "success")
            self._completed_turns += 1
            self._consecutive_failures = 0
            excerpt = _extract_agent_excerpt(turn)
            self._log(f"第 {seq} 轮已完成（累计完成 {self._completed_turns} 轮）。", "success")
            if excerpt:
                self._log(f"最近回复：{excerpt}", "reply")
            self._emit({"type": "turn_completed", "completed": self._completed_turns, "turn": seq})
            self._refresh_after_turn()
            self._check_fixed_deadline()
            self._check_weekly_full()
            self._maybe_pause_after_turn()
            if self._is_stopped():
                self._abort("manual_stop", "已手动停止，未再发送新消息。")
            self._check_fixed_deadline()
            self._check_weekly_full()
            if self.config.interval_seconds > 0:
                delay = float(self.config.interval_seconds)
                self._set_state(
                    "interval",
                    f"第 {self._completed_turns} 轮已完成，{int(delay)} 秒后发送下一条“继续”指令。",
                    next_at=self._now() + delay,
                    turn=seq,
                    completed=self._completed_turns,
                )
                self._wait_interval(delay)
            return
        if status == "failed":
            error = turn.get("error") if isinstance(turn.get("error"), dict) else None
            kind = classify_turn_error(error)
            summary = _error_summary(error)
            interactive = self.client.take_interactive_request()
            if interactive:
                raise _FatalRunError(
                    "interactive_required",
                    f"Codex 请求了人工交互（{interactive}），自动任务已停止。"
                    "请开启“无人值守”选项或回到 Codex 手动处理该聊天。",
                )
            if kind == "quota":
                self._log(f"第 {seq} 轮因额度限制未完成：{summary}。将等待额度刷新，不继续发送。", "warning")
                self._quota_hold_until = self._hold_from_last_quota()
                return
            if kind == "auth":
                raise _FatalRunError("auth", f"Codex 登录已失效或没有权限：{summary}。请先重新登录 Codex。")
            if kind == "context":
                raise _FatalRunError(
                    "context_window",
                    "这个聊天的上下文窗口已满，Codex 无法继续。请先在 Codex 中压缩上下文，或换一个聊天。",
                )
            if kind == "transient":
                self._consecutive_failures += 1
                self._log(
                    f"第 {seq} 轮失败（连续第 {self._consecutive_failures} 次）：{summary}。稍后自动重试。",
                    "warning",
                )
                self._backoff_and_wait("上一轮未成功，等待后重试…")
                return
            raise _FatalRunError("turn_failed", f"第 {seq} 轮失败：{summary}。自动任务已停止。")
        if status == "interrupted":
            raise _FatalRunError("interrupted", "当前轮被中断，已停止自动继续，避免意外重复发送。")
        raise _FatalRunError("turn_failed", f"第 {seq} 轮返回了无法识别的状态：{status or '空'}。")

    # ------------------------------------------------------------------ retry / pauses
    def _backoff_and_wait(self, message: str) -> None:
        attempt = max(1, self._consecutive_failures)
        delay = float(min(60, 5 * (2 ** min(attempt - 1, 4))))
        self._log(f"{message} 将在约 {int(delay)} 秒后重试。", "info")
        self._set_state(
            "waiting_retry",
            f"{message} 约 {int(delay)} 秒后重试。",
            next_at=self._now() + delay,
            attempt=attempt,
        )
        self._wait_retry(self._mono() + delay, key="backoff_retry")

    def _wait_retry(self, target_mono: float, *, key: str) -> None:
        while True:
            self._raise_if_stopped()
            if self._pause_if_requested():
                # 暂停后不再自动重试；恢复时重新读取额度并进入主循环。
                return
            self._check_fixed_deadline()
            self._check_weekly_full()
            remaining = target_mono - self._mono()
            if remaining <= 0:
                return
            self._pump_events(min(0.25, max(0.01, remaining)))

    def _maybe_pause_after_turn(self) -> None:
        with self._cv:
            if not self._pause_requested or self._paused:
                return
        if not self._pause_if_requested():
            return
        # 恢复后不再补等上一轮结束前的剩余间隔；主循环会先重新读额度。

    def _wait_interval(self, delay: float) -> None:
        target = self._mono() + delay
        next_quota_check = self._mono() + min(delay, self._quota_probe_delay(QUOTA_POLL_SECONDS))
        while True:
            self._raise_if_stopped()
            if self._pause_if_requested():
                # 恢复后缩短等待：立即重新检查额度并准备下一轮。
                return
            self._check_fixed_deadline()
            self._check_weekly_full()
            remaining = target - self._mono()
            if remaining <= 0:
                return
            if self.config.stop_on_weekly_full and self._mono() >= next_quota_check:
                next_quota_check = self._mono() + self._quota_probe_delay(QUOTA_POLL_SECONDS)
                if self._read_quota_while_idle():
                    self._weekly_check_point()
                    self._check_fixed_deadline()
            self._pump_events(min(0.25, max(0.01, remaining)))

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _is_quota_text(text: str) -> bool:
        lowered = text.lower()
        return any(
            token in lowered
            for token in ("usage limit", "rate limit", "rate_limit", "too many requests", "quota", "429", "额度")
        )

    @staticmethod
    def _is_transient_text(text: str) -> bool:
        lowered = text.lower()
        return any(
            token in lowered
            for token in (
                "timeout",
                "timed out",
                "overloaded",
                "temporarily",
                "try again",
                "connection",
                "unavailable",
                "internal",
                "busy",
            )
        )
