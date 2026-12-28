"""在 Windows 上阻止自动关机/重启和空闲睡眠。

这是一个按进程生效的轻量保护（无需管理员权限，也不修改 Windows Update 策略）：

* 用一个隐藏的顶层窗口处理 ``WM_QUERYENDSESSION``：保护开启时返回 0 拒绝关机/
  重启/注销，并通过 ``ShutdownBlockReasonCreate`` 告诉 Windows 阻止原因；
* 用 ``SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`` 阻止系统
  空闲睡眠（显示器仍可按电源计划关闭，省电且不影响后台任务）。

退出应用或关闭保护后，会销毁理由并恢复线程执行状态，用户可正常关机。
Windows 管理员强制重启、断电、蓝屏等无法由普通进程拦截。
"""

from __future__ import annotations

import ctypes
import os
import threading
import uuid
from ctypes import wintypes
from typing import Any

IS_WINDOWS = os.name == "nt"

WM_CLOSE = 0x0010
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016

ES_SYSTEM_REQUIRED = 0x00000001
ES_CONTINUOUS = 0x80000000

DEFAULT_REASON = "Codex 续航助手正在保护 Codex 任务，防止 Windows 自动更新重启中断工作。"


class PowerGuardError(OSError):
    """无法注册或修改 Windows 的防关机/防睡眠状态。"""


if IS_WINDOWS:
    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(
        _LRESULT,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", ctypes.c_void_p),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]


class WindowsPowerGuard:
    """在创建它的 UI 线程上持有防关机与防睡眠状态。

    所有方法都应在创建实例的同一线程调用（本程序是 Tk 主线程）。
    """

    def __init__(self, reason: str = DEFAULT_REASON):
        if not IS_WINDOWS:
            raise PowerGuardError("防关机/防睡眠保护仅支持 Windows")
        self._owner_thread = threading.get_ident()
        self._enabled = False
        self._sleep_blocked = False
        self._shutdown_blocked = False
        self._reason: str | None = None
        self._hwnd: Any = None
        self._hinst: Any = None
        self._class_name: str | None = None
        self._wndproc: Any = None
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._setup_api()
        self._create_hidden_window()

    def _setup_api(self) -> None:
        u = self._user32
        k = self._kernel32
        u.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        u.RegisterClassExW.restype = wintypes.ATOM
        u.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        u.UnregisterClassW.restype = wintypes.BOOL
        u.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            ctypes.c_void_p,
            wintypes.HINSTANCE,
            ctypes.c_void_p,
        ]
        u.CreateWindowExW.restype = wintypes.HWND
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.DestroyWindow.restype = wintypes.BOOL
        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.DefWindowProcW.restype = _LRESULT
        u.ShutdownBlockReasonCreate.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        u.ShutdownBlockReasonCreate.restype = wintypes.BOOL
        u.ShutdownBlockReasonDestroy.argtypes = [wintypes.HWND]
        u.ShutdownBlockReasonDestroy.restype = wintypes.BOOL
        u.ShutdownBlockReasonQuery.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        u.ShutdownBlockReasonQuery.restype = wintypes.BOOL
        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k.GetModuleHandleW.restype = ctypes.c_void_p
        k.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        k.SetThreadExecutionState.restype = wintypes.DWORD

    def _create_hidden_window(self) -> None:
        self._hinst = self._kernel32.GetModuleHandleW(None)
        if not self._hinst:
            raise PowerGuardError(f"GetModuleHandleW 失败：{ctypes.get_last_error()}")
        self._class_name = f"CodexContinuePowerGuard_{os.getpid()}_{uuid.uuid4().hex}"
        # 必须保留 ctypes 回调引用，直到窗口销毁，否则 Windows 可能回调到已释放地址。
        self._wndproc = _WNDPROC(self._window_proc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wndproc
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = self._hinst
        wc.lpszClassName = self._class_name
        atom = self._user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            raise PowerGuardError(f"RegisterClassExW 失败（{err}）：{ctypes.FormatError(err)}")
        # 注意：不能使用 HWND_MESSAGE。消息窗口不接收 WM_QUERYENDSESSION 等广播；
        # 这里创建的是隐藏的普通顶层窗口，不显示在任务栏，也不抢焦点。
        hwnd = self._user32.CreateWindowExW(
            0,
            self._class_name,
            "Codex Continue Power Guard",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            self._hinst,
            None,
        )
        if not hwnd:
            err = ctypes.get_last_error()
            self._user32.UnregisterClassW(self._class_name, self._hinst)
            self._class_name = None
            raise PowerGuardError(f"CreateWindowExW 失败（{err}）：{ctypes.FormatError(err)}")
        self._hwnd = hwnd

    def _window_proc(self, hwnd: Any, message: int, wparam: int, lparam: int) -> int:
        try:
            if message == WM_QUERYENDSESSION:
                # 返回 0 (FALSE) 拒绝结束会话；Windows 会显示 ShutdownBlockReasonCreate 的理由。
                return 0 if self._enabled else 1
            if message == WM_ENDSESSION:
                # 不接受被迫结束会话的通知；正常关机应已被上面的 WM_QUERYENDSESSION 拦住。
                return 0
            if message == WM_CLOSE:
                # 隐藏保护窗口不允许被普通窗口消息关闭；由 close() 用 DestroyWindow 清理。
                return 0
        except Exception:
            pass
        try:
            return int(self._user32.DefWindowProcW(hwnd, message, wparam, lparam))
        except Exception:
            return 0

    def _check_thread(self) -> None:
        if threading.get_ident() != self._owner_thread:
            raise RuntimeError("WindowsPowerGuard 必须在创建它的线程上调用")

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def block_reason(self) -> str | None:
        return self._reason if self._enabled else None

    @property
    def hwnd(self) -> Any:
        return self._hwnd

    def enable(self, reason: str | None = None) -> None:
        self._check_thread()
        if not self._hwnd:
            raise PowerGuardError("保护窗口已关闭")
        reason = (reason or DEFAULT_REASON).strip() or DEFAULT_REASON
        if self._enabled:
            if reason != self._reason:
                if not self._user32.ShutdownBlockReasonCreate(self._hwnd, reason):
                    err = ctypes.get_last_error()
                    raise PowerGuardError(f"ShutdownBlockReasonCreate 失败（{err}）：{ctypes.FormatError(err)}")
                self._reason = reason
            return

        # 注册关机阻止理由（在任务管理器/Windows 更新界面可显示原因）。
        if not self._user32.ShutdownBlockReasonCreate(self._hwnd, reason):
            err = ctypes.get_last_error()
            raise PowerGuardError(f"ShutdownBlockReasonCreate 失败（{err}）：{ctypes.FormatError(err)}")
        self._shutdown_blocked = True
        self._reason = reason
        # 阻止会话空闲睡眠。保留显示器电源策略：屏幕可以熄灭，CPU/网络/任务仍继续。
        previous = self._kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        if not previous:
            err = ctypes.get_last_error()
            self._user32.ShutdownBlockReasonDestroy(self._hwnd)
            self._shutdown_blocked = False
            self._reason = None
            raise PowerGuardError(f"SetThreadExecutionState 失败（{err}）：{ctypes.FormatError(err)}")
        self._sleep_blocked = True
        self._enabled = True

    def disable(self) -> None:
        self._check_thread()
        self._enabled = False
        errors: list[int] = []
        if self._hwnd and self._shutdown_blocked:
            if not self._user32.ShutdownBlockReasonDestroy(self._hwnd):
                errors.append(ctypes.get_last_error())
            self._shutdown_blocked = False
        if self._sleep_blocked:
            if not self._kernel32.SetThreadExecutionState(ES_CONTINUOUS):
                errors.append(ctypes.get_last_error())
            self._sleep_blocked = False
        self._reason = None
        if errors:
            raise PowerGuardError(f"释放电源保护时 Windows 返回错误：{errors[-1]}")

    def query_block_reason(self) -> str:
        """向 Windows 查询当前注册的阻止关机理由（用于诊断/测试）。"""
        self._check_thread()
        if not self._hwnd or not self._shutdown_blocked:
            return ""
        buffer = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buffer))
        if not self._user32.ShutdownBlockReasonQuery(self._hwnd, buffer, ctypes.byref(size)):
            return ""
        return buffer.value

    def close(self) -> None:
        self._check_thread()
        try:
            self.disable()
        except PowerGuardError:
            pass
        hwnd = self._hwnd
        self._hwnd = None
        if hwnd:
            self._user32.DestroyWindow(hwnd)
        if self._class_name and self._hinst:
            self._user32.UnregisterClassW(self._class_name, self._hinst)
            self._class_name = None
        self._wndproc = None

    def __del__(self) -> None:
        # 不要依赖析构来保证安全：正常退出路径必须调用 close()/disable()。
        try:
            if IS_WINDOWS and getattr(self, "_hwnd", None) and threading.get_ident() == getattr(self, "_owner_thread", None):
                self.close()
        except Exception:
            pass


__all__ = ["DEFAULT_REASON", "IS_WINDOWS", "PowerGuardError", "WindowsPowerGuard"]
