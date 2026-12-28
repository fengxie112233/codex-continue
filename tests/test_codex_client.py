from __future__ import annotations

import io
import json
import threading
import time
import unittest
from types import SimpleNamespace

from codex_continue.codex_client import (
    CodexClient,
    CodexEventGapError,
    CodexRequestCancelled,
)


class CodexClientInternalTests(unittest.TestCase):
    def make_client(self) -> CodexClient:
        # 不启动真正子进程，只验证客户端自己的等待/缓冲逻辑。
        client = CodexClient("unused-codex-command")
        client._alive = True
        client._proc = SimpleNamespace(stdin=io.BytesIO(), pid=12345)
        return client

    def test_request_can_be_cancelled_by_caller_and_late_response_is_discarded(self):
        client = self.make_client()
        cancel = threading.Event()
        result: list[BaseException] = []

        def worker():
            try:
                client.request("slow/quota/read", {}, timeout=2.0, should_cancel=cancel.is_set)
            except BaseException as exc:  # noqa: BLE001 - 记录到主线程断言
                result.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.12)
        cancel.set()
        thread.join(timeout=1.5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], CodexRequestCancelled)
        self.assertTrue(result[0].sent)

        sent = json.loads(client._proc.stdin.getvalue().decode("utf-8").strip())
        request_id = sent["id"]
        # 迟到的响应被丢弃，不会污染后续响应表，也不会被当成别的请求结果。
        client._dispatch({"jsonrpc": "2.0", "id": request_id, "result": {"late": True}})
        self.assertNotIn(request_id, client._responses)
        self.assertNotIn(request_id, client._abandoned_ids)

        sent_before = client._proc.stdin.getvalue()
        with self.assertRaises(CodexRequestCancelled) as caught:
            client.request("slow/not-sent", {}, timeout=2.0, should_cancel=cancel.is_set)
        self.assertFalse(caught.exception.sent)
        self.assertEqual(client._proc.stdin.getvalue(), sent_before)

    def test_event_ring_overflow_raises_instead_of_silently_skipping_events(self):
        client = self.make_client()
        for index in range(6001):
            client._dispatch({"jsonrpc": "2.0", "method": "noisy/notification", "params": {"n": index}})
        self.assertEqual(client.current_event_seq(), 6001)
        with self.assertRaises(CodexEventGapError):
            client.wait_events(0, 0.0)
        messages, cursor, alive = client.wait_events(1, 0.0)
        self.assertTrue(alive)
        self.assertEqual(len(messages), 6000)
        self.assertEqual(cursor, 6001)
        messages, cursor, alive = client.wait_events(cursor, 0.0)
        self.assertEqual(messages, [])
        self.assertEqual(cursor, 6001)

    def test_noisy_notifications_are_opted_out_but_completion_stays_enabled(self):
        methods = set(CodexClient._OPT_OUT_NOTIFICATION_METHODS)
        self.assertNotIn("turn/completed", methods)
        self.assertNotIn("error", methods)
        self.assertIn("item/agentMessage/delta", methods)
        self.assertIn("account/rateLimits/updated", methods)


if __name__ == "__main__":
    unittest.main()
