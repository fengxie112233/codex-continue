from __future__ import annotations

import threading
import time
import unittest

from codex_continue.codex_client import CodexRPCError, CodexTimeoutError
from codex_continue.engine import ContinueEngine, RunConfig
from codex_continue.quota import QuotaSnapshot, RateWindow

from tests.fake_backend import FakeClient, FakeClock

START = 1_800_000_000.0
WEEK = 604_800


def quota(
    five: float,
    weekly: float,
    *,
    reset5: float,
    resetw: float,
    ordinary: bool = True,
) -> QuotaSnapshot:
    return QuotaSnapshot(
        five_hour=RateWindow(five, 300, int(reset5)),
        weekly=RateWindow(weekly, 10080, int(resetw)),
        ordinary_usage_allowed=ordinary,
        spend_control_reached=False,
        plan_type="plus",
        fetched_at=0,
    )


def make_engine(client: FakeClient, clock: FakeClock, *, stop_at: float | None, weekly: bool = True, interval: int = 0, autonomous: bool = True):
    events: list[dict] = []
    config = RunConfig(
        thread_id="thread-test",
        thread_title="测试聊天",
        cwd=r"D:\demo\project",
        prompt="继续完成目标",
        interval_seconds=interval,
        stop_at=stop_at,
        stop_on_weekly_full=weekly,
        autonomous_no_approval=autonomous,
    )
    engine = ContinueEngine(client, config, events.append, now_fn=clock.time, mono_fn=clock.monotonic)
    return engine, events


class EngineTests(unittest.TestCase):
    def test_five_hour_exhaustion_waits_and_resumes_after_reset(self):
        clock = FakeClock(START)

        def quota_fn(now: float) -> QuotaSnapshot:
            elapsed = now - START
            if elapsed < 600:
                return quota(100, 20, reset5=START + 600, resetw=START + 3 * WEEK)
            if elapsed < 1200:
                return quota(10, 21, reset5=START + 1800, resetw=START + 3 * WEEK)
            return quota(100, 22, reset5=START + 1800, resetw=START + 3 * WEEK)

        client = FakeClient(clock, quota_fn, turn_duration=700)
        engine, events = make_engine(client, clock, stop_at=START + 1500, weekly=True)
        engine.run_blocking()

        self.assertTrue(engine.finished)
        self.assertEqual(engine.state, "ended", engine._state_message)
        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["reason_code"], "fixed_time")
        self.assertEqual(len(client.turns_started), 1)
        turn = client.turns_started[0]
        self.assertGreaterEqual(turn["at"], START + 600)
        self.assertLess(turn["at"], START + 700)
        self.assertEqual(turn["params"]["input"][0]["text"], "继续完成目标")
        self.assertEqual(client.interrupts, [])
        self.assertIn("waiting_quota", [e.get("state") for e in events if e["type"] == "state"])
        self.assertEqual(engine.completed_turns, 1)
        # 即使本轮进行中 5 小时额度到 100%，也不应中断本轮；只停止发送下一轮。
        self.assertEqual(client.interrupts, [])
        self.assertGreaterEqual(clock.wall, START + 1500)
        # 恢复时不抢先改审批策略；只有真正发送轮次时才按用户选择设为 never。
        self.assertNotIn("approvalPolicy", client.resume_params[0])
        self.assertEqual(len(client.resume_params), 1)
        self.assertEqual(turn["params"]["approvalPolicy"], "never")

    def test_weekly_restored_after_consumption_ends_without_another_send(self):
        clock = FakeClock(START)

        def quota_fn(now: float) -> QuotaSnapshot:
            elapsed = now - START
            if elapsed < 10:
                return quota(50, 30, reset5=START + 1000, resetw=START + 100)
            if elapsed < 100:
                return quota(100, 31, reset5=START + 100, resetw=START + 100)
            return quota(0, 0, reset5=START + 5000, resetw=START + 100 + WEEK)

        client = FakeClient(clock, quota_fn, turn_duration=10)
        engine, events = make_engine(client, clock, stop_at=START + 5000, weekly=True)
        engine.run_blocking()

        self.assertEqual(engine.state, "ended")
        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["reason_code"], "weekly_full")
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(engine.completed_turns, 1)
        self.assertGreaterEqual(clock.wall, START + 100)
        self.assertLess(clock.wall, START + 130)
        self.assertEqual(client.interrupts, [])

    def test_weekly_restored_during_active_turn_interrupts_immediately(self):
        clock = FakeClock(START)

        def quota_fn(now: float) -> QuotaSnapshot:
            elapsed = now - START
            if elapsed < 50:
                return quota(30, 40, reset5=START + 1000, resetw=START + 50)
            return quota(5, 0, reset5=START + 2000, resetw=START + 50 + WEEK)

        client = FakeClient(clock, quota_fn, turn_duration=200)
        engine, events = make_engine(client, clock, stop_at=START + 5000, weekly=True)
        engine.run_blocking()

        self.assertEqual(engine.state, "ended")
        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["reason_code"], "weekly_full")
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(len(client.interrupts), 1)
        self.assertGreaterEqual(client.interrupts[0]["at"], START + 50)
        # 已知周重置时间会在重置点后约 2 秒主动探测，而不是等满 20 秒轮询周期。
        self.assertLess(client.interrupts[0]["at"], START + 54)
        self.assertEqual(engine.completed_turns, 0)

    def test_fixed_deadline_interrupts_active_turn(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(10, 30, reset5=START + 1000, resetw=START + WEEK),
            turn_duration=1000,
        )
        engine, events = make_engine(client, clock, stop_at=START + 50, weekly=True)
        engine.run_blocking()

        self.assertEqual(engine.state, "ended")
        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["reason_code"], "fixed_time")
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(len(client.interrupts), 1)
        self.assertGreaterEqual(clock.wall, START + 50)
        self.assertLess(clock.wall, START + 55)
        self.assertIn("stopping", [e.get("state") for e in events if e["type"] == "state"])

    def test_weekly_already_full_at_start_does_not_stop_immediately(self):
        clock = FakeClock(START)

        def quota_fn(now: float) -> QuotaSnapshot:
            elapsed = now - START
            if elapsed < 20:
                return quota(50, 0, reset5=START + 50, resetw=START + 30)
            if elapsed < 30:
                return quota(100, 0, reset5=START + 30, resetw=START + 30)
            return quota(50, 5, reset5=START + 100, resetw=START + 30 + WEEK)

        client = FakeClient(clock, quota_fn, turn_duration=20)
        engine, events = make_engine(client, clock, stop_at=START + 60, weekly=True)
        engine.run_blocking()

        self.assertEqual(engine.state, "ended")
        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["reason_code"], "fixed_time")
        self.assertGreaterEqual(len(client.turns_started), 2)
        self.assertTrue(any(e.get("reason_code") == "weekly_full" for e in events) is False)
        self.assertFalse(any("100%" in str(e.get("message", "")) and e.get("reason_code") == "weekly_full" for e in events))

    def test_pause_waits_current_turn_then_resume_and_stop_interrupts(self):
        clock = FakeClock(START)
        holder: dict[str, ContinueEngine] = {}
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=50,
        )
        engine, events = make_engine(client, clock, stop_at=START + 5000, weekly=True)
        holder["engine"] = engine
        client.at(START + 10, lambda: holder["engine"].request_pause())
        client.at(START + 70, lambda: holder["engine"].resume())
        client.at(START + 100, lambda: holder["engine"].request_stop())
        engine.run_blocking()

        self.assertEqual(engine.state, "stopped")
        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["reason_code"], "manual_stop")
        self.assertEqual(engine.completed_turns, 1)
        self.assertEqual(len(client.turns_started), 2)
        self.assertEqual(len(client.interrupts), 1)
        self.assertGreaterEqual(client.interrupts[0]["at"], START + 100)
        self.assertGreaterEqual(client.turns_started[1]["at"], START + 70)
        states = [e.get("state") for e in events if e["type"] == "state"]
        self.assertIn("pausing", states)
        self.assertIn("paused", states)
        self.assertIn("stopped", states)

    def test_fixed_deadline_ends_while_paused(self):
        clock = FakeClock(START)
        holder: dict[str, ContinueEngine] = {}
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=50,
        )
        engine, events = make_engine(client, clock, stop_at=START + 70, weekly=True)
        holder["engine"] = engine
        client.at(START + 10, lambda: holder["engine"].request_pause())
        engine.run_blocking()

        self.assertEqual(engine.state, "ended")
        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["reason_code"], "fixed_time")
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(client.interrupts, [])
        self.assertGreaterEqual(clock.wall, START + 70)

    def test_turn_error_quota_waits_for_reset(self):
        clock = FakeClock(START)
        # 读取到的百分比故意没有变成 100：服务端已报额度错误时仍然必须等待到重置时间。
        client = FakeClient(
            clock,
            lambda now: quota(99, 30, reset5=START + 300, resetw=START + WEEK)
            if now - START < 300 + 3
            else quota(5, 31, reset5=START + 1000, resetw=START + WEEK),
            turn_duration=10,
        )
        original_request = client.request
        failed_once = {"done": False}

        def request(method, params=None, timeout=None, *, should_cancel=None):
            if method == "turn/start" and not failed_once["done"]:
                failed_once["done"] = True
                client.turns_started.append(
                    {
                        "id": "failed-quota",
                        "index": 1,
                        "at": clock.wall,
                        "mono": clock.mono,
                        "params": dict(params),
                        "completed": False,
                        "client_message_ids": [params["clientUserMessageId"]],
                        "synthetic_failed": True,
                    }
                )
                return {"turn": {"id": "failed-quota", "status": "inProgress", "items": []}}
            return original_request(method, params, timeout, should_cancel=should_cancel)

        client.request = request  # type: ignore[method-assign]
        # 直接修改 FakeClient.wait_events 来在首次 turn/start 后投递失败完成事件。
        original_wait = client.wait_events

        def wait_events(after_seq, timeout=0.0):
            messages, new_seq, alive = original_wait(after_seq, timeout)
            if failed_once["done"] and not failed_once.get("delivered"):
                # 引擎游标仍为 0；将失败完成事件附加到首次返回。
                if not any(m.get("method") == "turn/completed" for m in messages):
                    failed_once["delivered"] = True
                    messages.append(
                        {
                            "jsonrpc": "2.0",
                            "method": "turn/completed",
                            "params": {
                                "threadId": "thread-test",
                                "turn": {
                                    "id": "failed-quota",
                                    "status": "failed",
                                    "items": [],
                                    "error": {"message": "usage limit exceeded", "codexErrorInfo": "usageLimitExceeded"},
                                },
                            },
                        }
                    )
            return messages, new_seq, alive

        client.wait_events = wait_events  # type: ignore[method-assign]
        engine, events = make_engine(client, clock, stop_at=START + 900, weekly=True)
        engine.run_blocking()

        # 首轮失败后等待重置，之后成功发送后续轮次。
        self.assertEqual(engine.state, "ended", engine._state_message)
        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["reason_code"], "fixed_time")
        real_turns = [turn for turn in client.turns_started if not turn.get("synthetic_failed")]
        self.assertGreaterEqual(len(real_turns), 1)
        self.assertGreaterEqual(real_turns[0]["at"], START + 302)
        self.assertGreaterEqual(engine.completed_turns, 1)

    def test_slow_quota_rpc_is_cancelled_promptly_by_manual_stop(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=1000,
        )
        client.block_quota_when_active = True
        engine, events = make_engine(client, clock, stop_at=START + 5000, weekly=True)
        client.at(START + 21, lambda: engine.request_stop())
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "stopped")
        self.assertEqual(final["reason_code"], "manual_stop")
        self.assertGreaterEqual(client.active_quota_waits, 1)
        self.assertEqual(len(client.interrupts), 1)
        # 旧实现会卡在额度 RPC，至少要等 25 秒超时；现在约 4 秒内完成中断确认。
        self.assertGreaterEqual(client.interrupts[0]["at"], START + 21)
        self.assertLess(client.interrupts[0]["at"], START + 28)
        self.assertLess(clock.wall, START + 25)

    def test_unconfirmed_turn_start_is_cancelled_by_deadline_and_own_server_closed(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=10,
        )
        client.block_next_turn_start = True
        engine, events = make_engine(client, clock, stop_at=START + 5, weekly=True)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "ended")
        self.assertEqual(final["reason_code"], "fixed_time")
        self.assertEqual(client.turn_start_waits, 1)
        self.assertEqual(client.turns_started, [])
        self.assertGreaterEqual(client.close_calls, 1)
        self.assertFalse(client.alive)
        self.assertGreaterEqual(clock.wall, START + 5)
        self.assertLess(clock.wall, START + 6)

    def test_unconfirmed_turn_start_is_cancelled_by_manual_stop(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=10,
        )
        client.block_next_turn_start = True
        engine, events = make_engine(client, clock, stop_at=START + 100, weekly=True)
        client.at(START + 4, lambda: engine.request_stop())
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "stopped")
        self.assertEqual(final["reason_code"], "manual_stop")
        self.assertEqual(client.turn_start_waits, 1)
        self.assertEqual(client.turns_started, [])
        self.assertFalse(client.alive)
        self.assertGreaterEqual(clock.wall, START + 4)
        self.assertLess(clock.wall, START + 5)

    def test_stale_quota_notification_cannot_trigger_weekly_stop(self):
        clock = FakeClock(START)
        persistent_quota = quota(50, 10, reset5=START + 5000, resetw=START + WEEK)
        client = FakeClient(clock, lambda now: persistent_quota, turn_duration=5)

        def inject_stale_notification():
            client._schedule(
                "account/rateLimits/updated",
                {
                    "rateLimits": {
                        "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": START + 5000},
                        "secondary": {"usedPercent": 0, "windowDurationMins": 10080, "resetsAt": START + WEEK},
                    }
                },
                client.clock.wall,
            )

        client.at(START + 5.1, inject_stale_notification)
        engine, events = make_engine(client, clock, stop_at=START + 15, weekly=True)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "ended")
        self.assertEqual(final["reason_code"], "fixed_time")
        self.assertFalse(any(e.get("reason_code") == "weekly_full" for e in events))
        # 末尾轮次可能刚好跨过固定截止而被合法中断；关键是没有被周额度条件提前结束。
        self.assertTrue(all(i["params"]["turnId"].startswith("turn-") for i in client.interrupts))
        self.assertGreaterEqual(len(client.turns_started), 2)

    def test_external_activity_blocks_next_send_without_steering(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=5,
        )
        client.at(START + 8, lambda: setattr(client, "external_active", True))
        engine, events = make_engine(client, clock, stop_at=START + 100, weekly=True, interval=10)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "error")
        self.assertEqual(final["reason_code"], "thread_busy")
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(client.interrupts, [])

    def test_existing_turn_id_from_turn_start_is_rejected(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=5,
        )
        client.at(START + 4.9, lambda: setattr(client, "steer_next_start", True))
        engine, events = make_engine(client, clock, stop_at=START + 100, weekly=True)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "error")
        self.assertEqual(final["reason_code"], "steer_detected")
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(client.interrupts, [])

    def test_new_external_turn_raced_after_preflight_is_rejected_by_message_marker(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=5,
        )
        # 第二轮 preflight 和 turn/start 之间，外部客户端新开了一个 active 轮 N。
        # N 的 ID 不等于上一次最新轮 ID，但返回轮里会有两条 userMessage（外部 + 本次 marker）。
        client.at(START + 4.9, lambda: setattr(client, "race_new_active_on_next_start", True))
        engine, events = make_engine(client, clock, stop_at=START + 100, weekly=True)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "error")
        self.assertEqual(final["reason_code"], "steer_detected")
        self.assertEqual(client.race_turns_created, 1)
        self.assertEqual(engine.completed_turns, 1)
        # 绝不能把别人的轮次中断掉。
        self.assertEqual(client.interrupts, [])
        self.assertEqual(len(client.turns_started), 2)

    def test_ownership_check_waits_for_delayed_history_projection(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=5,
        )
        # 真实 Codex 的 turns/list summary 在 turn/start 后会有一小段时间还没投影出
        # userMessage；不能因此误判成别人的轮次。
        client.hide_user_messages_count = 2
        engine, events = make_engine(client, clock, stop_at=START + 12, weekly=True)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "ended")
        self.assertEqual(final["reason_code"], "fixed_time")
        self.assertGreaterEqual(engine.completed_turns, 1)
        self.assertEqual(client.turns_started[0]["params"]["input"][0]["text"], "继续完成目标")

    def test_system_error_thread_is_recovered_by_a_successful_new_turn(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=5,
        )
        # 模拟上一轮因额度上限失败后 Codex 把线程置为 systemError；额度恢复后应允许
        # 新的独立轮次启动并自动恢复，而不是在 resume/preflight 阶段直接退出。
        client.thread_status = "systemError"
        engine, events = make_engine(client, clock, stop_at=START + 8, weekly=True, interval=10)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "ended")
        self.assertEqual(final["reason_code"], "fixed_time")
        self.assertEqual(engine.completed_turns, 1)
        self.assertEqual(len(client.turns_started), 1)
        self.assertTrue(any("systemError" in str(e.get("message", "")) for e in events if e["type"] == "log"))
        self.assertTrue(any("从 Codex 的 systemError 状态恢复" in str(e.get("message", "")) for e in events if e["type"] == "log"))

    def test_ownership_read_failure_closes_own_client_instead_of_leaving_orphan_turn(self):
        for error in (
            CodexTimeoutError("thread/turns/list 超时（模拟）"),
            CodexRPCError("thread/turns/list", -32603, "history unavailable（模拟）"),
        ):
            with self.subTest(error=type(error).__name__):
                clock = FakeClock(START)
                client = FakeClient(
                    clock,
                    lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
                    turn_duration=10,
                )
                client.ownership_read_error = error
                engine, events = make_engine(client, clock, stop_at=START + 100, weekly=True)
                engine.run_blocking()

                final = [e for e in events if e["type"] == "state"][-1]
                self.assertEqual(final["state"], "error")
                self.assertEqual(final["reason_code"], "turn_ownership_unconfirmed")
                self.assertEqual(len(client.turns_started), 1)
                self.assertGreaterEqual(client.close_calls, 1)
                self.assertFalse(client.alive)

    def test_stop_during_ownership_check_closes_client_and_reports_manual_stop(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=10,
        )
        client.hide_user_messages_count = 10000  # 归属在宽限内无法确认，先停在核对循环
        engine, events = make_engine(client, clock, stop_at=START + 100, weekly=True)
        timer = threading.Timer(0.15, engine.request_stop)
        timer.start()
        started = time.monotonic()
        try:
            engine.run_blocking()
        finally:
            timer.cancel()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "stopped")
        self.assertEqual(final["reason_code"], "manual_stop")
        self.assertGreaterEqual(client.close_calls, 1)
        self.assertFalse(client.alive)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_malformed_turn_start_response_closes_own_client(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=10,
        )
        client.malformed_next_turn_start = True
        engine, events = make_engine(client, clock, stop_at=START + 100, weekly=True)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "error")
        self.assertEqual(final["reason_code"], "start_failed")
        self.assertGreaterEqual(client.close_calls, 1)
        self.assertFalse(client.alive)

    def test_event_gap_stops_instead_of_waiting_forever(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=10,
        )
        client.gap_on_next_wait = True
        engine, events = make_engine(client, clock, stop_at=START + 5000, weekly=True)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "error")
        self.assertEqual(final["reason_code"], "event_gap")
        self.assertEqual(len(client.turns_started), 1)

    def test_busy_resume_does_not_override_approval_policy(self):
        clock = FakeClock(START)
        client = FakeClient(
            clock,
            lambda now: quota(20, 30, reset5=START + 5000, resetw=START + WEEK),
            turn_duration=5,
        )
        client.resume_error = "thread already has an active writer"
        engine, events = make_engine(client, clock, stop_at=START + 100, weekly=True)
        engine.run_blocking()

        final = [e for e in events if e["type"] == "state"][-1]
        self.assertEqual(final["state"], "error")
        self.assertEqual(final["reason_code"], "thread_busy")
        self.assertEqual(len(client.turns_started), 0)
        self.assertEqual(len(client.resume_params), 1)
        self.assertNotIn("approvalPolicy", client.resume_params[0])


if __name__ == "__main__":
    unittest.main()
