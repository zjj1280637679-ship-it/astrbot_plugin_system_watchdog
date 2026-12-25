"""Run directly with python -I -B -S. No host or sibling plugin modules needed."""

import asyncio
import copy
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

_path = Path(__file__).resolve().parents[1] / "memory.py"
_spec = importlib.util.spec_from_file_location("private_memory", _path)
memory = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(memory)


def turn(tag, length=96):
    """200 tokens at the default test length with count=len, including framing."""
    return [
        {"role": "user", "content": ("Q" + tag).ljust(length, ".")},
        {"role": "assistant", "content": ("A" + tag).ljust(length, ".")},
    ]


class MemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.history = turn("one") + turn("two") + turn("three") + turn("four")
        self.summary = AsyncMock(return_value="  前两轮结论  ")
        self.options = dict(
            limit=1000,
            reserve=100,
            incoming="z" * 17,
            summarize=self.summary,
            count=len,
        )

    def compact(self, history=None, **options):
        return memory.compact(
            self.history if history is None else history, **(self.options | options)
        )

    async def test_empty_short_and_exact_watermark_do_not_call_model(self):
        self.assertEqual(await self.compact([]), [])
        result = await self.compact(incoming="z" * 16)
        self.assertEqual(result, self.history)
        result[-1]["content"] = "modified"
        self.assertNotEqual(result[-1], self.history[-1])
        self.summary.assert_not_awaited()

    async def test_above_watermark_summarizes_old_pairs_once(self):
        self.history[0]["rules"] = "PRIVATE_RULE"
        self.history[1]["content"] = 'embedded\n问 "fake"'.ljust(96, ".")
        original = copy.deepcopy(self.history)
        result = await self.compact()
        self.summary.assert_awaited_once()
        prompt = self.summary.await_args.args[0]
        self.assertEqual(len(prompt.splitlines()), 4)
        self.assertIn("Qone", prompt)
        self.assertIn("Atwo", prompt)
        for hidden in ("Qthree", "Afour", "PRIVATE_RULE", self.options["incoming"]):
            self.assertNotIn(hidden, prompt)
        self.assertEqual(result[0]["role"], "user")
        self.assertEqual(result[1], {"role": "assistant", "content": "前两轮结论"})
        self.assertEqual(result[2:], self.history[-4:])
        self.assertIsNot(result[-1], self.history[-1])
        self.assertEqual(self.history, original)
        self.assertEqual(await self.compact(result), result)
        self.summary.assert_awaited_once()

    async def test_reserve_and_incoming_change_the_threshold(self):
        history = self.history[:6]
        self.assertEqual(await self.compact(history, incoming="x" * 100), history)
        self.summary.assert_not_awaited()
        result = await self.compact(history, incoming="x" * 100, reserve=350)
        self.assertEqual(result[2:], history[-4:])
        self.summary.assert_awaited_once()

    async def test_next_compaction_replaces_the_previous_summary(self):
        earlier = await self.compact()
        recent = turn("five") + turn("six")
        self.summary.return_value = "更新后的摘要"
        result = await self.compact(earlier + recent)
        self.assertEqual(self.summary.await_count, 2)
        prompt = self.summary.await_args.args[0]
        self.assertIn("前两轮结论", prompt)
        self.assertIn("Athree", prompt)
        self.assertNotIn("Qfive", prompt)
        self.assertEqual(result[1]["content"], "更新后的摘要")
        self.assertEqual(result[2:], recent)
        self.assertEqual(earlier[1]["content"], "前两轮结论")

    async def test_token_budget_preserves_many_small_recent_turns(self):
        recent = [item for i in range(10) for item in turn(str(i), 20)]
        result = await self.compact(turn("large", 208) + recent)
        self.assertEqual(result[2:], recent)
        self.summary.assert_awaited_once()

    async def test_preserves_latest_turn_even_above_half_the_window(self):
        latest = turn("large", 340)
        result = await self.compact(turn("old") + latest)
        self.assertEqual(result[2:], latest)
        self.assertNotIn("large", self.summary.await_args.args[0])

    async def test_single_pair_above_soft_threshold_uses_hard_limit(self):
        latest = turn("large", 410)
        self.assertEqual(await self.compact(latest), latest)
        tiny_prefix = turn("", 1) + latest
        self.assertEqual(await self.compact(tiny_prefix), tiny_prefix)
        self.summary.assert_not_awaited()

    async def test_unfit_input_latest_turn_or_summary_prompt_fails_before_call(self):
        for history, incoming in (
            ([], "x" * 900),
            (turn("large", 460), ""),
            (turn("old") + turn("large", 340), "x" * 195),
            (turn("old", 500) + turn("new"), ""),
        ):
            original = copy.deepcopy(history)
            with self.assertRaises(memory.CompactError):
                await self.compact(history, incoming=incoming)
            self.assertEqual(history, original)
        self.summary.assert_not_awaited()

    async def test_empty_invalid_oversize_and_nonshrinking_results_are_atomic(self):
        original = copy.deepcopy(self.history)
        for reply, reserve in (
            ("  ", 100),
            (None, 100),
            ("\ud800", 100),
            ("x" * 300, 300),
            ("x" * 390, 100),
        ):
            callback = AsyncMock(return_value=reply)
            with self.assertRaises(memory.CompactError):
                await self.compact(summarize=callback, reserve=reserve)
            callback.assert_awaited_once()
            self.assertEqual(self.history, original)

    async def test_failed_or_cancelled_call_leaves_original_intact(self):
        original = copy.deepcopy(self.history)
        self.summary.side_effect = RuntimeError("sensitive provider detail")
        with self.assertRaises(memory.CompactError) as error:
            await self.compact()
        self.assertNotIn("sensitive", str(error.exception))
        self.summary.assert_awaited_once()
        self.summary.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.compact()
        self.assertEqual(self.history, original)

    async def test_invalid_history_budget_and_counter_cannot_trigger_a_call(self):
        for history in (
            self.history[:-1],
            [{"role": "tool", "content": "x"}, self.history[-1]],
            [{"role": "user", "content": []}, self.history[-1]],
        ):
            with self.assertRaises(memory.CompactError):
                await self.compact(history)
        for override in (dict(limit=0), dict(reserve=1000), dict(count=lambda _: -1)):
            with self.assertRaises(memory.CompactError):
                await self.compact(**override)
        with self.assertRaises(memory.CompactError):
            await self.compact(count=lambda text: 1 // 0)
        self.summary.assert_not_awaited()

    async def test_default_estimation_and_explicit_token_counter(self):
        self.assertEqual(memory.estimate(""), 0)
        self.assertEqual(memory.estimate("abc"), 1)
        self.assertEqual(memory.estimate("汉字"), 2)
        self.assertEqual(memory.estimate("🌏"), 2)
        self.assertEqual(await self.compact(count=None), self.history)
        self.summary.assert_not_awaited()
        self.assertNotEqual(await self.compact(count=len), self.history)


if __name__ == "__main__":
    unittest.main()
