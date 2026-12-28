"""把 Codex 的本地项目登记表与 app-server 返回的聊天列表合并。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any


def is_thread_writer_locked(thread_id: str, codex_home: str | None) -> bool:
    """检测 Codex 的 thread-writer 锁是否正被另一个进程持有。

    Codex 每个已加载聊天对应一个 ``thread-writer-locks/<id>.lock`` 文件，持有者
    以不允许其它写入的共享模式打开它。用 FILE_SHARE_NONE 试开可判断占用；
    不存在或可独占打开的锁视为空闲。非 Windows 平台不做此探测。
    """
    if os.name != "nt" or not codex_home or not thread_id:
        return False
    lock_path = Path(codex_home) / "thread-writer-locks" / f"{thread_id}.lock"
    try:
        if not lock_path.is_file():
            return False
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.CreateFileW(str(lock_path), 0xC0000000, 0, None, 3, 0x80, None)
        invalid = ctypes.c_void_p(-1).value
        if handle in (None, invalid):
            return ctypes.get_last_error() in (32, 33)  # sharing / lock violation
        kernel32.CloseHandle(handle)
        return False
    except OSError:
        return False


def norm_path(path: str) -> str:
    """用于比较的 Windows 路径规范化（不访问磁盘）。"""
    value = str(path or "").strip()
    if value.startswith("\\\\?\\"):
        value = value[4:]
    value = value.replace("/", "\\")
    value = os.path.normpath(value) if value else ""
    return os.path.normcase(value)


def load_project_names(codex_home: str | None) -> tuple[dict[str, str], dict[str, str]]:
    """读取项目的根目录映射和项目 ID 映射。

    读取失败不影响主流程，界面会回退到文件夹名。
    """
    if not codex_home:
        return {}, {}
    db_path = Path(codex_home) / "state_5.sqlite"
    if not db_path.exists():
        return {}, {}
    roots: dict[str, str] = {}
    ids: dict[str, str] = {}
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            for project_id, name, path in connection.execute(
                "SELECT p.id, p.name, r.path FROM projects p JOIN project_roots r ON r.project_id = p.id"
            ):
                ids[str(project_id)] = str(name)
                roots[norm_path(str(path))] = str(name)
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        pass
    return roots, ids


def _shorten(text: str, limit: int = 420) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _is_subagent(thread: dict[str, Any]) -> bool:
    source = thread.get("source")
    if isinstance(source, dict) and "subAgent" in source:
        return True
    if thread.get("parentThreadId") or thread.get("agentNickname") or thread.get("agentRole"):
        return True
    return False


def build_catalog(
    threads: list[dict[str, Any]],
    codex_home: str | None,
    *,
    own_loaded_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    roots, ids = load_project_names(codex_home)
    own_loaded = own_loaded_ids or set()
    catalog: list[dict[str, Any]] = []
    for thread in threads:
        if _is_subagent(thread):
            continue
        cwd = str(thread.get("cwd") or "")
        project = ids.get(str(thread.get("projectId") or ""))
        if not project:
            project = roots.get(norm_path(cwd))
        if not project:
            project = Path(cwd).name if cwd else "未归类"
        name = str(thread.get("name") or "").strip()
        preview = str(thread.get("preview") or "").strip()
        title = name or _shorten(preview, 80) or "未命名聊天"
        entry = dict(thread)
        entry.update(
            {
                "project": project,
                "title": title,
                "preview_short": _shorten(preview, 420),
                "updated_at": int(thread.get("updatedAt") or 0),
                # 本工具自己的 app-server 已加载的聊天不算外部占用，可继续使用。
                "locked": is_thread_writer_locked(str(thread.get("id") or ""), codex_home)
                and str(thread.get("id") or "") not in own_loaded,
            }
        )
        catalog.append(entry)
    catalog.sort(key=lambda item: (item["updated_at"], item.get("id", "")), reverse=True)
    return catalog
