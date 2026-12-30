from __future__ import annotations

import threading
import time
import unittest
from datetime import datetime
from typing import Any

from codex_continue.arbiter import TaskArbiter
from codex_continue.engine import ContinueEngine, RunConfig
from codex_continue.quota import QuotaSnapshot, RateWindow
from codex_continue.refresh import (
    REFRESH_COOLDOWN_SECONDS,
    RefreshConfig,
    RefreshEngine,
    in_daily_window,
    next_window_end,
    next_window_start,
)
from codex_continue.timeutil import BJT

from tests.fake_backend import FakeClient, FakeClock


def bjt_ts(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=BJT).timestamp()


def full_quota(now: float, *, five_used: float = 0.0, five_reset: float | None = None,
               weekly_used: float = 5.0, weekly_reset: float | None = None,
               allowed: bool | None = True, spend: bool | None = False) -> QuotaSnapshot:
    return QuotaSnapshot(
        five_hour=RateWindow(
            five_used,
            300,
            # 未启动的 300 分钟窗口，预估重置点随当前时间往后移动。
            int(five_reset if five_reset is not None else now + 5 * 3600),
        ),
        weekly=RateWindow(
            weekly_used,
            10080,
            int(weekly_reset if weekly_reset is not None else now + 3 * 86400),
        ),
        ordinary_usage_allowed=allowed,
        spend_control_reached=spend,
        plan_type="plus",
    )


class RefreshEngineTestBase(unittest.TestCase):
    def make_engine(
        self,
        wall: float,
        quota_fn: Any,
        *,
        window_start: str = "06:00",
        window_end: str = "09:00",
        prompt: str = "叮咚鸡",
        last_ping_at: float | None = None,
        arbiter: TaskArbiter | None = None,
        turn_duration: float = 5.0,
        stop_after_pings: int | None = 1,
        horizon: float | None = None,
        thread_status: str = "idle",
        resume_error: str | None = None,
        on_sleep: Any = None,
    ):
        clock = FakeClock(start=wall)
        client = FakeClient(clock, quota_fn, turn_duration=turn_duration)
        client.thread_status = thread_status
        client.resume_error = resume_error
        arbiter = arbiter or TaskArbiter()
        events: list[dict[str, Any]] = []
        holder: dict[str, Any] = {"engine": None}

        def emit(event: dict[str, Any]) -> None:
            events.append(dict(event))
            if event.get("type") == "ping_ok":
                completed = sum(1 for e in events if e.get("type") == "ping_ok")
                if stop_after_pings is not None and completed >= stop_after_pings:
                    holder["engine"].request_stop()

        def sleep_fn(seconds: float) -> None:
            clock.advance(seconds)
            client._run_actions()
            if on_sleep is not None:
                on_sleep(clock, client)
            if horizon is not None and clock.wall >= horizon:
                holder["engine"].request_stop()

        config = RefreshConfig(
            thread_id="refresh-thread",
            thread_title="刷新聊天",
            cwd=r"D:\demo\project",
            prompt=prompt,
            window_start=window_start,
            window_end=window_end,
        )
        def new_client():
            # 记录保留在同一个模拟后端，生产代码每次重新连接都会创建新对象。
            client.alive = True
            return client
        engine = RefreshEngine(
            config,
            emit,
            arbiter=arbiter,
            client_factory=new_client,
            now_fn=clock.time,
            mono_fn=clock.monotonic,
            sleep_fn=sleep_fn,
            last_ping_at=last_ping_at,
        )
        holder["engine"] = engine
        return engine, client, clock, events, arbiter

    def run_engine(self, engine: RefreshEngine, timeout: float = 5.0) -> None:
        engine.start()
        engine.join(timeout)
        self.assertTrue(engine.finished, "刷新引擎在超时前未结束")


class RefreshTimeTests(unittest.TestCase):
    def test_daily_window_boundaries_and_overnight(self):
        morning = bjt_ts(2026, 12, 29, 6, 0)
        self.assertTrue(in_daily_window(morning, "06:00", "09:00"))
        self.assertTrue(in_daily_window(morning + 3599, "06:00", "09:00"))
        self.assertFalse(in_daily_window(morning - 1, "06:00", "09:00"))
        self.assertFalse(in_daily_window(morning + 3 * 3600, "06:00", "09:00"))
        # 跨午夜：23:00–07:00
        evening = bjt_ts(2026, 12, 29, 23, 30)
        self.assertTrue(in_daily_window(evening, "23:00", "07:00"))
        self.assertTrue(in_daily_window(bjt_ts(2026, 12, 30, 2, 0), "23:00", "07:00"))
        self.assertFalse(in_daily_window(bjt_ts(2026, 12, 30, 7, 0), "23:00", "07:00"))
        self.assertFalse(in_daily_window(bjt_ts(2026, 12, 30, 10, 0), "23:00", "07:00"))

    def test_next_window_start_and_end(self):
        before = bjt_ts(2026, 12, 29, 5, 0)
        self.assertEqual(next_window_start(before, "06:00"), bjt_ts(2026, 12, 29, 6, 0))
        inside = bjt_ts(2026, 12, 29, 6, 30)
        self.assertEqual(next_window_start(inside, "06:00"), bjt_ts(2026, 12, 30, 6, 0))
        self.assertEqual(next_window_end(inside, "06:00", "09:00"), bjt_ts(2026, 12, 29, 9, 0))
        overnight_evening = bjt_ts(2026, 12, 29, 23, 30)
        self.assertEqual(next_window_end(overnight_evening, "23:00", "07:00"), bjt_ts(2026, 12, 30, 7, 0))
        overnight_morning = bjt_ts(2026, 12, 30, 2, 0)
        self.assertEqual(next_window_end(overnight_morning, "23:00", "07:00"), bjt_ts(2026, 12, 30, 7, 0))

    def test_refresh_config_validation(self):
        with self.assertRaises(ValueError):
            RefreshConfig("id", "title", r"D:\demo\project", prompt="  ")
        with self.assertRaises(ValueError):
            RefreshConfig("id", "title", r"D:\demo\project", window_start="6:00", window_end="6:00")
        with self.assertRaises(ValueError):
            RefreshConfig("id", "title", r"D:\demo\project", window_start="25:00", window_end="09:00")
        config = RefreshConfig("id", "title", r"D:\demo\project", window_start="6:05", window_end="9:30")
        self.assertEqual((config.window_start, config.window_end), ("06:05", "09:30"))


class ArbiterTests(unittest.TestCase):
    def test_arbiter_blocks_refresh_when_continuation_active(self):
        arbiter = TaskArbiter()
        self.assertTrue(arbiter.try_begin_refresh_turn())
        arbiter.end_refresh_turn()
        arbiter.begin_continuation()
        self.assertTrue(arbiter.continuation_active)
        self.assertFalse(arbiter.try_begin_refresh_turn())
        self.assertFalse(arbiter.refresh_turn_active)
        arbiter.end_continuation()
        self.assertTrue(arbiter.try_begin_refresh_turn())
        arbiter.end_refresh_turn()

    def test_continuation_waits_for_inflight_refresh_turn(self):
        arbiter = TaskArbiter()
        self.assertTrue(arbiter.try_begin_refresh_turn())
        result: dict[str, Any] = {}
        thread = threading.Thread(
            target=lambda: result.setdefault("value", arbiter.wait_until_refresh_idle(None, poll_seconds=0.01))
        )
        thread.start()
        time.sleep(0.08)
        self.assertTrue(thread.is_alive())
        arbiter.begin_continuation()
        self.assertFalse(arbiter.try_begin_refresh_turn())
        arbiter.end_refresh_turn()
        thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result.get("value"))

    def test_wait_can_be_cancelled(self):
        arbiter = TaskArbiter()
        self.assertTrue(arbiter.try_begin_refresh_turn())
        flag = {"cancel": False}
        result: dict[str, Any] = {}
        thread = threading.Thread(
            target=lambda: result.setdefault(
                "value", arbiter.wait_until_refresh_idle(lambda: flag["cancel"], poll_seconds=0.01)
            )
        )
        thread.start()
        flag["cancel"] = True
        thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertFalse(result.get("value"))
        arbiter.end_refresh_turn()


class RefreshEngineTests(RefreshEngineTestBase):
    def test_sends_wake_prompt_once_when_full_inside_window(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        engine, client, clock, events, _ = self.make_engine(
            wall, lambda now: full_quota(now)
        )
        self.run_engine(engine)
        self.assertEqual(len(client.turns_started), 1)
        params = client.turns_started[0]["params"]
        self.assertEqual(params["threadId"], "refresh-thread")
        self.assertEqual(params["input"][0]["text"], "叮咚鸡")
        self.assertNotIn("approvalPolicy", params)
        self.assertEqual(sum(1 for e in events if e.get("type") == "ping_ok"), 1)
        self.assertIn("sending", [e.get("state") for e in events if e.get("type") == "state"])
        self.assertAlmostEqual(engine.last_ping_at, wall + 2, places=3)
        self.assertGreaterEqual(client.close_calls, 1)
        self.assertIn("已连接刷新聊天", " ".join(str(e.get("message", "")) for e in events if e.get("type") == "log"))

    def test_outside_window_waits_until_window_start(self):
        wall = bjt_ts(2026, 12, 29, 5, 0)
        engine, client, clock, events, _ = self.make_engine(
            wall, lambda now: full_quota(now), stop_after_pings=1
        )
        self.run_engine(engine)
        self.assertEqual(len(client.turns_started), 1)
        self.assertAlmostEqual(client.turns_started[0]["at"], bjt_ts(2026, 12, 29, 6, 0, 2), places=3)
        states = [e.get("state") for e in events if e.get("type") == "state"]
        self.assertIn("waiting_window", states)

    def test_after_window_end_does_not_send(self):
        wall = bjt_ts(2026, 12, 29, 9, 0)
        engine, client, clock, events, _ = self.make_engine(
            wall,
            lambda now: full_quota(now),
            horizon=wall + 2 * 3600,
            stop_after_pings=None,
        )
        self.run_engine(engine)
        self.assertEqual(client.turns_started, [])
        states = [e.get("state") for e in events if e.get("type") == "state"]
        self.assertIn("waiting_window", states)
        self.assertNotIn("sending", states)

    def test_cooldown_blocks_duplicate_ping_even_when_still_full(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        previous = wall - 3600
        engine, client, clock, events, _ = self.make_engine(
            wall,
            lambda now: full_quota(now),
            last_ping_at=previous,
            horizon=wall + 3 * 3600,
            stop_after_pings=None,
        )
        self.run_engine(engine)
        self.assertEqual(client.turns_started, [])
        self.assertAlmostEqual(engine.last_ping_at, previous, places=3)
        states = [e.get("state") for e in events if e.get("type") == "state"]
        self.assertIn("cooldown", states)

    def test_cooldown_expires_after_five_hours_in_long_daily_window(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        engine, client, clock, events, _ = self.make_engine(
            wall,
            lambda now: full_quota(now),
            window_start="00:00",
            window_end="23:59",
            stop_after_pings=2,
        )
        self.run_engine(engine)
        self.assertEqual(len(client.turns_started), 2)
        # 每次唤醒都需要两次相隔 2 秒的窗口采样。
        self.assertAlmostEqual(client.turns_started[0]["at"], wall + 2, places=3)
        self.assertAlmostEqual(
            client.turns_started[1]["at"], wall + REFRESH_COOLDOWN_SECONDS + 4, places=3
        )

    def test_full_quota_after_cooldown_sends_again(self):
        wall = bjt_ts(2026, 12, 29, 11, 30, 2)
        previous = wall - REFRESH_COOLDOWN_SECONDS
        engine, client, clock, events, _ = self.make_engine(
            wall,
            lambda now: full_quota(now),
            window_start="00:00",
            window_end="23:59",
            last_ping_at=previous,
            stop_after_pings=1,
        )
        self.run_engine(engine)
        self.assertEqual(len(client.turns_started), 1)
        self.assertAlmostEqual(client.turns_started[0]["at"], wall + 2, places=3)

    def test_waits_for_five_hour_reset_then_sends(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        reset_at = wall + 1800  # 07:00，仍在刷新时段内

        def quota_fn(now: float) -> QuotaSnapshot:
            if now < reset_at:
                return full_quota(now, five_used=100.0, five_reset=reset_at)
            return full_quota(now, five_used=0.0)

        engine, client, clock, events, _ = self.make_engine(
            wall, quota_fn, stop_after_pings=1, horizon=wall + 3 * 3600
        )
        self.run_engine(engine)
        self.assertEqual(len(client.turns_started), 1)
        self.assertGreaterEqual(client.turns_started[0]["at"], reset_at + 2.0 - 1e-6)
        states = [e.get("state") for e in events if e.get("type") == "state"]
        self.assertIn("waiting_quota", states)

    def test_weekly_exhausted_blocks_ping(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        engine, client, clock, events, _ = self.make_engine(
            wall,
            lambda now: full_quota(now, weekly_used=100.0, weekly_reset=now + 2 * 86400),
            horizon=wall + 30 * 60,
            stop_after_pings=None,
        )
        self.run_engine(engine)
        self.assertEqual(client.turns_started, [])
        state_events = [e for e in events if e.get("type") == "state" and e.get("state") == "waiting_quota"]
        self.assertTrue(state_events)
        self.assertEqual(state_events[-1].get("gate_code"), "weekly_exhausted")

    def test_used_five_hour_quota_does_not_send(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        engine, client, clock, events, _ = self.make_engine(
            wall,
            lambda now: full_quota(now, five_used=42.0, five_reset=now + 2 * 3600),
            horizon=wall + 30 * 60,
            stop_after_pings=None,
        )
        self.run_engine(engine)
        self.assertEqual(client.turns_started, [])
        states = [e.get("state") for e in events if e.get("type") == "state"]
        self.assertIn("waiting_refresh", states)

    def test_overnight_window_and_custom_prompt(self):
        wall = bjt_ts(2026, 12, 30, 2, 0)
        engine, client, clock, events, _ = self.make_engine(
            wall,
            lambda now: full_quota(now),
            window_start="23:00",
            window_end="07:00",
            prompt="测试勿回",
            stop_after_pings=1,
        )
        self.run_engine(engine)
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(client.turns_started[0]["params"]["input"][0]["text"], "测试勿回")

    def test_waits_while_continuation_task_is_active(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        arbiter = TaskArbiter()
        arbiter.begin_continuation()
        release_at = wall + 3.0
        marker = {"released_at": None}

        def on_sleep(clock: FakeClock, client: FakeClient) -> None:
            if marker["released_at"] is None and clock.wall >= release_at:
                marker["released_at"] = clock.wall
                arbiter.end_continuation()

        engine, client, clock, events, _ = self.make_engine(
            wall,
            lambda now: full_quota(now),
            arbiter=arbiter,
            stop_after_pings=1,
            on_sleep=on_sleep,
        )
        self.run_engine(engine)
        self.assertIsNotNone(marker["released_at"])
        self.assertEqual(len(client.turns_started), 1)
        self.assertGreaterEqual(client.turns_started[0]["at"], release_at - 1e-6)
        states = [e.get("state") for e in events if e.get("type") == "state"]
        self.assertIn("waiting_continuation", states)

    def test_continuation_start_interrupts_inflight_ping_and_refresh_yields(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        arbiter = TaskArbiter()
        events: list[dict[str, Any]] = []
        clock = FakeClock(start=wall)
        client = FakeClient(clock, lambda now: full_quota(now), turn_duration=60.0)
        holder: dict[str, Any] = {"engine": None}

        def emit(event: dict[str, Any]) -> None:
            events.append(dict(event))

        def sleep_fn(seconds: float) -> None:
            clock.advance(seconds)
            client._run_actions()
            if clock.wall >= wall + 3 * 3600:
                holder["engine"].request_stop()

        client.at(wall + 5, lambda: arbiter.begin_continuation())
        client.at(wall + 20, lambda: arbiter.end_continuation())
        config = RefreshConfig("refresh-thread", "刷新聊天", r"D:\demo\project")
        engine = RefreshEngine(
            config,
            emit,
            arbiter=arbiter,
            client_factory=lambda: client,
            now_fn=clock.time,
            mono_fn=clock.monotonic,
            sleep_fn=sleep_fn,
        )
        holder["engine"] = engine
        engine.start()
        engine.join(5.0)
        self.assertTrue(engine.finished)
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(len(client.interrupts), 1)
        self.assertLessEqual(client.interrupts[0]["at"], wall + 6.0)
        self.assertFalse(arbiter.refresh_turn_active)
        self.assertFalse(arbiter.continuation_active)
        states = [e.get("state") for e in events if e.get("type") == "state"]
        self.assertIn("waiting_continuation", states)
        self.assertEqual(sum(1 for e in events if e.get("type") == "ping_ok"), 0)

    def test_continuation_engine_waits_for_inflight_refresh_turn(self):
        wall = bjt_ts(2026, 12, 29, 6, 30)
        clock = FakeClock(start=wall)
        client = FakeClient(clock, lambda now: full_quota(now), turn_duration=100.0)
        arbiter = TaskArbiter()
        self.assertTrue(arbiter.try_begin_refresh_turn())
        order: list[str] = []
        original_request = client.request

        def wrapped_request(method: str, *args: Any, **kwargs: Any) -> Any:
            if method == "turn/start":
                order.append("turn-start")
            return original_request(method, *args, **kwargs)

        client.request = wrapped_request  # type: ignore[method-assign]

        def release() -> None:
            order.append("release")
            arbiter.end_refresh_turn()

        timer = threading.Timer(0.15, release)
        config = RunConfig(
            thread_id="refresh-thread",
            thread_title="续航聊天",
            cwd=r"D:\demo\project",
            prompt="继续",
            interval_seconds=0,
            stop_at=wall + 60.0,
            stop_on_weekly_full=False,
            autonomous_no_approval=False,
        )
        engine = ContinueEngine(
            client,
            config,
            lambda event: None,
            now_fn=clock.time,
            mono_fn=clock.monotonic,
            arbiter=arbiter,
        )
        timer.start()
        try:
            engine.start()
            engine.join(5.0)
        finally:
            timer.cancel()
            arbiter.end_refresh_turn()
        self.assertTrue(engine.finished)
        self.assertIn("turn-start", order)
        self.assertLess(order.index("release"), order.index("turn-start"))
        self.assertFalse(arbiter.continuation_active)
        self.assertGreaterEqual(len(client.turns_started), 1)


if __name__ == "__main__":
    unittest.main()
