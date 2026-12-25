"""Offline checks of the v0.2 event classifier and task-local background flag."""

import asyncio
import unittest
from astrbot_plugin_system_watchdog.telemetry import classify_failure, in_background


class Labels(unittest.TestCase):
    def test_overflow(self):
        for text in (
            "Context still exceeds max tokens",
            "context_length_exceeded",
            "上下文长度超过限制",
        ):
            self.assertEqual(classify_failure(text), "context_overflow")

    def test_rate_limit(self):
        for text in ("HTTP 429", "Too Many Requests", "API 调用过于频繁"):
            self.assertEqual(classify_failure(text), "rate_limit")

    def test_timeout(self):
        self.assertEqual(classify_failure("MCP 超时"), "timeout")

    def test_auth(self):
        self.assertEqual(classify_failure("HTTP/1.1 403"), "auth")

    def test_unknown_not_raw(self):
        for value in ("user=429 request=401", None, {}, object()):
            self.assertEqual(classify_failure(value), "unknown")


class TaskIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_background_only_for_own_children(self):
        async def read():
            await asyncio.sleep(0)
            return in_background.get()

        root = asyncio.create_task(read())
        mark = in_background.set(True)
        try:
            self.assertEqual(await asyncio.gather(root, read()), [False, True])
        finally:
            in_background.reset(mark)
        self.assertFalse(in_background.get())
