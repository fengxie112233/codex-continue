from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest.mock import patch

from codex_continue.quota import QuotaSnapshot, RateWindow
from codex_continue.settings import FIXED_PROMPT, GOAL_PROMPT
from codex_continue.timeutil import fmt_bjt, parse_bjt_fields

from tests.fake_backend import FakeClient, FakeClock


def _demo_threads():
    return [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "title": "示例聊天：整理项目周报",
            "preview_short": "这是界面测试用的示例首条消息。",
            "project": "示例项目A",
            "cwd": r"D:\demo\project",
            "updated_at": int(time.time()) - 120,
            "updatedAt": int(time.time()) - 120,
        },
        {
            "id": "22222222-2222-2222-2222-222222222222",
            "title": "示例聊天：继续完成测试",
            "preview_short": "第二条示例聊天。",
            "project": "示例项目B",
            "cwd": r"D:\demo\project-b",
            "updated_at": int(time.time()) - 240,
            "updatedAt": int(time.time()) - 240,
        },
    ]


class UiSmokeTests(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
        except ImportError as exc:  # pragma: no cover
            self.skipTest(f"没有 tkinter：{exc}")
        self.tk = tk
        self.temp = tempfile.TemporaryDirectory(prefix="codex-continue-ui-test-")
        self.old_data_dir = os.environ.get("CODEX_CONTINUE_DATA_DIR")
        os.environ["CODEX_CONTINUE_DATA_DIR"] = self.temp.name
        from codex_continue import ui as ui_module

        self.ui = ui_module
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = ui_module.CodexContinueApp(self.root)
        self.root.after_cancel(self.app._connect_after)
        self.clock = FakeClock(start=time.time(), mono=time.monotonic())
        self.quota = QuotaSnapshot(
            five_hour=RateWindow(42, 300, int(self.clock.wall + 3600)),
            weekly=RateWindow(12, 10080, int(self.clock.wall + 3 * 86400)),
            ordinary_usage_allowed=True,
            spend_control_reached=False,
            plan_type="plus",
        )
        self.client = FakeClient(
            self.clock,
            lambda _now: self.quota,
            turn_duration=5,
        )
        self.app.client = self.client
        self.app._loading = False
        self.app._set_connection("● Codex 已连接  ·  PLUS", "#7EE7C7")
        self.app._set_quota(self.quota)
        self.app._apply_catalog(_demo_threads())
        self.app._state_message = "测试已就绪"
        self.app.state_msg_label.configure(text=self.app._state_message)
        self.app._refresh_buttons()

    def tearDown(self):
        try:
            self.app._closing = True
            if getattr(self.app, "_tick_after", None):
                try:
                    self.root.after_cancel(self.app._tick_after)
                except Exception:
                    pass
            self.app._close_run_log()
            self.app._shutdown_power_guard()
            self.root.destroy()
        except Exception:
            pass
        if self.old_data_dir is None:
            os.environ.pop("CODEX_CONTINUE_DATA_DIR", None)
        else:
            os.environ["CODEX_CONTINUE_DATA_DIR"] = self.old_data_dir
        self.temp.cleanup()

    def test_catalog_filter_mode_switch_and_buttons(self):
        app = self.app
        self.assertEqual(len(app.tree.get_children()), 2)
        self.assertEqual(app.selected_thread["id"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(str(app.start_btn.cget("state")), "normal")
        self.assertIn("示例项目A", app.project_combo.cget("values"))

        app.project_var.set("示例项目B")
        app._apply_filter()
        self.assertEqual(len(app.tree.get_children()), 1)
        self.assertEqual(app.selected_thread["id"], "22222222-2222-2222-2222-222222222222")
        app.project_var.set("全部项目")
        app._apply_filter()
        app.search_var.set("周报")
        self.assertEqual(len(app.tree.get_children()), 1)
        self.assertEqual(app.selected_thread["id"], "11111111-1111-1111-1111-111111111111")
        app.search_var.set("不存在的关键词")
        self.assertEqual(app.tree.get_children(), ("__empty__",))
        self.assertIsNone(app.selected_thread)
        self.assertEqual(str(app.start_btn.cget("state")), "disabled")
        app.search_var.set("")
        self.assertEqual(app.selected_thread["id"], "11111111-1111-1111-1111-111111111111")

        # 刷新数据期间即使按 Ctrl+Enter 也不能启动任务。
        app._loading = True
        old_engine = app.engine
        app._on_start()
        self.assertIs(app.engine, old_engine)
        app._loading = False
        app._refresh_buttons()

        self.assertEqual(app.mode_var.get(), "goal")
        self.assertIn("目标", app.prompt_text.get("1.0", "end-1c"))
        app.mode_var.set("fixed")
        app._on_mode_changed()
        self.assertEqual(app.prompt_text.get("1.0", "end-1c"), FIXED_PROMPT)
        app.prompt_text.delete("1.0", "end")
        app.prompt_text.insert("1.0", "自定义的固定回复")
        app.mode_var.set("goal")
        app._on_mode_changed()
        self.assertEqual(app.prompt_text.get("1.0", "end-1c"), GOAL_PROMPT)
        app.mode_var.set("fixed")
        app._on_mode_changed()
        self.assertEqual(app.prompt_text.get("1.0", "end-1c"), "自定义的固定回复")

        before_quick = time.time()
        app._quick_stop(3600)
        after_quick = time.time()
        self.assertEqual(app.stop_time_var.get(), 1)
        quick_target = parse_bjt_fields(app.stop_date_var.get(), app.stop_time_text_var.get())
        self.assertGreaterEqual(quick_target, before_quick + 3600)
        self.assertLess(quick_target, after_quick + 3660)
        self.assertIn("距固定结束", app.stats_label.cget("text"))

        if os.name == "nt":
            # 默认开启防关机/防睡眠保护，可随时关闭并在退出时释放。
            self.assertEqual(app.prevent_shutdown_var.get(), 1)
            self.assertIn("已开启", app.power_status_var.get())
            self.assertIsNotNone(app._power_guard)
            self.assertTrue(app._power_guard.enabled)
            app.prevent_shutdown_var.set(0)
            app._on_power_toggle()
            self.assertFalse(app._power_guard.enabled)
            self.assertIn("已关闭", app.power_status_var.get())
            self.assertFalse(app._store.load()["prevent_shutdown"])
            app.prevent_shutdown_var.set(1)
            app._on_power_toggle()
            self.assertTrue(app._power_guard.enabled)
            self.assertIn("已开启", app.power_status_var.get())
            self.assertTrue(app._store.load()["prevent_shutdown"])

        # 模拟引擎切换状态：配置锁定与按钮可用性。
        app._set_ui_state("running", "第 1 轮：GPT 正在工作…", {"state": "running", "turn_started_at": time.time()}, from_engine=False)
        self.assertEqual(str(app.start_btn.cget("state")), "disabled")
        self.assertEqual(str(app.prompt_text.cget("state")), "disabled")
        self.assertEqual(str(app.pause_btn.cget("state")), "normal")
        self.assertEqual(str(app.stop_btn.cget("state")), "normal")
        app._set_ui_state("paused", "已暂停。", {"state": "paused"}, from_engine=False)
        self.assertEqual(app.pause_btn.cget("text"), "继续")
        self.assertEqual(str(app.pause_btn.cget("state")), "normal")

        class StubEngine:
            def __init__(self):
                self.resume_calls = 0
                self.stop_calls = 0

            def resume(self):
                self.resume_calls += 1

            def request_stop(self):
                self.stop_calls += 1

        stub = StubEngine()
        app.engine = stub
        app._on_pause_resume()
        self.assertEqual(app._state, "resuming")
        self.assertEqual(stub.resume_calls, 1)
        self.assertEqual(str(app.start_btn.cget("state")), "disabled")
        self.assertEqual(str(app.prompt_text.cget("state")), "disabled")
        self.assertEqual(str(app.refresh_btn.cget("state")), "disabled")
        self.assertEqual(str(app.pause_btn.cget("state")), "disabled")
        self.assertEqual(str(app.stop_btn.cget("state")), "normal")
        app._on_stop()
        self.assertEqual(stub.stop_calls, 1)
        app._set_ui_state("ended", "任务结束。", {"state": "ended", "reason_code": "fixed_time"}, from_engine=False)
        self.assertEqual(str(app.start_btn.cget("state")), "normal")
        self.assertEqual(str(app.prompt_text.cget("state")), "normal")
        self.assertEqual(str(app.pause_btn.cget("state")), "disabled")
        self.assertEqual(str(app.stop_btn.cget("state")), "disabled")

    def test_start_runs_to_fixed_deadline_and_unlocks(self):
        app = self.app
        target = time.time() + 125
        app.stop_date_var.set(fmt_bjt(target, "%Y-%m-%d"))
        app.stop_time_text_var.set(fmt_bjt(target, "%H:%M"))
        app.stop_time_var.set(1)
        app.weekly_stop_var.set(1)
        app.interval_var.set("0")
        app.auto_var.set(1)  # 明确选择无人值守，才应发送 approvalPolicy=never

        real_engine = self.ui.ContinueEngine

        def engine_factory(client, config, emit):
            return real_engine(client, config, emit, now_fn=self.clock.time, mono_fn=self.clock.monotonic)

        with patch.object(self.ui, "ContinueEngine", side_effect=engine_factory):
            app._on_start()
        self.assertIsNotNone(app.engine)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and app._state not in ("ended", "stopped", "error"):
            self.root.update()
            time.sleep(0.015)
        self.assertEqual(app._state, "ended", f"{app._state_message} | {app._state_data}")
        self.assertEqual(app._state_data.get("reason_code"), "fixed_time")
        self.assertGreaterEqual(self.client.turns_started.__len__(), 1)
        for turn in self.client.turns_started:
            self.assertEqual(turn["params"]["input"][0]["text"], GOAL_PROMPT)
            self.assertEqual(turn["params"]["approvalPolicy"], "never")
        self.assertTrue(app._log_path is not None and app._log_path.exists())
        log_content = app._log_path.read_text(encoding="utf-8")
        self.assertIn("fixed_time", log_content)
        self.assertIn("turn_completed", log_content)
        self.assertEqual(str(app.start_btn.cget("state")), "normal")
        self.assertEqual(str(app.prompt_text.cget("state")), "normal")
        self.assertEqual(str(app.pause_btn.cget("state")), "disabled")
        self.assertIn("任务已结束", app.state_label.cget("text"))
        # 设置已保存并且可以重新读回。
        saved = app._store.load()
        self.assertEqual(saved["selected_thread_id"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(saved["prompts"]["goal"], GOAL_PROMPT)

    def test_close_grace_period_waits_before_force_disconnect(self):
        app = self.app

        class NeverFinishesEngine:
            finished = False

            def join(self, timeout=None):
                return None

        app.engine = NeverFinishesEngine()
        app._closing = True
        try:
            self.root.after_cancel(app._tick_after)
        except Exception:
            pass
        start = time.monotonic()
        app._finish_close(start + 0.08)
        # 宽限期之内不应立刻断开 Codex 客户端。
        time.sleep(0.025)
        self.root.update()
        self.assertTrue(self.client.alive)
        destroyed = False
        until = time.monotonic() + 1.0
        while time.monotonic() < until:
            try:
                self.root.update()
                if not self.root.winfo_exists():
                    destroyed = True
                    break
            except self.tk.TclError:
                destroyed = True
                break
            time.sleep(0.01)
        self.assertTrue(destroyed)
        self.assertGreaterEqual(time.monotonic() - start, 0.06)
        self.assertFalse(self.client.alive)


if __name__ == "__main__":
    unittest.main()
