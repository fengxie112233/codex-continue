"""Codex app-server 的最小 JSON-RPC 客户端（只使用 Python 标准库）。

每个界面实例启动一个自己的 ``codex app-server`` 子进程，通过 stdin/stdout 使用
Codex 官方协议读取实时额度和聊天列表、恢复固定聊天、开始/中断轮次。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from . import APP_NAME, APP_VERSION
from .quota import quota_from_account_response

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0


class CodexError(RuntimeError):
    """Codex 客户端错误的基类。"""


class CodexConnectionError(CodexError):
    """app-server 进程已结束或无法启动。"""


class CodexTimeoutError(CodexError):
    """请求在指定时间内没有返回。"""


class CodexRequestCancelled(CodexError):
    """调用方为了及时响应停止/截止而放弃了仍在等待的请求。"""

    def __init__(self, method: str, *, sent: bool = True):
        self.method = method
        self.sent = sent
        super().__init__(f"已取消等待 {method} 的返回")


class CodexEventGapError(CodexError):
    """通知积压超过缓冲上限，无法保证轮次完成事件没有丢失。"""


class CodexRPCError(CodexError):
    """app-server 返回了 JSON-RPC error。"""

    def __init__(self, method: str, code: Any, message: str, data: Any = None):
        self.method = method
        self.code = code
        self.rpc_message = str(message)
        self.data = data
        super().__init__(f"{method} 失败（{code}）：{self.rpc_message}")


class UnsupportedInteractiveRequest(CodexError):
    """无人值守客户端不会替用户确认审批或代替用户回答交互问题。"""

    def __init__(self, method: str, params: Any = None):
        self.method = method
        self.params = params
        super().__init__(f"Codex 请求了交互操作：{method}")


def _powershell_appx_codex() -> str | None:
    if not IS_WINDOWS:
        return None
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        location = completed.stdout.strip().splitlines()[-1].strip() if completed.stdout.strip() else ""
        if location:
            candidate = Path(location) / "app" / "resources" / "codex.exe"
            if candidate.is_file():
                return str(candidate)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def find_codex_command() -> str:
    """定位 Codex CLI。支持环境变量覆盖、PATH、用户 bin 目录和商店版 Appx。"""
    override = os.environ.get("CODEX_CONTINUE_CODEX_CMD") or os.environ.get("CODEX_AUTO_CODEX_CMD")
    if override and Path(override).expanduser().is_file():
        return str(Path(override).expanduser())
    for name in ("codex.exe", "codex.cmd", "codex.bat", "codex"):
        found = shutil.which(name)
        if found:
            return found
    home = Path.home()
    for candidate in (
        home / "bin" / "codex.cmd",
        home / "bin" / "codex.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Codex" / "codex.exe",
    ):
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            pass
    appx = _powershell_appx_codex()
    if appx:
        return appx
    raise FileNotFoundError(
        "没有找到 Codex 命令。请安装并登录 Codex 桌面版，或设置环境变量 "
        "CODEX_CONTINUE_CODEX_CMD 指向 codex.exe / codex.cmd。"
    )


class CodexClient:
    # 引擎只需要轮次完成/错误和聊天状态；其余高频流式通知全部让服务端不要发送，
    # 避免一次长轮次把事件环形缓冲塞满。
    _OPT_OUT_NOTIFICATION_METHODS = [
        "account/gatewayOAuth/changed",
        "account/login/completed",
        "account/rateLimits/updated",
        "account/updated",
        "app/list/updated",
        "autoApprovalReview/strictReviewRequired",
        "command/exec/outputDelta",
        "configWarning",
        "deprecationNotice",
        "externalAgentConfig/import/completed",
        "externalAgentConfig/import/progress",
        "fs/changed",
        "fuzzyFileSearch/sessionCompleted",
        "fuzzyFileSearch/sessionUpdated",
        "guardianWarning",
        "hook/completed",
        "hook/started",
        "item/agentMessage/delta",
        "item/autoApprovalReview/completed",
        "item/autoApprovalReview/started",
        "item/commandExecution/outputDelta",
        "item/commandExecution/terminalInteraction",
        "item/completed",
        "item/fileChange/outputDelta",
        "item/fileChange/patchUpdated",
        "item/mcpToolCall/progress",
        "item/plan/delta",
        "item/reasoning/summaryPartAdded",
        "item/reasoning/summaryTextDelta",
        "item/reasoning/textDelta",
        "item/started",
        "mcpServer/event/stream/notification",
        "mcpServer/oauthLogin/completed",
        "mcpServer/startupStatus/updated",
        "model/rerouted",
        "model/safetyBuffering/updated",
        "model/verification",
        "modelProvider/authRecoveryCompleted",
        "modelProvider/authRecoveryStarted",
        "process/exited",
        "process/outputDelta",
        "project/changed",
        "remoteControl/status/changed",
        "serverRequest/resolved",
        "skills/changed",
        "thread/archived",
        "thread/attachment/updated",
        "thread/closed",
        "thread/compacted",
        "thread/deleted",
        "thread/environment/connected",
        "thread/environment/disconnected",
        "thread/goal/cleared",
        "thread/goal/updated",
        "thread/name/updated",
        "thread/prediction/updated",
        "thread/project/updated",
        "thread/queue/changed",
        "thread/readState/changed",
        "thread/realtime/closed",
        "thread/realtime/error",
        "thread/realtime/item/completed",
        "thread/realtime/item/started",
        "thread/realtime/item/transcript/delta",
        "thread/realtime/itemAdded",
        "thread/realtime/outputAudio/delta",
        "thread/realtime/sdp",
        "thread/realtime/started",
        "thread/realtime/transcript/delta",
        "thread/realtime/transcript/done",
        "thread/reverted",
        "thread/sample/textDelta",
        "thread/search/partial",
        "thread/section/changed",
        "thread/settings/updated",
        "thread/started",
        "thread/tokenUsage/updated",
        "thread/unarchived",
        "turn/diff/updated",
        "turn/moderationMetadata",
        "turn/plan/updated",
        "warning",
        "windows/worldWritableWarning",
        "windowsSandbox/setupCompleted",
    ]

    def __init__(
        self,
        command: str | None = None,
        *,
        request_timeout: float = 30.0,
    ):
        self.command = command or find_codex_command()
        self.request_timeout = request_timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._write_lock = threading.Lock()
        self._condition = threading.Condition()
        self._alive = False
        self._closing = False
        self._next_id = 1
        self._responses: dict[int, dict[str, Any]] = {}
        self._abandoned_ids: set[int] = set()
        self._events: deque[tuple[int, dict[str, Any]]] = deque(maxlen=6000)
        self._dropped_through_seq = 0
        self._next_seq = 1
        self._alive_seq = 0
        self._stderr: deque[str] = deque(maxlen=120)
        self._last_error = ""
        self._server_request_handler: Callable[[str, Any], Any] | None = None
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self.codex_home: str | None = None
        self.user_agent: str | None = None
        self.server_version: str | None = None
        self._interactive_lock = threading.Lock()
        self.last_interactive_request: str | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> "CodexClient":
        if self._proc is not None:
            raise CodexError("客户端已经启动过")
        if not self._alive and not self._closing:
            self._launch()
        return self

    def _launch(self) -> None:
        path = str(self.command)
        env = os.environ.copy()
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
            "env": env,
            "cwd": str(Path.home()),
        }
        if IS_WINDOWS:
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW
        if path.lower().endswith((".cmd", ".bat")):
            if not IS_WINDOWS:
                raise CodexError("批处理格式的 Codex 命令只支持 Windows")
            comspec = os.environ.get("COMSPEC", "cmd.exe")
            # cmd /s /c 的引号规则需要整条命令行，不能使用列表形式。
            cmdline = f'"{comspec}" /d /s /c ""{path}" app-server"'
            self._proc = subprocess.Popen(cmdline, **popen_kwargs)
        else:
            self._proc = subprocess.Popen([path, "app-server"], **popen_kwargs)
        self._alive = True
        self._closing = False
        self._last_error = ""
        self._alive_seq += 1
        self._reader = threading.Thread(target=self._stdout_loop, name="codex-stdout", daemon=True)
        self._stderr_reader = threading.Thread(target=self._stderr_loop, name="codex-stderr", daemon=True)
        self._reader.start()
        self._stderr_reader.start()
        try:
            result = self.request(
                "initialize",
                {
                    "clientInfo": {"name": "codex-continue-desktop", "title": APP_NAME, "version": APP_VERSION},
                    "capabilities": {
                        "experimentalApi": True,
                        "optOutNotificationMethods": list(self._OPT_OUT_NOTIFICATION_METHODS),
                    },
                },
                timeout=40.0,
            )
            self.user_agent = str(result.get("userAgent") or "")
            self.codex_home = result.get("codexHome")
            parts = self.user_agent.split("/")
            if len(parts) >= 2:
                self.server_version = parts[1].split(" ")[0]
            self.notify("initialized", {})
        except Exception:
            self.close()
            raise

    @property
    def alive(self) -> bool:
        with self._condition:
            return self._alive and not self._closing

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        with self._condition:
            self._closing = True
            self._alive = False
            self._condition.notify_all()
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            self._kill_tree(proc)
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        self._proc = None

    @staticmethod
    def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
        if IS_WINDOWS:
            try:
                completed = subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=6,
                    creationflags=CREATE_NO_WINDOW,
                )
                if completed.returncode == 0:
                    return
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            proc.kill()
        except OSError:
            pass

    # ------------------------------------------------------------------ readers
    def _stdout_loop(self) -> None:
        stream = self._proc.stdout if self._proc else None
        if stream is None:
            return
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    self._append_stderr(f"[stdout non-json] {text[:500]}")
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        except (OSError, ValueError) as exc:
            self._append_stderr(f"[stdout reader] {exc}")
        finally:
            self._mark_dead("Codex app-server 进程已结束")

    def _stderr_loop(self) -> None:
        stream = self._proc.stderr if self._proc else None
        if stream is None:
            return
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if text:
                    self._append_stderr(text)
        except OSError:
            pass

    def _append_stderr(self, line: str) -> None:
        with self._condition:
            self._stderr.append(line[:1200])

    def stderr_tail(self, lines: int = 5) -> str:
        with self._condition:
            selected = list(self._stderr)[-lines:]
        return "\n".join(selected)

    def _mark_dead(self, reason: str) -> None:
        with self._condition:
            if not self._alive and self._closing:
                return
            self._alive = False
            self._last_error = reason
            self._condition.notify_all()

    def _dispatch(self, message: dict[str, Any]) -> None:
        has_id = "id" in message and message.get("id") is not None
        has_method = isinstance(message.get("method"), str)
        if has_id and has_method:
            self._handle_server_request(message)
            return
        if has_id:
            try:
                request_id = int(message["id"])
            except (TypeError, ValueError):
                return
            with self._condition:
                if request_id in self._abandoned_ids:
                    self._abandoned_ids.discard(request_id)
                else:
                    self._responses[request_id] = message
                self._condition.notify_all()
            return
        if has_method:
            with self._condition:
                seq = self._next_seq
                self._next_seq += 1
                if self._events.maxlen is not None and len(self._events) >= self._events.maxlen:
                    dropped_seq, _ = self._events.popleft()
                    self._dropped_through_seq = max(self._dropped_through_seq, dropped_seq)
                self._events.append((seq, message))
                self._condition.notify_all()

    def _handle_server_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = str(message.get("method"))
        params = message.get("params")
        with self._interactive_lock:
            self.last_interactive_request = method
        response: dict[str, Any]
        try:
            handler = self._server_request_handler
            if handler is None:
                raise UnsupportedInteractiveRequest(method, params)
            result = handler(method, params)
            if isinstance(result, dict) and result.get("__error__"):
                response = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": str(result.get("message") or "无人值守模式不处理交互请求")},
                }
            else:
                response = {"jsonrpc": "2.0", "id": request_id, "result": result if result is not None else {}}
        except Exception as exc:  # 必须给服务端回一个响应，否则这一轮会永久挂起。
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"无人值守客户端无法处理此交互请求：{method}（{exc}）"},
            }
        try:
            self._write(response)
        except Exception:
            pass

    def set_server_request_handler(self, handler: Callable[[str, Any], Any] | None) -> None:
        self._server_request_handler = handler

    def take_interactive_request(self) -> str | None:
        with self._interactive_lock:
            value = self.last_interactive_request
            self.last_interactive_request = None
            return value

    # ------------------------------------------------------------------ JSON-RPC
    def _write(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise CodexConnectionError("Codex app-server 尚未启动")
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise CodexConnectionError(f"无法写入 Codex app-server：{exc}") from exc

    def notify(self, method: str, params: Any = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._write(payload)

    def request(
        self,
        method: str,
        params: Any = None,
        timeout: float | None = None,
        *,
        should_cancel: Callable[[], bool] | None = None,
        cancel_after_send: bool = True,
    ) -> Any:
        timeout = self.request_timeout if timeout is None else timeout
        with self._condition:
            if not self._alive or self._closing:
                detail = f"（{self._last_error}）" if self._last_error else ""
                raise CodexConnectionError(f"Codex app-server 未连接{detail}")
            if should_cancel is not None and should_cancel():
                raise CodexRequestCancelled(method, sent=False)
            request_id = self._next_id
            self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._write(payload)
        except CodexConnectionError:
            raise
        deadline = time.monotonic() + timeout
        with self._condition:
            while request_id not in self._responses:
                if not self._alive or self._closing:
                    detail = f"：{self._last_error}" if self._last_error else ""
                    raise CodexConnectionError(f"等待 {method} 返回时 Codex app-server 已断开{detail}")
                if cancel_after_send and should_cancel is not None and should_cancel():
                    self._abandoned_ids.add(request_id)
                    raise CodexRequestCancelled(method)
                remain = deadline - time.monotonic()
                if remain <= 0:
                    self._abandoned_ids.add(request_id)
                    raise CodexTimeoutError(f"{method} 超时（{timeout:g} 秒）")
                self._condition.wait(min(remain, 0.1 if should_cancel is not None else 0.5))
            message = self._responses.pop(request_id)
        if "error" in message:
            error = message.get("error") or {}
            raise CodexRPCError(method, error.get("code"), error.get("message", "未知错误"), error.get("data"))
        return message.get("result")

    # ------------------------------------------------------------------ events
    def current_event_seq(self) -> int:
        with self._condition:
            return self._next_seq - 1

    def wait_events(self, after_seq: int, timeout: float = 0.0) -> tuple[list[dict[str, Any]], int, bool]:
        """等待并取出序号大于 after_seq 的通知。

        返回 ``(events, new_seq, alive)``。进程退出后仍会先把已收到的通知取完。
        new_seq 是本批最后一条事件序号；如果没有新事件，保持不变。
        """
        with self._condition:
            deadline = time.monotonic() + max(0.0, timeout)
            while self._alive and self._next_seq - 1 <= after_seq:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    break
                self._condition.wait(min(remain, 0.25))
            if self._dropped_through_seq > after_seq:
                raise CodexEventGapError(
                    f"Codex 通知积压：序号 {after_seq + 1}–{self._dropped_through_seq} 已被缓冲丢弃"
                )
            selected = [msg for seq, msg in self._events if seq > after_seq]
            new_seq = self._next_seq - 1 if selected else after_seq
            alive = self._alive and not self._closing
        return selected, new_seq, alive

    # ------------------------------------------------------------------ operations
    def read_rate_limits(
        self,
        timeout: float = 25.0,
        *,
        should_cancel: Callable[[], bool] | None = None,
    ) -> Any:
        result = self.request("account/rateLimits/read", {}, timeout=timeout, should_cancel=should_cancel)
        try:
            return quota_from_account_response(result, time.time())
        except (TypeError, ValueError, OverflowError) as exc:
            raise CodexError(f"无法确认实时额度：{exc}") from exc

    def list_threads(self, page_limit: int = 100, max_pages: int = 20) -> list[dict[str, Any]]:
        """读取普通聊天（不含子代理、默认不含归档）。自动翻页。"""
        collected: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(max_pages):
            params: dict[str, Any] = {
                "limit": page_limit,
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "useStateDbOnly": True,
                "archived": False,
            }
            if cursor:
                params["cursor"] = cursor
            result = self.request("thread/list", params, timeout=45.0) or {}
            data = result.get("data")
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item.get("id"):
                        collected.append(item)
            next_cursor = result.get("nextCursor")
            if not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)
        return collected

    def loaded_thread_ids(self, timeout: float = 10.0) -> set[str]:
        """返回本客户端 app-server 当前已加载/持有 writer 的聊天 ID。"""
        result = self.request("thread/loaded/list", {"limit": 100}, timeout=timeout) or {}
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, list):
            return set()
        return {str(item) for item in data if isinstance(item, str)}


__all__ = [
    "CodexClient",
    "CodexError",
    "CodexConnectionError",
    "CodexRPCError",
    "CodexTimeoutError",
    "CodexRequestCancelled",
    "CodexEventGapError",
    "UnsupportedInteractiveRequest",
    "find_codex_command",
]
