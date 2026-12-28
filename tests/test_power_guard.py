from __future__ import annotations

import ctypes
import os
import unittest
from ctypes import wintypes

from codex_continue.power_guard import IS_WINDOWS, WindowsPowerGuard

WM_QUERYENDSESSION = 0x0011


def send_query_end_session(hwnd: int) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    return int(user32.SendMessageW(hwnd, WM_QUERYENDSESSION, 0, 0))


@unittest.skipUnless(IS_WINDOWS, "防关机保护仅支持 Windows")
class WindowsPowerGuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = WindowsPowerGuard()
        self.addCleanup(self.guard.close)

    def test_enabled_guard_denies_end_session_and_registers_reason(self):
        self.assertFalse(self.guard.enabled)
        # 未开启时窗口过程允许结束会话（返回 TRUE），不能影响系统正常关机。
        self.assertNotEqual(send_query_end_session(self.guard.hwnd), 0)
        self.guard.enable()
        self.assertTrue(self.guard.enabled)
        self.assertEqual(send_query_end_session(self.guard.hwnd), 0)
        reason = self.guard.query_block_reason()
        self.assertIn("Codex", reason)
        self.assertIn("自动更新", reason)

    def test_disable_releases_block_and_allows_end_session_again(self):
        self.guard.enable()
        self.assertEqual(send_query_end_session(self.guard.hwnd), 0)
        self.guard.disable()
        self.assertFalse(self.guard.enabled)
        self.assertEqual(self.guard.query_block_reason(), "")
        self.assertNotEqual(send_query_end_session(self.guard.hwnd), 0)
        # 再次开启/关闭保持幂等，不会叠加引用或抛错。
        self.guard.enable()
        self.guard.enable()
        self.guard.disable()
        self.guard.disable()
        self.assertFalse(self.guard.enabled)

    def test_close_releases_state_and_window(self):
        self.guard.enable()
        self.guard.close()
        self.assertFalse(self.guard.enabled)
        self.assertIsNone(self.guard.hwnd)


if __name__ == "__main__":
    unittest.main()
