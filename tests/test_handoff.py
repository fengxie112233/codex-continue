"""用虚拟时钟复核周重置交接和清晨唤醒。测试不连接真实 Codex。"""

from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import unittest

from codex_continue.arbiter import TaskArbiter
from codex_continue.engine import ContinueEngine, RunConfig, evaluate_gate
from codex_continue.quota import RateWindow, quota_from_account_response
from codex_continue.refresh import RefreshConfig, RefreshEngine
from codex_continue.settings import SettingsStore, default_settings
from codex_continue.timeutil import parse_bjt_fields
from tests.fake_backend import FakeClient, FakeClock
from tests.test_refresh import full_quota


def at(hhmm: str) -> float:
    return parse_bjt_fields("2026-12-30", hhmm)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(at("06:00"))
        self.arb = TaskArbiter()
        self.events = []
        self.ping = FakeClient(self.clock, full_quota, turn_duration=1)
        self.connections = 0

    def refresh(self, *, weekly=False, end="09:00", start="06:00", **kwargs):
        def connect():
            self.connections += 1
            self.ping.alive = True
            return self.ping

        def wait(seconds):
            self.clock.advance(seconds)
            self.ping._run_actions()
            if self.clock.wall >= at("09:00"):
                engine.request_stop()

        def emit(event):
            self.events.append(event)
            if event["type"] == "ping_ok":
                engine.request_stop()

        engine = RefreshEngine(
            RefreshConfig("ping", "专用", r"D:\demo\project", "叮咚鸡", start, end, weekly),
            emit, arbiter=self.arb, client_factory=connect, now_fn=self.clock.time,
            mono_fn=self.clock.monotonic, sleep_fn=wait, **kwargs,
        )
        return engine

    def main(self, client, duration=40):
        events = []
        cfg = RunConfig("main", "工作", r"D:\demo\project", "继续", 180,
                        self.clock.wall + duration, True, False)
        main = ContinueEngine(client, cfg, events.append, arbiter=self.arb,
                              now_fn=self.clock.time, mono_fn=self.clock.monotonic)
        main.run_blocking()
        return events[-1]

    def states(self):
        return [e["state"] for e in self.events if e["type"] == "state"]

    def test_weekly_reset_at_two_waits_for_six(self):
        self.clock = FakeClock(at("01:59:50"))
        self.ping.clock = self.clock
        engine = self.refresh(weekly=True)
        old = at("02:00")
        def quota(t):
            return full_quota(t, five_used=60, weekly_used=90, weekly_reset=old) if t < old else (
                full_quota(t, weekly_used=0, weekly_reset=old+604800))
        client = FakeClient(self.clock, quota, turn_duration=300)
        result = self.main(client)
        self.assertEqual(result["reason_code"], "weekly_full")
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(client.interrupts[0]["at"], old)
        engine.run_blocking()
        self.assertIn("waiting_window", self.states())
        self.assertEqual([t["at"] for t in self.ping.turns_started], [at("06:00:02")])
        self.assertEqual(self.ping.turns_started[0]["params"]["threadId"], "ping")

    def test_weekly_already_partly_spent_when_observed(self):
        end = self.clock.wall+5
        def quota(t):
            return full_quota(t, weekly_used=98 if t<end else 1,
                              weekly_reset=end if t<end else end+604800)
        client = FakeClient(self.clock, quota, turn_duration=100)
        result = self.main(client)
        self.assertEqual(result["reason_code"], "weekly_full")
        self.assertEqual(len(client.turns_started), 1)
        self.assertEqual(self.arb.weekly_generation, 1)

    def test_no_new_main_turn_while_server_still_reports_old_week(self):
        end = self.clock.wall+2
        client = FakeClient(self.clock, lambda t: full_quota(t, weekly_reset=end), turn_duration=1)
        result = self.main(client, duration=10)
        self.assertEqual(result["reason_code"], "fixed_time")
        self.assertEqual(self.arb.weekly_generation, 0)
        self.assertEqual(len(client.turns_started), 1)

    def test_armed_wait_survives_nonweekly_stop_without_connecting(self):
        engine = self.refresh(weekly=True)
        self.arb.begin_continuation()
        self.arb.end_continuation()
        self.ping.at(self.clock.wall+1, engine.request_stop)
        engine.run_blocking()
        self.assertEqual(self.connections, 0)
        self.assertIn("waiting_weekly", self.states())

    def test_old_handoff_does_not_replay_when_arming_again(self):
        self.arb.begin_continuation()
        self.arb.end_continuation(weekly_reset=True)
        engine = self.refresh(weekly=True)
        self.ping.at(self.clock.wall+1, engine.request_stop)
        engine.run_blocking()
        self.assertEqual(self.connections, 0)

    def test_real_wait_thread_wakes_when_main_releases(self):
        waiting = threading.Event()
        def emit(event):
            if event.get("state") == "waiting_continuation":
                waiting.set()
            if event["type"] == "ping_ok":
                engine.request_stop()
        self.arb.begin_continuation()
        engine = RefreshEngine(RefreshConfig("ping", "专用", r"D:\demo\project", after_weekly=True),
                               emit, arbiter=self.arb, client_factory=lambda: self.ping,
                               now_fn=self.clock.time, mono_fn=self.clock.monotonic)
        engine.start()
        try:
            self.assertTrue(waiting.wait(2))
            self.assertEqual(self.ping.quota_reads, 0)
            # 已确认真实等待线程被挂起，余下日程切换到虚拟时钟。
            engine._sleep_fn = self.clock.advance
            self.arb.end_continuation(weekly_reset=True)
            engine.join(2)
            self.assertTrue(engine.finished)
            self.assertEqual(engine.completed_pings, 1)
        finally:
            engine.request_stop()
            engine.join(2)

    def test_reset_within_window_rereads_even_for_rounded_zero(self):
        for used in (0, 22, 100):
            with self.subTest(used=used):
                self.setUp()
                y = at("08:15")
                self.ping.quota_fn = lambda t: (full_quota(t, five_used=used, five_reset=y,
                                                allowed=used<100) if t < y else full_quota(t))
                engine = self.refresh(weekly=True)
                self.arb.begin_continuation()
                self.arb.end_continuation(weekly_reset=True)
                engine.run_blocking()
                self.assertEqual([r["at"] for r in self.ping.turns_started], [y+4])
                self.assertGreaterEqual(self.ping.quota_reads, 4)

    def test_end_is_exclusive_and_later_reset_skips_session(self):
        for reset in ("09:00", "09:00:01", "10:45"):
            with self.subTest(reset=reset):
                self.setUp()
                self.ping.quota_fn = lambda t: full_quota(t, five_reset=at(reset))
                self.refresh().run_blocking()
                self.assertFalse(self.ping.turns_started)
                self.assertFalse(self.ping.resume_params)
                self.assertTrue(any("跳过本时段" in e.get("message","") for e in self.events))

    def test_ordinary_morning_starts_only_at_six(self):
        self.clock.wall = at("01:30")
        self.refresh().run_blocking()
        self.assertEqual([t["at"] for t in self.ping.turns_started], [at("06:00:02")])
        self.assertEqual(self.ping.turns_started[0]["params"]["input"][0]["text"], "叮咚鸡")

    def test_user_defined_end_and_overnight(self):
        self.ping.quota_fn = lambda t: full_quota(t, five_reset=at("07:00"))
        self.refresh(start="23:00", end="07:00").run_blocking()
        self.assertFalse(self.ping.turns_started)
        self.assertEqual(self.clock.wall, at("23:00"))

    def test_fresh_read_after_history_preflight(self):
        def quota(t):
            return full_quota(t) if not self.ping.resume_params else full_quota(t, five_used=5)
        self.ping.quota_fn = quota
        self.refresh().run_blocking()
        self.assertFalse(self.ping.turns_started)

    def test_omit_chat_status_never_sends(self):
        self.ping.thread_status = None
        engine = self.refresh()
        self.ping.at(self.clock.wall + 15, engine.request_stop)
        engine.run_blocking()
        self.assertFalse(self.ping.turns_started)

    def test_preflight_crossing_end_never_sends(self):
        self.clock.wall = at("08:59:56")
        original = self.ping.request
        def request(method, *args, **kwargs):
            if method == "thread/read":
                self.clock.advance(3)
            return original(method, *args, **kwargs)
        self.ping.request = request
        self.refresh().run_blocking()
        self.assertFalse(self.ping.turns_started)

    def test_ping_is_bounded(self):
        self.ping.turn_duration = 900
        self.refresh().run_blocking()
        self.assertEqual(len(self.ping.interrupts), 1)
        self.assertLessEqual(self.ping.interrupts[0]["at"], at("06:01:03"))
        self.assertFalse(self.arb.blocked)

    def test_uncertain_main_interruption_cannot_handoff(self):
        class Stuck(FakeClient):
            def request(self, method, *args, **kwargs):
                if method == "turn/interrupt":
                    return {}
                return super().request(method, *args, **kwargs)
        end = self.clock.wall+5
        main = Stuck(self.clock, lambda t: full_quota(t, weekly_reset=end), turn_duration=120)
        result = self.main(main)
        self.assertEqual(result["reason_code"], "turn_unconfirmed")
        self.assertEqual(self.arb.weekly_generation, 0)
        self.assertFalse(self.arb.try_begin_refresh_turn())
        self.refresh().run_blocking()
        self.assertFalse(self.ping.turns_started)

    def test_stop_as_ownership_check_returns_interrupts(self):
        original = self.ping.request
        def request(method, params=None, **kwargs):
            result = original(method, params, **kwargs)
            if method=="thread/turns/list" and params.get("itemsView")=="summary":
                main.request_stop()
            return result
        self.ping.request = request
        cfg = RunConfig("main", "工作", r"D:\demo\project", "继续", 1, self.clock.wall+10, True, False)
        main = ContinueEngine(self.ping, cfg, self.events.append, arbiter=self.arb,
                              now_fn=self.clock.time, mono_fn=self.clock.monotonic)
        main.run_blocking()
        self.assertEqual(len(self.ping.interrupts), 1)
        self.assertFalse(self.arb.blocked)

    def test_reservation_guards_ui_preflight(self):
        self.arb.reserve_continuation(True)
        self.assertFalse(self.arb.try_begin_refresh_turn())
        self.arb.reserve_continuation(False)
        self.assertTrue(self.arb.try_begin_refresh_turn())
        self.arb.end_refresh_turn()

    def test_preempt_after_send_before_ownership_still_interrupts(self):
        engine = self.refresh()
        original = self.ping.request
        def request(method, *args, **kwargs):
            result = original(method, *args, **kwargs)
            if method == "turn/start":
                self.arb.begin_continuation()
                self.ping.at(self.clock.wall+2, engine.request_stop)
            return result
        self.ping.request = request
        self.ping.turn_duration = 600
        engine.run_blocking()
        self.assertEqual(len(self.ping.interrupts), 1)
        self.assertFalse(self.arb.blocked)
        self.assertFalse(self.arb.refresh_turn_active)

    def test_preempt_without_interrupt_ack_blocks_main(self):
        original = self.ping.request
        def request(method, *args, **kwargs):
            if method == "turn/interrupt":
                return {}
            return original(method, *args, **kwargs)
        self.ping.request = request
        self.ping.turn_duration = 600
        self.ping.at(self.clock.wall+3, self.arb.begin_continuation)
        self.refresh().run_blocking()
        self.assertTrue(self.arb.blocked)
        main = FakeClient(self.clock, full_quota)
        self.assertEqual(self.main(main)["reason_code"], "turn_unconfirmed")
        self.assertFalse(main.turns_started)

    def test_preempt_during_checkpoint_rolls_back_unsent_attempt(self):
        commits = []
        def save(attempt, limit):
            commits.append((attempt, limit))
            if attempt:
                self.arb.reserve_continuation(True)
        engine = self.refresh(save_ping=save)
        self.ping.at(self.clock.wall+3, engine.request_stop)
        engine.run_blocking()
        self.assertEqual(commits[-1], (0.0, 0.0))
        self.assertEqual(len(commits), 2)
        self.assertFalse(self.ping.turns_started)
        self.assertFalse(self.arb.blocked)

    def test_checkpoint_crosses_hour_boundary(self):
        self.clock.wall = at("08:59:57")
        def slow_disk(attempt, limit):
            self.clock.advance(2)
        engine = self.refresh(save_ping=slow_disk)
        engine.run_blocking()
        self.assertFalse(self.ping.turns_started)
        self.assertEqual(engine.last_ping_at, 0)

    def test_no_repeat_if_post_ping_clock_is_not_confirmed(self):
        self.refresh().run_blocking()
        ok = next(e for e in self.events if e.get("type") == "ping_ok")
        self.assertIsNone(ok["confirmed_reset"])
        self.assertTrue(any("计时尚未确认" in e.get("message", "") for e in self.events))
        self.assertEqual(len(self.ping.turns_started), 1)

    def test_clock_covered_by_other_activity_at_y(self):
        y = at("07:10")
        self.ping.quota_fn = lambda t: full_quota(
            t, five_used=45 if t<y else 1, five_reset=y if t<y else y+18000)
        self.refresh().run_blocking()
        self.assertEqual(self.ping.quota_reads, 2)
        self.assertFalse(self.ping.resume_params)
        self.assertFalse(self.ping.turns_started)

    def test_weekly_check_within_morning_then_uses_new_y(self):
        engine = self.refresh(weekly=True)
        weekly_at, y = at("06:00:05"), at("08:25")
        def quota(t):
            if t < weekly_at:
                return full_quota(t, weekly_used=85, weekly_reset=weekly_at)
            if t < y:
                return full_quota(t, weekly_used=0, five_used=42, five_reset=y)
            return full_quota(t, weekly_used=0)
        self.ping.quota_fn = quota
        main = FakeClient(self.clock, quota, turn_duration=240)
        self.assertEqual(self.main(main)["reason_code"], "weekly_full")
        engine.run_blocking()
        self.assertEqual([p["at"] for p in self.ping.turns_started], [y+4])

    def test_unsafe_or_non_codex_quota_rejected(self):
        q = full_quota(self.clock.wall)
        for bad in (replace(q, five_hour=RateWindow(0,60)), replace(q, limit_id="other"),
                    replace(q, weekly=RateWindow(float("nan"),10080))):
            self.assertFalse(evaluate_gate(bad, True).allowed)
        with self.assertRaises(ValueError):
            quota_from_account_response({"rateLimitsByLimitId":{"other":{"primary":{}}}}, self.clock.wall)

    def test_legacy_auto_selection_does_not_count_as_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SettingsStore(Path(directory))
            store.save(dict(default_settings(), version=3, refresh_thread_id="automatic",
                            refresh_thread_confirmed=True, autonomous_no_approval=True))
            s = store.load()
            self.assertFalse(s["refresh_thread_confirmed"])
            self.assertTrue(s["autonomous_no_approval"])

    def test_checkpoint_precedes_request_and_covers_observed_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SettingsStore(Path(directory))
            observed = []
            original = self.ping.request
            def request(method, *args, **kwargs):
                if method == "turn/start":
                    observed.append(store.load_ping())
                return original(method, *args, **kwargs)
            self.ping.request = request
            self.ping.turn_duration = 20
            self.ping.quota_fn = lambda t: (full_quota(t, five_used=1, five_reset=at("11:00:15"))
                                            if self.ping.turns_started else full_quota(t))
            self.refresh(save_ping=store.save_ping).run_blocking()
            self.assertEqual(observed, [(at("06:00:02"), at("11:00:04"))])
            self.assertEqual(store.load_ping(), (at("06:00:02"), at("11:00:17")))
            self.assertEqual(next(e["confirmed_reset"] for e in self.events if e["type"]=="ping_ok"), at("11:00:15"))
            self.refresh(last_ping_at=store.load_ping()[0], not_before=store.load_ping()[1]).run_blocking()
            self.assertEqual(len(self.ping.turns_started), 1)

    def test_fresh_but_already_running_zero_percent_is_skipped(self):
        reset = self.clock.wall + 17999
        self.ping.quota_fn = lambda t: full_quota(t, five_used=0, five_reset=reset)
        self.refresh().run_blocking()
        self.assertFalse(self.ping.turns_started)
        self.assertFalse(self.ping.resume_params)
        self.assertIn("checking_window", self.states())
        self.assertIn("waiting_refresh", self.states())

    def test_reset_just_before_end_does_not_wait_past_cutoff(self):
        y = at("08:59:57")
        self.ping.quota_fn = lambda t: full_quota(t, five_used=10, five_reset=y) if t < y else full_quota(t)
        self.ping.turn_duration = 0.2
        self.refresh().run_blocking()
        self.assertEqual(len(self.ping.turns_started), 1)
        self.assertGreaterEqual(self.ping.turns_started[0]["at"], y)
        self.assertLess(self.ping.turns_started[0]["at"], at("09:00"))

    def test_fractional_used_quota_does_not_wake(self):
        self.ping.quota_fn = lambda t: full_quota(t, five_used=0.02, five_reset=at("11:00"))
        self.refresh().run_blocking()
        self.assertFalse(self.ping.turns_started)

    def test_cannot_persist_cooldown_never_sends(self):
        def fail(*_):
            raise OSError("模拟磁盘错误")
        engine = self.refresh(save_ping=fail)
        engine.run_blocking()
        self.assertEqual(self.events[-1]["reason_code"], "checkpoint_error")
        self.assertFalse(self.ping.turns_started)


if __name__ == "__main__":
    unittest.main()
