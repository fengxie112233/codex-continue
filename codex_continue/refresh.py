"""独立的 5 小时额度刷新（唤醒）任务。

刷新任务与续航任务相互独立：自己的固定聊天、Codex 连接、状态和日志。它只在
用户设定的每日刷新时段（默认北京时间 06:00–09:00）内、5 小时额度刷新为满额
（已用 0%）且距离上次唤醒已满 5 小时之后，向刷新聊天发送一次唤醒词（默认
“叮咚鸡”），用来开启新的 5 小时窗口。

优先级由 :class:`~codex_continue.arbiter.TaskArbiter` 约束：续航任务处于活动
状态（含等待额度、暂停）时刷新任务绝不发送；若续航任务启动时刷新任务正在
发送，刷新任务会立即中断本轮并让位。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from .arbiter import TaskArbiter
from .catalog import norm_path
from .codex_client import (
    CodexClient,
    CodexConnectionError,
    CodexError,
    CodexEventGapError,
    CodexRequestCancelled,
    CodexRPCError,
    CodexTimeoutError,
)
from .engine import classify_turn_error, evaluate_gate, gate_message
from .quota import QuotaSnapshot
from .settings import REFRESH_PROMPT, REFRESH_WINDOW_END, REFRESH_WINDOW_START, normalize_clock_text
from .timeutil import from_ts, fmt_bjt

REFRESH_COOLDOWN_SECONDS = 5 * 3600 + 2.0
REFRESH_POLL_SECONDS = 15.0
REFRESH_RETRY_SECONDS = 15.0
REFRESH_FULL_TOLERANCE = 0.0
RESET_GRACE_SECONDS = 2.0
REFRESH_INTERRUPT_CONFIRM_SECONDS = 8.0
PING_MAX_SECONDS = 60.0
FIVE_HOURS = 5 * 3600
RESET_CLOCK_TOLERANCE = 5.0
IDLE_SAMPLE_SECONDS = 2.0


def window_is_unused(quota: QuotaSnapshot, now: float) -> bool:
    """已用百分比会取整。已在倒计时的窗口即使显示 0%，也不能当作新窗口。"""
    five = quota.five_hour
    return bool(
        five and five.window_minutes == 300 and 0 <= five.used_percent <= REFRESH_FULL_TOLERANCE
        and five.resets_at is not None
        and abs(five.resets_at - now - FIVE_HOURS) <= RESET_CLOCK_TOLERANCE
    )


def _clock_minutes(text: str) -> int:
    normalized = normalize_clock_text(text)
    if normalized is None:
        raise ValueError(f"时间格式应为 HH:MM：{text!r}")
    hour, minute = normalized.split(":")
    return int(hour) * 60 + int(minute)


def in_daily_window(now: float, start: str, end: str) -> bool:
    """判断北京时间 now 是否在每日刷新时段 [start, end) 内（支持跨午夜）。"""
    start_m = _clock_minutes(start)
    end_m = _clock_minutes(end)
    moment = from_ts(now)
    current = moment.hour * 60 + moment.minute
    if start_m == end_m:
        return True
    if start_m < end_m:
        return start_m <= current < end_m
    return current >= start_m or current < end_m


def next_window_start(now: float, start: str) -> float:
    """返回 now 之后（不含 now 所在瞬间）下一次每日刷新时段开始的北京时间戳。"""
    start_m = _clock_minutes(start)
    moment = from_ts(now)
    candidate = moment.replace(hour=start_m // 60, minute=start_m % 60, second=0, microsecond=0)
    if candidate.timestamp() <= now:
        candidate = candidate + timedelta(days=1)
    return candidate.timestamp()


def next_window_end(now: float, start: str, end: str) -> float:
    """当 now 位于刷新时段内时，返回当前这次时段的结束时间戳。"""
    start_m = _clock_minutes(start)
    end_m = _clock_minutes(end)
    moment = from_ts(now)
    candidate = moment.replace(hour=end_m // 60, minute=end_m % 60, second=0, microsecond=0)
    if start_m >= end_m:
        # 跨午夜时段：若现在处于当天开始之后（晚上），结束时间在次日。
        current = moment.hour * 60 + moment.minute
        if current >= start_m:
            candidate = candidate + timedelta(days=1)
    return candidate.timestamp()


@dataclass(frozen=True)
class RefreshConfig:
    thread_id: str
    thread_title: str
    cwd: str
    prompt: str = REFRESH_PROMPT
    window_start: str = REFRESH_WINDOW_START
    window_end: str = REFRESH_WINDOW_END
    after_weekly: bool = False

    def __post_init__(self) -> None:
        if not str(self.thread_id or "").strip():
            raise ValueError("刷新任务必须选择一个固定聊天。")
        if not str(self.prompt or "").strip():
            raise ValueError("唤醒词不能为空。")
        start = normalize_clock_text(self.window_start)
        end = normalize_clock_text(self.window_end)
        if start is None or end is None:
            raise ValueError("刷新时段必须是 HH:MM 格式的北京时间。")
        if start == end:
            raise ValueError("刷新时段的开始和结束时间不能相同。")
        object.__setattr__(self, "window_start", start)
        object.__setattr__(self, "window_end", end)


class _RefreshTerminated(Exception):
    def __init__(self, state: str, reason_code: str, message: str, **extra: Any):
        super().__init__(message)
        self.state = state
        self.reason_code = reason_code
        self.message = message
        self.extra = extra


class _RefreshRetry(Exception):
    pass


def _extract_agent_excerpt(turn: dict[str, Any], limit: int = 240) -> str:
    items = turn.get("items")
    if not isinstance(items, list):
        return ""
    for item in reversed(items):
        if isinstance(item, dict) and item.get("type") == "agentMessage":
            text = " ".join(str(item.get("text") or "").split())
            if text:
                return text[: limit - 1] + "…" if len(text) > limit else text
    return ""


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


class RefreshEngine:
    """低频、可长期驻留的额度唤醒引擎。"""

    def __init__(
        self,
        config: RefreshConfig,
        emit: Callable[[dict[str, Any]], None],
        *,
        arbiter: TaskArbiter,
        client_factory: Callable[[], CodexClient] | None = None,
        now_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] | None = None,
        last_ping_at: float | None = None,
        not_before: float = 0.0,
        save_ping: Callable[[float, float], None] | None = None,
    ):
        self.config = config
        self._emit_cb = emit
        self._arbiter = arbiter
        self._weekly_generation = arbiter.weekly_generation
        self._await_weekly = config.after_weekly
        self._save_ping = save_ping
        self._not_before = not_before
        self._turn_unresolved = False
        self._client_factory = client_factory or (lambda: CodexClient())
        self._now = now_fn
        self._mono = mono_fn
        self._sleep_fn = sleep_fn
        self._stop_event = threading.Event()
        self._cv = threading.Condition()
        self._thread: threading.Thread | None = None
        self._started = False
        self._finished = False
        self._stop_requested = False
        self._state = "idle"
        self._state_message = ""
        self._client: CodexClient | None = None
        self._event_cursor = 0
        self._thread_resumed = False
        self._active_turn_id: str | None = None
        self._last_ping_at = float(last_ping_at) if last_ping_at and last_ping_at > 0 else 0.0
        self._completed_pings = 0
        self._last_throttle: dict[str, tuple[str, float]] = {}

    # ------------------------------------------------------------------ public
    def start(self) -> None:
        with self._cv:
            if self._started:
                raise RuntimeError("刷新引擎只能启动一次")
            self._started = True
        self._thread = threading.Thread(target=self._run_guard, name="codex-refresh-engine", daemon=True)
        self._thread.start()

    def run_blocking(self) -> None:
        with self._cv:
            if self._started:
                raise RuntimeError("刷新引擎只能启动一次")
            self._started = True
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
    def completed_pings(self) -> int:
        return self._completed_pings

    @property
    def last_ping_at(self) -> float:
        return self._last_ping_at

    @property
    def waiting_for_weekly(self) -> bool:
        return self._await_weekly

    def request_stop(self) -> None:
        with self._cv:
            if self._finished:
                return
            self._stop_requested = True
            self._cv.notify_all()
        self._stop_event.set()
        self._arbiter.wake()

    def force_close(self) -> None:
        """退出宽限耗尽时由界面调用：强制断开刷新任务自己的连接。"""
        self.request_stop()
        client = self._client
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ emit/log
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
        now = self._mono()
        previous = self._last_throttle.get(key)
        if previous is not None and previous[0] == message and now - previous[1] < interval:
            return
        self._last_throttle[key] = (message, now)
        self._log(message, level)

    # ------------------------------------------------------------------ controls/sleep
    def _sleep(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds))
        if self._sleep_fn is not None:
            self._sleep_fn(seconds)
            return
        self._stop_event.wait(seconds)

    def _wait_until(self, target: float) -> None:
        revision = self._arbiter.revision
        while not self._stop_requested:
            if self._arbiter.refresh_suspended or self._arbiter.blocked:
                return
            remaining = float(target) - self._now()
            if remaining <= 0:
                return
            if self._sleep_fn is not None:
                self._sleep(remaining)
            else:
                self._arbiter.wait_for_change(revision, min(remaining, 60.0))
                if revision != self._arbiter.revision:
                    return

    def _wait_for_main(self, revision: int) -> None:
        if self._sleep_fn is not None:
            self._sleep(0.5)
        elif not self._stop_requested:
            self._arbiter.wait_for_change(revision, 60.0)

    def _cooldown_until(self) -> float:
        local = self._last_ping_at + REFRESH_COOLDOWN_SECONDS if self._last_ping_at else 0.0
        return max(local, self._not_before)

    def _checkpoint(self, when: float, not_before: float, status: str) -> None:
        try:
            if self._save_ping:
                self._save_ping(when, not_before)
        except Exception as exc:
            raise _RefreshTerminated("error", "checkpoint_error", f"无法保存防重复记录，已停止刷新：{exc}") from exc
        self._last_ping_at, self._not_before = when, not_before
        self._emit({"type": "last_ping", "last_ping_at": when or None, "not_before": not_before, "status": status})

    def _raise_if_stopped(self) -> None:
        if self._stop_requested:
            raise _RefreshTerminated("stopped", "manual_stop", "刷新任务已手动停止。")

    def _control_cancel_requested(self) -> bool:
        return self._stop_requested or self._arbiter.refresh_suspended or bool(self._arbiter.blocked)

    def _drop_client(self) -> None:
        client = self._client
        self._client = None
        self._thread_resumed = False
        self._active_turn_id = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ guard
    def _run_guard(self) -> None:
        final_state = "error"
        final_reason = "unexpected"
        final_message = "刷新任务发生未知错误。"
        final_extra: dict[str, Any] = {}
        try:
            self._run()
        except _RefreshTerminated as exc:
            final_state, final_reason, final_message, final_extra = exc.state, exc.reason_code, exc.message, exc.extra
        except Exception as exc:  # 保证界面总能收到终态
            final_state = "error"
            final_reason = "unexpected"
            final_message = f"刷新任务内部错误：{type(exc).__name__}: {exc}"
        finally:
            self._drop_client()
            if self._turn_unresolved:
                final_state, final_reason, final_message = "error", "turn_unconfirmed", self._arbiter.blocked
            event = {
                "type": "state",
                "state": final_state,
                "reason_code": final_reason,
                "message": final_message,
                "completed_pings": self._completed_pings,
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
        candidate_reset: int | None = None
        self._set_state("starting", f"正在启动刷新任务：{cfg.thread_title}", next_at=None)
        self._log(
            f"{'周重置后接手' if cfg.after_weekly else '每日唤醒'}已启用，每日 {cfg.window_start}–{cfg.window_end}（北京时间），"
            f"固定聊天“{cfg.thread_title}”。"
        )
        if self._last_ping_at > 0:
            self._log(f"上次唤醒时间：北京时间 {fmt_bjt(self._last_ping_at)}。")
        while True:
            self._raise_if_stopped()
            revision = self._arbiter.revision
            if self._arbiter.blocked:
                raise _RefreshTerminated("error", "turn_unconfirmed", self._arbiter.blocked)
            if self._await_weekly and self._arbiter.weekly_generation != self._weekly_generation:
                self._await_weekly = False
                self._log("续航已因周重置正常结束。已切换到每日时段，时段外不发消息。", "success")
            if self._arbiter.refresh_suspended or self._await_weekly:
                candidate_reset = None
                self._drop_client()
                state = "waiting_continuation" if self._arbiter.refresh_suspended else "waiting_weekly"
                if self._state != state:
                    if self._await_weekly:
                        message = "等待主任务因周重置结束，之后按每日时段检查。手动停止、固定到期和报错不会触发交接。"
                    else:
                        message = "续航任务优先，刷新已让位。运行、间隔、等待额度和暂停期间都不发送。"
                    self._set_state(state, message, next_at=None, yielded=True)
                self._wait_for_main(revision)
                continue
            now = self._now()
            if not in_daily_window(now, cfg.window_start, cfg.window_end):
                candidate_reset = None
                self._drop_client()
                next_start = next_window_start(now, cfg.window_start)
                self._set_state(
                    "waiting_window",
                    f"等待每日刷新时段 {cfg.window_start}–{cfg.window_end}（北京时间）；"
                    f"下次开始：{fmt_bjt(next_start, '%m-%d %H:%M')}。",
                    next_at=next_start,
                )
                self._wait_until(next_start)
                continue

            cooldown_until = self._cooldown_until()
            if cooldown_until > now:
                window_end = next_window_end(now, cfg.window_start, cfg.window_end)
                wake_at = min(cooldown_until, window_end)
                self._set_state(
                    "cooldown",
                    f"已尝试过唤醒，最早于北京时间 {fmt_bjt(cooldown_until, '%m-%d %H:%M:%S')} 再检查。"
                    + (" 本时段跳过。" if cooldown_until >= window_end else ""),
                    next_at=wake_at,
                )
                self._wait_until(wake_at)
                continue

            if self._client is None or not self._client.alive:
                if not self._connect_session():
                    continue

            client = self._client
            assert client is not None
            try:
                quota = client.read_rate_limits(should_cancel=self._control_cancel_requested)
            except CodexRequestCancelled:
                if self._stop_requested:
                    self._raise_if_stopped()
                continue
            except CodexConnectionError as exc:
                self._log_throttled("refresh-quota-conn", f"读取实时额度时连接断开：{exc}", "warning")
                self._drop_client()
                self._retry("Codex 连接已断开，稍后重连…")
                continue
            except CodexError as exc:
                self._log_throttled("refresh-quota-error", f"读取实时额度失败，稍后重试：{exc}", "warning")
                self._retry("读取实时额度失败，稍后重试…")
                continue

            if self._stop_requested:
                self._raise_if_stopped()
            if self._arbiter.refresh_suspended:
                continue
            now = self._now()
            if not in_daily_window(now, cfg.window_start, cfg.window_end):
                continue
            gate = evaluate_gate(quota, True, now=now)
            if not gate.allowed or not window_is_unused(quota, now):
                candidate_reset = None
                self._wait_for_window_reset(quota, now)
                continue

            # 满额未开窗时，本机读到的预计重置点会随查询时间向后移动。
            # 若刚有别的请求开始计时，百分比可能仍为 0，但重置点会固定。
            assert quota.five_hour is not None and quota.five_hour.resets_at is not None
            if candidate_reset is None:
                candidate_reset = quota.five_hour.resets_at
                end = next_window_end(now, cfg.window_start, cfg.window_end)
                target = now + min(IDLE_SAMPLE_SECONDS, (end - now) / 2)
                self._set_state("checking_window", "额度显示满额，正在复查 5 小时计时是否已经启动。", next_at=target)
                self._wait_until(target)
                continue
            prior_reset, candidate_reset = candidate_reset, None
            if quota.five_hour.resets_at <= prior_reset:
                # 容许短暂缓存。下次检查时，已固定的重置点会落在五小时容差之外。
                self._retry("重置时间没有向后移动，暂不发送，稍后再核对。", RESET_CLOCK_TOLERANCE + 1)
                continue

            if not self._thread_resumed and not self._resume_chat(client):
                continue
            outcome = self._attempt_ping()
            self._drop_client()
            if self._turn_unresolved:
                raise _RefreshTerminated("error", "turn_unconfirmed", self._arbiter.blocked)
            if outcome == "retry":
                self._retry("唤醒未完成，等待后重新检查额度…", REFRESH_RETRY_SECONDS)

    def _wait_for_window_reset(self, quota: QuotaSnapshot, now: float) -> None:
        """以服务端重置时刻 Y 和本次时段结束时间比较，跨午夜也按完整时间戳。"""
        cfg = self.config
        end = next_window_end(now, cfg.window_start, cfg.window_end)
        gate = evaluate_gate(quota, True, now=now)
        five, weekly = quota.five_hour, quota.weekly
        state = "waiting_refresh" if gate.allowed else "waiting_quota"
        message = gate_message(gate, now) if not gate.allowed else "尚不能确认 5 小时计时是否已开启，稍后复查。"
        reset = None
        if gate.code not in ("unexpected_quota", "missing_five_hour", "missing_weekly"):
            if five and five.resets_at and now < five.resets_at <= now + FIVE_HOURS + RESET_CLOCK_TOLERANCE:
                if not window_is_unused(quota, now):
                    reset = five.resets_at
            if weekly and weekly.used_percent >= 100 and weekly.resets_at and weekly.resets_at > now:
                reset = max(reset or 0, weekly.resets_at)
        if reset is not None:
            stamp = fmt_bjt(reset, "%m-%d %H:%M:%S")
            if reset >= end:
                wake_at = next_window_start(now, cfg.window_start)
                message = f"预计 {stamp} 重置，已到或超过 {cfg.window_end}。跳过本时段，下一次 {fmt_bjt(wake_at, '%m-%d %H:%M')} 检查。"
            else:
                wake_at = reset + RESET_GRACE_SECONDS if reset + RESET_GRACE_SECONDS + IDLE_SAMPLE_SECONDS < end else reset
                message = f"预计 {stamp} 重置，仍在时段内。到时复查，确认可用后唤醒一次。"
        else:
            wake_at = min(end, now + REFRESH_POLL_SECONDS)
        if self._thread_resumed or wake_at >= end or wake_at - now > 60:
            self._drop_client()
        self._set_state(state, message, next_at=wake_at, reset_at=reset, gate_code=gate.code)
        self._wait_until(wake_at)

    def _retry(self, message: str, delay: float = REFRESH_RETRY_SECONDS) -> None:
        self._set_state("waiting_retry", message, next_at=self._now() + delay)
        self._wait_until(self._now() + delay)

    # ------------------------------------------------------------------ connection
    def _connect_session(self) -> bool:
        self._drop_client()
        self._set_state("starting", "正在读取实时额度…", next_at=None)
        client: CodexClient | None = None
        try:
            client = self._client_factory()
            starter = getattr(client, "start", None)
            if callable(starter):
                starter()
            self._client = client
            return True
        except Exception as exc:
            self._close_quietly(client)
            self._log_throttled("refresh-connect", f"刷新任务连接失败：{exc}", "warning")
            self._retry("连接 Codex 失败，稍后重试…")
            return False

    def _resume_chat(self, client: CodexClient) -> bool:
        # 仅在即将发送时占用聊天。等待额度/时段时无需恢复聊天。
        cfg = self.config
        self._client = None
        try:
            result = client.request(
                "thread/resume",
                {"threadId": cfg.thread_id, "excludeTurns": True},
                timeout=90.0,
                should_cancel=self._control_cancel_requested,
            )
        except CodexRequestCancelled:
            self._close_quietly(client)
            if self._stop_requested:
                self._raise_if_stopped()
            return False
        except CodexConnectionError as exc:
            self._close_quietly(client)
            self._log_throttled("refresh-resume-conn", f"连接刷新聊天时断开：{exc}", "warning")
            self._retry("连接 Codex 失败，稍后重试…")
            return False
        except CodexRPCError as exc:
            self._close_quietly(client)
            lowered = str(exc).lower()
            if "active writer" in lowered or "already has" in lowered or "in use" in lowered:
                self._log_throttled(
                    "refresh-thread-busy",
                    "刷新聊天正被 Codex 桌面版或另一个任务占用。请完全退出 Codex 桌面版；"
                    "如果这个聊天刚被续航任务使用，请换一个聊天或重启本程序，然后等待重试。",
                    "warning",
                    30.0,
                )
                self._retry("刷新聊天被占用，稍后重试…", 30.0)
                return False
            raise _RefreshTerminated("error", "resume_failed", f"无法恢复刷新聊天：{exc}") from exc
        except CodexError as exc:
            self._close_quietly(client)
            self._log_throttled("refresh-resume-error", f"恢复刷新聊天失败：{exc}", "warning")
            self._retry("恢复刷新聊天失败，稍后重试…")
            return False
        except Exception as exc:
            self._close_quietly(client)
            self._log_throttled("refresh-start-error", f"启动刷新任务连接失败：{exc}", "warning")
            self._retry("启动 Codex 连接失败，稍后重试…")
            return False
        if not isinstance(result, dict):
            self._close_quietly(client)
            raise _RefreshTerminated("error", "resume_failed", "Codex 没有返回被恢复聊天的信息。")
        thread = result.get("thread") or {}
        status = thread.get("status") if isinstance(thread, dict) else None
        status_type = status.get("type") if isinstance(status, dict) else None
        if not isinstance(thread, dict) or thread.get("id") != cfg.thread_id:
            self._close_quietly(client)
            raise _RefreshTerminated("error", "thread_mismatch", "刷新聊天 ID 与选择不符，已停止。")
        if status_type == "active":
            self._close_quietly(client)
            self._log_throttled("refresh-thread-active", "刷新聊天正在执行其他轮次，暂时不使用它。", "warning", 30.0)
            self._retry("刷新聊天正忙，稍后重试…", 30.0)
            return False
        actual_cwd = thread.get("cwd") if isinstance(thread, dict) else None
        actual_cwd = actual_cwd or result.get("cwd")
        if actual_cwd and cfg.cwd and norm_path(str(actual_cwd)) != norm_path(cfg.cwd):
            self._close_quietly(client)
            raise _RefreshTerminated(
                "error", "project_mismatch", "刷新聊天的项目目录与列表记录不一致，为安全起见已停止刷新任务。"
            )
        self._client = client
        self._thread_resumed = True
        self._event_cursor = client.current_event_seq()
        self._log(f"已连接刷新聊天：{cfg.thread_title}（项目目录 {cfg.cwd}）；沿用该聊天的审批与沙盒设置。", "success")
        return True

    @staticmethod
    def _close_quietly(client: Any) -> None:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ send
    def _attempt_ping(self) -> str:
        cfg = self.config
        if not self._arbiter.try_begin_refresh_turn():
            return "yielded"
        previous_last_ping, previous_limit = self._last_ping_at, self._not_before
        try:
            if self._stop_requested:
                self._raise_if_stopped()
            if self._arbiter.continuation_active:
                return "yielded"
            client = self._client
            if client is None or not client.alive:
                return "retry"

            try:
                previous_latest_turn_id = self._preflight_latest_turn(client)
            except _RefreshRetry as exc:
                if self._stop_requested:
                    self._raise_if_stopped()
                if self._arbiter.continuation_active:
                    return "yielded"
                self._log_throttled("refresh-preflight-retry", str(exc), "warning", 20.0)
                return "retry"

            # 申请到发送资格后再读一次实时额度，避免使用已经过期的快照。
            try:
                quota: QuotaSnapshot = client.read_rate_limits(should_cancel=self._control_cancel_requested)
            except CodexRequestCancelled:
                if self._stop_requested:
                    self._raise_if_stopped()
                return "yielded"
            except CodexConnectionError as exc:
                self._log(f"刷新任务读取实时额度时连接断开：{exc}", "warning")
                self._drop_client()
                return "retry"
            except CodexError as exc:
                self._log_throttled("refresh-attempt-quota", f"刷新任务读取实时额度失败：{exc}", "warning")
                return "retry"
            if self._stop_requested:
                self._raise_if_stopped()
            if self._arbiter.continuation_active:
                return "yielded"
            now = self._now()
            gate = evaluate_gate(quota, True, now=now)
            if (
                not gate.allowed
                or not window_is_unused(quota, now)
                or not in_daily_window(now, cfg.window_start, cfg.window_end)
            ):
                return "not_ready"
            if now < self._cooldown_until():
                return "not_ready"

            # 从这里开始视为一次“已尝试唤醒”：先记录再发送，即使随后超时或进程崩溃，
            # 也会在至少 5 小时内阻止重复发送，避免连续消耗额度。
            self._checkpoint(now, now + REFRESH_COOLDOWN_SECONDS, "sending")
            self._set_state(
                "sending",
                f"正在向“{cfg.thread_title}”发送唤醒词“{cfg.prompt}”…",
                turn_started_at=now,
            )
            self._log(
                f"触发唤醒：北京时间 {fmt_bjt(now, '%H:%M:%S')}，5 小时额度已刷新为满额；"
                f"向“{cfg.thread_title}”发送“{cfg.prompt}”。",
                "info",
            )
            client_message_id = str(uuid.uuid4())
            params: dict[str, Any] = {
                "threadId": cfg.thread_id,
                "input": [{"type": "text", "text": cfg.prompt, "text_elements": []}],
                "clientUserMessageId": client_message_id,
            }
            # 写盘和队列回调也可能跨过窗口边界。启动请求发出后先拿到轮次 ID 才能安全中断。
            def cancelled_before_send() -> bool:
                return self._control_cancel_requested() or not in_daily_window(
                    self._now(), cfg.window_start, cfg.window_end
                )

            if cancelled_before_send():
                self._checkpoint(previous_last_ping, previous_limit, "cancelled")
                return "yielded"
            self._turn_unresolved = True
            try:
                result = client.request(
                    "turn/start", params, timeout=10.0, should_cancel=cancelled_before_send,
                    cancel_after_send=False,
                )
            except CodexRequestCancelled as exc:
                if exc.sent:
                    self._log(
                        "唤醒轮次的启动请求已发出但等待期间被停止/续航任务抢占；"
                        "为避免留下无人管理的轮次，已断开刷新任务的 Codex 连接。",
                        "warning",
                    )
                    self._drop_client()
                else:
                    self._turn_unresolved = False
                    self._checkpoint(previous_last_ping, previous_limit, "cancelled")
                if self._stop_requested:
                    self._raise_if_stopped()
                return "yielded"
            except CodexRPCError as exc:
                # 服务端明确返回错误：turn/start 没有成功，回滚冷却记录。
                self._turn_unresolved = False
                self._checkpoint(previous_last_ping, previous_limit, "not_sent")
                text = str(exc)
                lowered = text.lower()
                if "active writer" in lowered or "already has an active" in lowered or "in use" in lowered:
                    self._log_throttled("refresh-start-busy", "发送唤醒词时刷新聊天被占用，稍后重试。", "warning", 20.0)
                    return "retry"
                if self._is_quota_text(text):
                    self._log_throttled("refresh-start-quota", f"发送唤醒词被额度限制：{exc}", "warning", 20.0)
                    return "retry"
                if self._is_transient_text(text):
                    self._log_throttled("refresh-start-transient", f"发送唤醒词失败，稍后重试：{exc}", "warning", 20.0)
                    return "retry"
                raise _RefreshTerminated("error", "start_failed", f"Codex 拒绝发送唤醒词：{exc}") from exc
            except CodexTimeoutError as exc:
                # 服务端可能已经收到 turn/start，保留冷却记录，避免重复发送。
                self._log(
                    f"发送唤醒词等待响应超时（{exc}）。保留冷却记录，断开连接并停止自动发送。",
                    "warning",
                )
                self._drop_client()
                return "retry"
            except CodexConnectionError as exc:
                self._log(f"发送唤醒词时 Codex 连接断开：{exc}；这次尝试仍计入 5 小时冷却。", "warning")
                self._drop_client()
                return "retry"
            except CodexError as exc:
                self._log(f"发送唤醒词失败：{exc}；这次尝试仍计入 5 小时冷却。", "warning")
                self._drop_client()
                return "retry"

            if not isinstance(result, dict) or not isinstance(result.get("turn"), dict):
                self._log("Codex 没有返回有效的唤醒轮次状态；断开刷新连接并保留冷却记录。", "warning")
                self._drop_client()
                return "retry"
            turn = result["turn"]
            turn_id = turn.get("id")
            if not turn_id:
                self._log("Codex 返回的唤醒轮次没有 ID；断开刷新连接并保留冷却记录。", "warning")
                self._drop_client()
                return "retry"
            if previous_latest_turn_id is not None and str(turn_id) == previous_latest_turn_id:
                self._log(
                    "Codex 把唤醒词返回成了发送前就已存在的轮次，可能被并入其他任务；已断开刷新连接并停止刷新任务。",
                    "error",
                )
                self._drop_client()
                raise _RefreshTerminated(
                    "error", "steer_detected", "唤醒词被并入其他轮次，刷新任务已停止；请到 Codex 检查该聊天。"
                )
            ownership = self._verify_turn_ownership(client, str(turn_id), client_message_id)
            if ownership != "ok":
                return ownership
            self._active_turn_id = str(turn_id)
            self._set_state(
                "sending",
                "唤醒词已发送，正在等待 Codex 回复本轮完成…",
                turn_id=str(turn_id),
                turn_started_at=now,
            )
            while True:
                if self._now() >= now + PING_MAX_SECONDS or not in_daily_window(self._now(), cfg.window_start, cfg.window_end):
                    self._interrupt_active_turn(str(turn_id))
                    self._log("已到时段末尾或唤醒轮次已满 60 秒，已请求中断，保留冷却记录。", "warning")
                    return "yielded"
                if self._stop_requested or self._arbiter.continuation_active:
                    stopping = self._stop_requested
                    self._interrupt_active_turn(str(turn_id))
                    if stopping:
                        self._log("刷新任务停止，已请求中断当前唤醒轮次。", "warning")
                        raise _RefreshTerminated("stopped", "manual_stop", "刷新任务已停止，并已请求中断当前唤醒轮次。")
                    self._log("续航任务启动，刷新任务已中断当前唤醒轮次并让位；续航任务将在释放后继续。", "warning")
                    return "yielded"
                try:
                    completed = self._pump_events(0.2)
                except CodexConnectionError as exc:
                    self._log(f"等待唤醒轮次完成时 Codex 连接断开：{exc}；保留 5 小时冷却记录。", "warning")
                    self._drop_client()
                    return "retry"
                if completed is None:
                    continue
                self._turn_unresolved = False
                self._active_turn_id = None
                status = str(completed.get("status") or "")
                if status == "completed":
                    self._completed_pings += 1
                    confirmed_reset = self._check_after_ping(client)
                    excerpt = _extract_agent_excerpt(completed)
                    self._log(f"唤醒词已发送并完成（累计 {self._completed_pings} 次）。", "success")
                    if excerpt:
                        self._log(f"刷新聊天回复：{excerpt}", "reply")
                    self._emit(
                        {
                            "type": "ping_ok",
                            "confirmed_reset": confirmed_reset,
                            "completed": self._completed_pings,
                            "prompt": cfg.prompt,
                            "thread_title": cfg.thread_title,
                            "excerpt": excerpt,
                            "at": self._now(),
                        }
                    )
                    return "sent"
                if status == "failed":
                    error = completed.get("error") if isinstance(completed.get("error"), dict) else None
                    kind = classify_turn_error(error)
                    summary = _error_summary(error)
                    interactive = client.take_interactive_request()
                    if interactive:
                        raise _RefreshTerminated(
                            "error",
                            "interactive_required",
                            f"Codex 对唤醒词请求了人工交互（{interactive}），刷新任务已停止。"
                            "请先手动处理刷新聊天，或换一个不需要人工交互的聊天作为刷新聊天。",
                        )
                    if kind == "quota":
                        self._log(f"唤醒词轮次因额度限制未完成：{summary}；等待下一次刷新周期。", "warning")
                        return "retry"
                    if kind == "auth":
                        raise _RefreshTerminated("error", "auth", f"Codex 登录已失效或没有权限：{summary}。请重新登录 Codex。")
                    if kind == "context":
                        raise _RefreshTerminated(
                            "error",
                            "context_window",
                            "刷新聊天的上下文窗口已满。请在 Codex 中压缩该聊天，或换一个聊天作为刷新聊天。",
                        )
                    if kind == "transient":
                        self._log(f"唤醒词轮次暂时失败：{summary}；稍后重试。", "warning")
                        return "retry"
                    raise _RefreshTerminated("error", "turn_failed", f"唤醒词轮次失败：{summary}。刷新任务已停止。")
                if status == "interrupted":
                    if self._stop_requested:
                        self._raise_if_stopped()
                    if self._arbiter.continuation_active:
                        return "yielded"
                    self._log("唤醒词轮次被意外中断；刷新任务继续运行，等待下一次刷新周期。", "warning")
                    return "retry"
                raise _RefreshTerminated(
                    "error", "turn_failed", f"唤醒词轮次返回了无法识别的状态：{status or '空'}。刷新任务已停止。"
                )
        finally:
            self._active_turn_id = None
            if self._turn_unresolved:
                self._arbiter.block("刷新轮次结束未确认，已禁止自动交接。请核对聊天后重新打开助手。")
            self._arbiter.end_refresh_turn()

    def _check_after_ping(self, client: CodexClient) -> int | None:
        try:
            quota = client.read_rate_limits(timeout=8.0, should_cancel=self._control_cancel_requested)
        except CodexError:
            quota = None
        now = self._now()
        five = quota.five_hour if quota is not None else None
        if (quota and quota.limit_id == "codex" and five and five.window_minutes == 300
                and five.resets_at and now < five.resets_at <= now + FIVE_HOURS + RESET_CLOCK_TOLERANCE
                and (five.used_percent > 0 or five.resets_at < now + FIVE_HOURS - RESET_CLOCK_TOLERANCE)):
            limit = max(self._cooldown_until(), five.resets_at + RESET_GRACE_SECONDS)
            self._checkpoint(self._last_ping_at, limit, "confirmed")
            self._log(f"已观察到 5 小时计时，预计北京时间 {fmt_bjt(five.resets_at)} 重置。", "success")
            return five.resets_at
        self._log("唤醒消息已完成，计时尚未确认。已保留冷却记录，不会立即补发。", "warning")
        return None

    # ------------------------------------------------------------------ preflight/verify
    def _preflight_latest_turn(self, client: CodexClient) -> str | None:
        cfg = self.config
        try:
            read = client.request(
                "thread/read",
                {"threadId": cfg.thread_id, "includeTurns": False},
                timeout=15.0,
                should_cancel=self._control_cancel_requested,
            )
        except CodexRequestCancelled:
            if self._stop_requested:
                self._raise_if_stopped()
            raise _RefreshRetry("刷新任务在发送前被续航任务抢占，已让位。")
        except CodexConnectionError as exc:
            self._drop_client()
            raise _RefreshRetry(f"发送前检查刷新聊天时连接断开：{exc}") from exc
        except CodexError as exc:
            raise _RefreshRetry(f"发送前无法确认刷新聊天是否空闲：{exc}") from exc
        thread = read.get("thread") if isinstance(read, dict) else None
        status = (thread or {}).get("status") or {}
        status_type = status.get("type") if isinstance(status, dict) else None
        if status_type == "active":
            raise _RefreshRetry("刷新聊天正在执行其他轮次，暂不发送唤醒词。")
        if not isinstance(thread, dict) or thread.get("id") != cfg.thread_id:
            raise _RefreshTerminated("error", "thread_mismatch", "未能确认刷新聊天 ID，已停止。")
        if status_type not in ("idle", "systemError"):
            raise _RefreshRetry(f"Codex 没有确认刷新聊天空闲（状态：{status_type}），暂不发送。")
        try:
            listed = client.request(
                "thread/turns/list",
                {"threadId": cfg.thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"},
                timeout=15.0,
                should_cancel=self._control_cancel_requested,
            )
        except CodexRequestCancelled:
            if self._stop_requested:
                self._raise_if_stopped()
            raise _RefreshRetry("刷新任务在检查最近轮次时被续航任务抢占，已让位。")
        except CodexConnectionError as exc:
            self._drop_client()
            raise _RefreshRetry(f"发送前检查刷新聊天最近轮次时连接断开：{exc}") from exc
        except CodexError as exc:
            raise _RefreshRetry(f"发送前无法读取刷新聊天的最近轮次：{exc}") from exc
        data = listed.get("data") if isinstance(listed, dict) else None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            latest = data[0].get("id")
            return str(latest) if latest else None
        return None

    def _verify_turn_ownership(self, client: CodexClient, turn_id: str, client_message_id: str) -> str:
        """确认 turn/start 返回的是本次新建的独立轮次（与续航引擎相同的安全校验）。"""
        cfg = self.config
        deadline = self._mono() + 6.0
        # 请求已发出，即便主任务到达，也要先核对唯一标记，才能安全中断并交接。
        while True:
            try:
                listed = client.request(
                    "thread/turns/list",
                    {"threadId": cfg.thread_id, "limit": 5, "sortDirection": "desc", "itemsView": "summary"},
                    timeout=max(0.05, min(4.0, deadline - self._mono())),
                )
            except CodexRequestCancelled:
                self._drop_client()
                if self._stop_requested:
                    self._raise_if_stopped()
                return "yielded"
            except CodexConnectionError as exc:
                self._log(f"核对唤醒轮次归属时连接断开：{exc}；保留 5 小时冷却记录。", "warning")
                self._drop_client()
                return "retry"
            except CodexError as exc:
                self._log(f"唤醒词已发送但无法读取最近轮次（{exc}）；已断开刷新连接，稍后按冷却记录重试。", "warning")
                self._drop_client()
                return "retry"
            records = listed.get("data") if isinstance(listed, dict) else None
            if not isinstance(records, list):
                self._log("唤醒词已发送但 Codex 返回了无法解析的历史列表；已断开刷新连接。", "warning")
                self._drop_client()
                return "retry"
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
                    own_message = len(user_messages) == 1 and user_messages[0].get("clientId") == client_message_id
                    if own_message:
                        return "ok"
                    self._log(
                        "发送后核对发现唤醒词不是本工具新建的独立轮次，可能被并入了其他正在运行的轮次；"
                        "已断开刷新连接并停止刷新任务。",
                        "error",
                    )
                    self._drop_client()
                    raise _RefreshTerminated(
                        "error",
                        "steer_detected",
                        "唤醒词被并入其他轮次，刷新任务已停止；请到 Codex 检查该聊天。",
                    )
            if self._mono() >= deadline:
                self._log(
                    "唤醒词已发送，但 6 秒内无法确认它属于本次独立轮次；已断开刷新连接，"
                    "并保留 5 小时冷却记录，不会立即重发。",
                    "warning",
                )
                self._drop_client()
                return "retry"
            (self._sleep_fn or time.sleep)(0.05)

    # ------------------------------------------------------------------ events/interrupt
    def _pump_events(self, timeout: float) -> dict[str, Any] | None:
        client = self._client
        if client is None:
            raise CodexConnectionError("刷新任务尚未连接 Codex。")
        try:
            events, cursor, alive = client.wait_events(self._event_cursor, timeout)
        except CodexEventGapError as exc:
            raise _RefreshTerminated(
                "error",
                "event_gap",
                "Codex 通知积压超过缓冲上限，无法确认唤醒轮次是否结束；刷新任务已停止，请重新启动。",
            ) from exc
        self._event_cursor = cursor
        completed: dict[str, Any] | None = None
        for message in events:
            method = message.get("method")
            params = message.get("params") or {}
            if not isinstance(params, dict):
                params = {}
            if method == "turn/completed":
                turn = params.get("turn")
                if (
                    isinstance(turn, dict)
                    and params.get("threadId") == self.config.thread_id
                    and turn.get("id") == self._active_turn_id
                ):
                    completed = turn
            elif method == "error":
                if params.get("threadId") == self.config.thread_id and params.get("turnId") == self._active_turn_id:
                    error = params.get("error") or {}
                    if not params.get("willRetry"):
                        self._log_throttled(
                            "refresh-server-error",
                            f"Codex 报告错误：{_error_summary(error)}",
                            "warning",
                            20.0,
                        )
        if completed is not None:
            return completed
        if not alive:
            raise CodexConnectionError("Codex app-server 进程已意外退出。")
        return None

    def _interrupt_active_turn(self, turn_id: str) -> None:
        client = self._client
        if client is None:
            return
        cfg = self.config
        try:
            client.request(
                "turn/interrupt",
                {"threadId": cfg.thread_id, "turnId": turn_id},
                timeout=8.0,
            )
        except CodexConnectionError as exc:
            self._log(f"刷新任务的中断请求未能发出：{exc}", "warning")
            return
        except CodexError as exc:
            self._log(f"刷新任务的中断请求返回异常，将继续确认本轮是否结束：{exc}", "warning")
        deadline = self._mono() + REFRESH_INTERRUPT_CONFIRM_SECONDS
        while self._mono() < deadline:
            try:
                events, cursor, alive = client.wait_events(self._event_cursor, 0.2)
            except CodexEventGapError:
                self._log("中断后的通知缓冲丢失，无法确认唤醒轮次是否结束；将断开刷新连接。", "warning")
                self._drop_client()
                return
            except Exception:
                self._drop_client()
                return
            self._event_cursor = cursor
            for message in events:
                if message.get("method") == "turn/completed":
                    params = message.get("params") or {}
                    turn = params.get("turn") or {}
                    if params.get("threadId") == cfg.thread_id and turn.get("id") == turn_id:
                        self._turn_unresolved = False
                        self._log("唤醒轮次已确认中断/结束。", "info")
                        return
            if not alive:
                return
        self._log(
            "已发送中断请求，但 8 秒内没有收到唤醒轮次结束确认；将断开刷新任务的 Codex 连接，确保不会留下继续运行的轮次。",
            "warning",
        )
        self._drop_client()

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


__all__ = [
    "RefreshConfig",
    "RefreshEngine",
    "in_daily_window",
    "next_window_start",
    "next_window_end",
    "REFRESH_COOLDOWN_SECONDS",
    "REFRESH_FULL_TOLERANCE",
]
