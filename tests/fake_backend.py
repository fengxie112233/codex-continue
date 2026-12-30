"""用于调度测试的确定性 Codex 假后端。"""

from __future__ import annotations

from typing import Any, Callable

from codex_continue.codex_client import (
    CodexEventGapError,
    CodexRequestCancelled,
    CodexRPCError,
    CodexTimeoutError,
)


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0, mono: float = 1000.0):
        self.wall = start
        self.mono = mono

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


class FakeClient:
    def __init__(
        self,
        clock: FakeClock,
        quota_fn: Callable[[float], Any],
        *,
        turn_duration: float = 10.0,
        duration_fn: Callable[[int, float], float] | None = None,
        now_fn: Callable[[], float] | None = None,
    ):
        self.clock = clock
        self.quota_fn = quota_fn
        self.turn_duration = turn_duration
        self.duration_fn = duration_fn
        self.alive = True
        self._next_seq = 1
        self.events: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.turns: list[dict[str, Any]] = []
        self.turns_started: list[dict[str, Any]] = []
        self.interrupts: list[dict[str, Any]] = []
        self.resume_params: list[dict[str, Any]] = []
        self.quota_reads = 0
        self._active_turn: dict[str, Any] | None = None
        self._failed = False
        self.external_active = False
        self.steer_next_start = False
        self.race_new_active_on_next_start = False
        self.race_turns_created = 0
        self.block_next_turn_start = False
        self.turn_start_waits = 0
        self.close_calls = 0
        self.hide_user_messages_count = 0
        self.ownership_read_error: Exception | None = None
        self.malformed_next_turn_start = False
        self.thread_status = "idle"
        self.block_quota_when_active = False
        self.gap_on_next_wait = False
        self.active_quota_waits = 0
        self.resume_error: str | None = None

    # ---------------------------------------------------------------- events/actions
    def _schedule(self, method: str, params: dict[str, Any], at: float) -> int:
        seq = self._next_seq
        self._next_seq += 1
        self.events.append({"seq": seq, "at": at, "method": method, "params": params})
        return seq

    def at(self, wall_time: float, action: Callable[[], None]) -> None:
        self.actions.append({"at": wall_time, "action": action, "done": False})
        self.actions.sort(key=lambda item: item["at"])

    def _next_target(self, after_seq: int) -> float | None:
        targets: list[float] = []
        for event in self.events:
            if event["seq"] > after_seq and event["at"] > self.clock.wall:
                targets.append(event["at"])
        for action in self.actions:
            if not action["done"] and action["at"] > self.clock.wall:
                targets.append(action["at"])
        return min(targets) if targets else None

    def _run_actions(self) -> None:
        for action in self.actions:
            if not action["done"] and action["at"] <= self.clock.wall + 1e-9:
                action["done"] = True
                action["action"]()

    def _due(self, after_seq: int) -> list[dict[str, Any]]:
        return [
            event
            for event in self.events
            if event["seq"] > after_seq and event["at"] <= self.clock.wall + 1e-9
        ]

    def current_event_seq(self) -> int:
        return self._next_seq - 1

    def wait_events(self, after_seq: int, timeout: float = 0.0) -> tuple[list[dict[str, Any]], int, bool]:
        self._run_actions()
        if self.gap_on_next_wait:
            self.gap_on_next_wait = False
            raise CodexEventGapError("模拟：通知积压导致轮次完成事件丢失")
        deadline = self.clock.mono + max(0.0, timeout)
        while True:
            due = self._due(after_seq)
            if due or self.clock.mono >= deadline - 1e-12:
                break
            # 目标既可能是事件，也可能是定时控制动作；先走到较早的那个。
            next_at = self._next_target(after_seq)
            remaining = deadline - self.clock.mono
            if next_at is None:
                step = remaining
            else:
                step = min(remaining, max(0.0, next_at - self.clock.wall))
            if step <= 1e-12:
                step = remaining
            self.clock.advance(step)
            self._run_actions()
        due = self._due(after_seq)
        messages = [{"jsonrpc": "2.0", "method": event["method"], "params": event["params"]} for event in due]
        new_seq = max((event["seq"] for event in due), default=after_seq)
        return messages, new_seq, self.alive

    # ---------------------------------------------------------------- fake RPC
    def read_rate_limits(self, timeout: float = 25.0, *, should_cancel: Callable[[], bool] | None = None) -> Any:
        self.quota_reads += 1
        if self.block_quota_when_active and self._active_turn is not None:
            # 模拟一个卡住的额度 RPC：期间只有调用方的取消回调能让它醒来。
            self.active_quota_waits += 1
            deadline = self.clock.wall + timeout
            while True:
                if should_cancel is not None and should_cancel():
                    raise CodexRequestCancelled("account/rateLimits/read")
                if self.clock.wall >= deadline:
                    raise CodexTimeoutError("account/rateLimits/read 超时（模拟）")
                self.clock.advance(0.25)
                self._run_actions()
        return self.quota_fn(self.clock.time())

    def request(
        self,
        method: str,
        params: Any = None,
        timeout: float | None = None,
        *,
        should_cancel: Callable[[], bool] | None = None,
        cancel_after_send: bool = True,
    ) -> Any:
        params = params or {}
        if should_cancel is not None and should_cancel():
            raise CodexRequestCancelled(method, sent=False)
        if method == "thread/resume":
            self.resume_params.append(dict(params))
            if self.resume_error:
                raise CodexRPCError("thread/resume", -32600, self.resume_error)
            return {
                "thread": {
                    "id": params.get("threadId"),
                    "cwd": r"D:\demo\project",
                    "status": {"type": self.thread_status},
                },
                "approvalPolicy": params.get("approvalPolicy", "on-request"),
                "cwd": r"D:\demo\project",
            }
        if method == "thread/read":
            return {
                "thread": {
                    "id": params.get("threadId"),
                    "cwd": r"D:\demo\project",
                    "status": {"type": "active"} if self.external_active else {"type": self.thread_status},
                }
            }
        if method == "thread/turns/list":
            limit = int(params.get("limit") or 100)
            records = list(reversed(self.turns_started))[:limit]
            items_view = params.get("itemsView") or "summary"
            if items_view != "notLoaded" and self.ownership_read_error is not None:
                error = self.ownership_read_error
                self.ownership_read_error = None
                raise error
            hide_messages = False
            if items_view != "notLoaded" and self.hide_user_messages_count > 0:
                self.hide_user_messages_count -= 1
                hide_messages = True
            data = []
            for record in records:
                items = []
                if items_view != "notLoaded" and not hide_messages:
                    for msg_index, client_id in enumerate(record.get("client_message_ids") or []):
                        items.append(
                            {
                                "type": "userMessage",
                                "id": f"user-{record['id']}-{msg_index}",
                                "clientId": client_id,
                                "content": [{"type": "text", "text": "fake prompt"}],
                            }
                        )
                data.append(
                    {"id": record["id"], "status": "completed", "startedAt": int(record["at"]), "items": items}
                )
            return {
                "data": data
            }
        if method == "turn/start":
            if self.malformed_next_turn_start:
                self.malformed_next_turn_start = False
                return {"turn": {}}
            if self.block_next_turn_start:
                # 模拟已送达但迟迟未返回的启动请求；这里只在取消回调/超时时退出。
                self.block_next_turn_start = False
                self.turn_start_waits += 1
                deadline = self.clock.wall + (timeout or 45.0)
                while True:
                    if cancel_after_send and should_cancel is not None and should_cancel():
                        raise CodexRequestCancelled("turn/start", sent=True)
                    if self.clock.wall >= deadline:
                        raise CodexTimeoutError("turn/start 超时（模拟）")
                    self.clock.advance(0.25)
                    self._run_actions()
            if self.steer_next_start and self.turns_started:
                self.steer_next_start = False
                return {"turn": {"id": self.turns_started[-1]["id"], "status": "inProgress", "items": []}}
            if self.race_new_active_on_next_start:
                # 模拟 preflight 之后才出现的他人 active 轮：它是新 ID，但已经被
                # 并入本工具的输入，因此该轮有两条 userMessage（外部的 + 本次 marker）。
                self.race_new_active_on_next_start = False
                self.race_turns_created += 1
                race_id = f"race-turn-{self.race_turns_created}"
                record = {
                    "id": race_id,
                    "index": len(self.turns_started) + 1,
                    "at": self.clock.wall,
                    "mono": self.clock.mono,
                    "params": dict(params),
                    "completed": False,
                    "client_message_ids": ["external-client-message", params.get("clientUserMessageId")],
                }
                self.turns_started.append(record)
                return {"turn": {"id": race_id, "status": "inProgress", "items": []}}
            index = len(self.turns_started) + 1
            turn_id = f"turn-{index}"
            record = {
                "id": turn_id,
                "index": index,
                "at": self.clock.wall,
                "mono": self.clock.mono,
                "params": dict(params),
                "completed": False,
                "client_message_ids": [params["clientUserMessageId"]]
                if params.get("clientUserMessageId")
                else [],
            }
            self.turns_started.append(record)
            self._active_turn = record
            if self.block_quota_when_active:
                # 额度 RPC 的慢响应只会在本轮开始后出现。
                self.external_active = False
            duration = (
                self.duration_fn(index, self.clock.wall)
                if self.duration_fn is not None
                else self.turn_duration
            )
            self._schedule(
                "turn/completed",
                {
                    "threadId": params["threadId"],
                    "turn": {
                        "id": turn_id,
                        "status": "completed",
                        "items": [{"type": "agentMessage", "id": f"msg-{index}", "text": "假后端的回复：已完成这一轮。"}],
                    },
                },
                self.clock.wall + duration,
            )
            return {"turn": {"id": turn_id, "status": "inProgress", "items": []}}
        if method == "turn/interrupt":
            self.interrupts.append({"at": self.clock.wall, "params": dict(params)})
            active = self._active_turn
            if active is not None and not active["completed"]:
                active["completed"] = True
                self._schedule(
                    "turn/completed",
                    {
                        "threadId": params["threadId"],
                        "turn": {
                            "id": params["turnId"],
                            "status": "interrupted",
                            "items": [],
                        },
                    },
                    self.clock.wall,
                )
            return {}
        raise AssertionError(f"FakeClient 没有实现 {method}")

    def take_interactive_request(self) -> str | None:
        return None

    def close(self) -> None:
        self.close_calls += 1
        self.alive = False
