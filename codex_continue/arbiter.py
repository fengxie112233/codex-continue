"""进程内任务优先级仲裁。

续航任务（高优先级）永远优先于刷新任务（低优先级）：

* 续航任务活动期间（运行、间隔、等待额度、暂停等非终态），刷新任务不得发起发送；
* 如果续航任务启动时刷新任务恰好正在发送一个唤醒轮次，刷新任务必须中断该轮并让位，
  续航任务在刷新轮次完全释放之前不会开始发送；
* 两个任务各自拥有独立的引擎、Codex 连接、固定聊天和日志，这里只协调“谁可以使用
  账号额度发送”。
"""

from __future__ import annotations

import threading
from typing import Callable


class TaskArbiter:
    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._continuation_active = False
        self._reserving = False
        self._refresh_turn_active = False
        self._weekly_generation = 0
        self._blocked = ""
        self._revision = 0

    def _changed(self) -> None:
        self._revision += 1
        self._cv.notify_all()

    def wake(self) -> None:
        with self._cv:
            self._changed()

    @property
    def revision(self) -> int:
        with self._cv:
            return self._revision

    def wait_for_change(self, revision: int, timeout: float) -> None:
        """日程等待也可被交接或停止唤醒。版本号避免丢失检查和睡眠之间的信号。"""
        with self._cv:
            self._cv.wait_for(lambda: self._revision != revision, timeout)

    @property
    def weekly_generation(self) -> int:
        with self._cv:
            return self._weekly_generation

    @property
    def blocked(self) -> str:
        with self._cv:
            return self._blocked

    def block(self, reason: str) -> None:
        """结束未知的轮次不能移交。须人工核对后重新打开助手。"""
        with self._cv:
            if not self._blocked:
                self._blocked = reason
                self._changed()

    def reserve_continuation(self, value: bool) -> None:
        """主窗同步校验时阻止小窗新发，校验失败不打断正在进行的轮次。"""
        with self._cv:
            self._reserving = value
            self._changed()

    @property
    def refresh_suspended(self) -> bool:
        with self._cv:
            return self._continuation_active or self._reserving

    @property
    def continuation_active(self) -> bool:
        with self._cv:
            return self._continuation_active

    @property
    def refresh_turn_active(self) -> bool:
        with self._cv:
            return self._refresh_turn_active

    def begin_continuation(self) -> None:
        """标记续航任务进入活动状态（从启动到终态）。"""
        with self._cv:
            self._continuation_active = True
            self._changed()

    def end_continuation(self, *, weekly_reset: bool = False) -> None:
        """标记续航任务已结束/停止/出错，之后刷新任务才可能发送。"""
        with self._cv:
            if weekly_reset and self._continuation_active and not self._blocked:
                self._weekly_generation += 1
            self._continuation_active = False
            self._changed()

    def try_begin_refresh_turn(self) -> bool:
        """刷新任务申请发送一个唤醒轮次；续航任务活动时返回 False。"""
        with self._cv:
            if self._blocked or self._reserving or self._continuation_active or self._refresh_turn_active:
                return False
            self._refresh_turn_active = True
            return True

    def end_refresh_turn(self) -> None:
        with self._cv:
            if self._refresh_turn_active:
                self._refresh_turn_active = False
                self._changed()

    def wait_until_refresh_idle(
        self,
        should_cancel: Callable[[], bool] | None = None,
        *,
        poll_seconds: float = 0.05,
    ) -> bool:
        """供高优先级任务调用：等待刷新任务的在途轮次释放。

        返回 True 表示刷新轮次已释放；返回 False 表示等待期间命中取消条件
        （停止/截止/周额度恢复等）。
        """
        while True:
            with self._cv:
                if not self._refresh_turn_active:
                    return True
            if should_cancel is not None and should_cancel():
                return False
            with self._cv:
                if not self._refresh_turn_active:
                    return True
                self._cv.wait(timeout=poll_seconds)


__all__ = ["TaskArbiter"]
