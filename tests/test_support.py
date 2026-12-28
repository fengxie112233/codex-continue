from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from codex_continue.catalog import build_catalog, norm_path
from codex_continue.settings import SettingsStore, default_settings
from codex_continue.timeutil import fmt_duration, parse_bjt_fields


class CatalogTests(unittest.TestCase):
    def test_norm_path_handles_windows_prefix_slashes_and_case(self):
        a = norm_path(r"\\?\D:\Demo\Project")
        b = norm_path("d:/demo/project")
        self.assertEqual(a, b)

    def test_catalog_filters_subagents_and_enriches_projects(self):
        raw = [
            {
                "id": "a",
                "name": "主聊天",
                "preview": "hello",
                "cwd": r"D:\demo\project",
                "updatedAt": 20,
                "source": "vscode",
                "projectId": None,
            },
            {
                "id": "b",
                "name": "Guardian review",
                "preview": "review",
                "cwd": r"D:\demo\project",
                "updatedAt": 30,
                "source": {"subAgent": {"other": "guardian"}},
            },
            {
                "id": "c",
                "preview": "无标题聊天",
                "cwd": r"D:\other",
                "updatedAt": 10,
                "source": "vscode",
            },
        ]
        # 不提供真实 codex_home 时回退到文件夹名。
        result = build_catalog(raw, None)
        self.assertEqual([item["id"] for item in result], ["a", "c"])
        self.assertEqual(result[0]["project"], "project")
        self.assertEqual(result[0]["title"], "主聊天")
        self.assertEqual(result[1]["project"], "other")
        self.assertEqual(result[1]["title"], "无标题聊天")
        self.assertEqual(result[1]["updated_at"], 10)


class SettingsTests(unittest.TestCase):
    def test_defaults_round_trip_and_corruption_fallback(self):
        with tempfile.TemporaryDirectory(prefix="codex-continue-settings-") as folder:
            store = SettingsStore(Path(folder))
            self.assertEqual(store.load()["prompts"]["fixed"], "继续")
            self.assertTrue(store.load()["prevent_shutdown"])
            settings = default_settings(parse_bjt_fields("2026-12-26", "16:55"))
            settings["selected_thread_id"] = "thread-1"
            settings["prompts"]["goal"] = "我的目标指令"
            settings["interval_seconds"] = 7
            store.save(settings)
            loaded = store.load()
            self.assertEqual(loaded["selected_thread_id"], "thread-1")
            self.assertEqual(loaded["prompts"]["goal"], "我的目标指令")
            self.assertEqual(loaded["interval_seconds"], 7)
            store.path.write_text("{not-json", encoding="utf-8")
            fallback = store.load()
            self.assertEqual(fallback["prompts"]["fixed"], "继续")
            self.assertIn("stop_date", fallback)

    def test_invalid_values_are_normalized(self):
        with tempfile.TemporaryDirectory(prefix="codex-continue-settings-") as folder:
            store = SettingsStore(Path(folder))
            store.path.parent.mkdir(parents=True, exist_ok=True)
            store.path.write_text(
                json.dumps({"interval_seconds": 99999, "mode": "bogus", "prompts": {"goal": 1}}),
                encoding="utf-8",
            )
            loaded = store.load()
            self.assertEqual(loaded["interval_seconds"], 3600)
            self.assertEqual(loaded["mode"], "goal")
            self.assertIsInstance(loaded["prompts"]["goal"], str)

    def test_v1_settings_migration_clears_old_implicit_approval_opt_in(self):
        with tempfile.TemporaryDirectory(prefix="codex-continue-settings-") as folder:
            store = SettingsStore(Path(folder))
            store.directory.mkdir(parents=True, exist_ok=True)
            store.path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "selected_thread_id": "keep-me",
                        "autonomous_no_approval": True,
                        "interval_seconds": 9,
                    }
                ),
                encoding="utf-8",
            )
            migrated = store.load()
            self.assertEqual(migrated["version"], 2)
            self.assertFalse(migrated["autonomous_no_approval"])
            self.assertEqual(migrated["selected_thread_id"], "keep-me")
            self.assertEqual(migrated["interval_seconds"], 9)
            # 未保存前的内存迁移已生效；即使保存后 legacy true 也不会复活。
            store.save(migrated)
            self.assertFalse(store.load()["autonomous_no_approval"])
            # v2 下用户明确重新勾选可以开启，并会被持久化为明确 opt-in。
            migrated["autonomous_no_approval"] = True
            store.save(migrated)
            self.assertTrue(store.load()["autonomous_no_approval"])


if __name__ == "__main__":
    unittest.main()
