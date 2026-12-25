"""Run from the project root with python -I -B -S tests/test_desk.py."""

import asyncio
import copy
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


# Resolve only this build's relative imports. Never load the AstrBot adapter.
package = types.ModuleType("_desk_fixture")
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
desk = importlib.import_module("_desk_fixture.desk")
memory = importlib.import_module("_desk_fixture.memory")

LINE = "主对话压缩红线"
TOOL = {"kind": "tool", "tool_chars": 0, "success": True}
EMPTY = "kind == 'tool' and success and tool_chars == 0"


def timer(name="回看", delay=10):
    return dict(op="set", name=name, after_seconds=delay)


def pattern(name="空文本", **opts):
    return dict(op="set", name=name, condition=EMPTY, **opts)


class Clock:
    def __init__(self):
        self.now = 1_730_000_000

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeModel:
    """Script replies and optionally stop at a deterministic await point."""

    def __init__(self):
        self.window = 32768
        self.answer = ("检查结束", [])
        self.summary = "已确认前两轮情况。"
        self.asks = []
        self.summaries = []
        self.background = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    def limit(self):
        return self.window

    async def _result(self, result):
        self.background.append(desk.in_background.get())
        self.entered.set()
        await self.release.wait()
        if isinstance(result, BaseException):
            raise result
        return copy.deepcopy(result)

    async def ask(self, prompt, history):
        self.asks.append((json.loads(prompt), copy.deepcopy(history)))
        return await self._result(self.answer)

    async def summarize(self, prompt):
        self.summaries.append(prompt)
        return await self._result(self.summary)


class DeskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.clock = Clock()
        self.model = FakeModel()
        self.service = self.open()
        self.room = self.service.room("fixture-umo", "first")

    def test_archive_roundtrip_past_windows_path_limit(self):
        history = [
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
        ]
        for length in (259, 260, 261, 285):
            with self.subTest(length=length):
                base = self.root / "x" / "desk-v2" / "archives" / ("x" * 87)
                count = max(1, length + 1 - len(str(base).encode("utf-16-le")) // 2)
                root = self.root / ("x" * count)
                service = desk.Desk(root)
                room = service.room("one", "two")
                room.commit(history=history)
                # Use the actual storage paths for cleanup on legacy Windows.
                self.addCleanup(room.path.unlink, missing_ok=True)
                key = service.control(room, {"op": "archive"})["id"]
                folder = desk._storage_path(service.path / "archives", 87)
                archive = folder / (room.path.stem + "-" + key + ".json")
                self.addCleanup(archive.unlink, missing_ok=True)
                self.assertFalse(room.data["history"])
                loaded = desk.Desk(root)
                current = loaded.room("one", "two")
                loaded.control(current, {"op": "restore", "id": key})
                self.assertEqual(current.data["history"], history)
                self.assertEqual(json.loads(archive.read_bytes()), history)

    def tearDown(self):
        self.assertFalse(desk.in_background.get())
        self.assertTrue(all(self.model.background))

    def open(self):
        return desk.Desk(self.root, self.model, clock=self.clock)

    def restart(self):
        self.service = self.open()
        self.room = self.service.room("fixture-umo", "first")

    def line(self, tokens, limit=1000, *, check=True):
        event = dict(kind="request", context_limit=limit, input_tokens=tokens)
        return self.service.observe(self.room, event, check_line=check)

    def wake(self, text="检查", room=None):
        return self.service.control(room or self.room, dict(op="wake", text=text))

    async def hold_request(self):
        self.model.entered.clear()
        self.model.release.clear()
        task = asyncio.create_task(self.service.process(self.room))
        self.addAsyncCleanup(self.finish_task, task)
        await asyncio.wait_for(self.model.entered.wait(), 2)
        return task

    async def finish_task(self, task):
        self.model.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_bad_removal_does_not_drop_redline(self):
        self.line(900)
        self.assertFalse(
            self.service.control(self.room, dict(op="remove", name="无"))["removed"]
        )
        self.service.control(self.room, pattern())
        self.restart()
        self.assertIn(LINE, self.room.data["pending"]["reasons"])
        await self.service.process(self.room)
        self.assertEqual(self.room.data["wakes"], 1)

    async def test_manual_archive_only_affects_own_memory(self):
        self.wake("等待核对")
        await self.service.process(self.room)
        self.service.control(self.room, pattern())
        prior = self.room.data["history"]
        result = self.service.control(self.room, dict(op="archive"))
        self.assertEqual(result["archived"], 1)
        self.restart()
        self.assertFalse(self.room.data["history"])
        self.assertTrue(self.room.board.dump())
        self.service.control(self.room, dict(op="restore", id=result["id"]))
        self.assertEqual(self.room.data["history"], prior)
        with self.assertRaises(ValueError):
            self.service.control(self.room, dict(op="restore", id=result["id"]))

    async def test_predicate_result_visible_in_next_wake(self):
        self.model.answer = (
            "试算",
            [
                dict(op="test", condition="count > 2", event={"count": 3}),
                dict(op="test", condition="count > 2", event={"count": 1}),
            ],
        )
        self.wake()
        await self.service.process(self.room)
        reply = self.room.data["history"][-1]["content"]
        self.assertIn('"matched":true', reply)
        self.assertIn('"matched":false', reply)

    async def test_strict_crossing_reset_and_restart(self):
        for event in (
            TOOL,
            dict(kind="log", level="critical", code="unknown"),
            dict(kind="request", history_images=40),
        ):
            self.assertEqual(self.service.observe(self.room, event), [])
        self.assertEqual(self.line(9999, limit=0), [])
        self.assertEqual(self.line(990, check=False), [])
        self.assertEqual(self.line(820), [])
        self.assertIsNone(self.room.data["pending"])
        self.assertEqual(self.line(821), [LINE])
        self.assertEqual(self.line(960), [])
        self.restart()
        await self.service.process(self.room)
        self.assertEqual(self.model.asks[0][0]["唤醒"]["reasons"], [LINE])
        self.assertEqual(self.room.data["wakes"], 1)
        self.restart()
        self.assertEqual(self.line(920), [])
        self.assertEqual(self.line(30, limit=0), [])
        self.assertEqual(self.line(990), [])
        self.assertEqual(self.line(820), [])
        self.restart()
        self.assertEqual(self.line(821), [LINE])
        await self.service.process(self.room)
        self.assertEqual(self.room.data["wakes"], 2)

    async def test_missing_usage_does_not_consume_due_timer(self):
        self.service.control(self.room, timer())
        self.clock.advance(10)
        event = dict(kind="request", context_limit=1000)
        self.assertEqual(
            self.service.observe(self.room, event, check_line=True), ["回看"]
        )
        self.restart()
        self.assertEqual(self.room.data["pending"]["reasons"], ["回看"])
        self.assertFalse(self.room.data["above"])

    async def test_model_actions_auto_wake_and_remove(self):
        self.model.answer = (
            "订阅空工具返回",
            [
                {"op": "test", "event": TOOL, "condition": EMPTY},
                pattern(cooldown_seconds=5, ttl_seconds=30),
                timer(),
                {"op": "list"},
            ],
        )
        self.wake()
        await self.service.process(self.room)
        last = self.room.data["last"]
        self.assertTrue(last["actions"][0]["result"]["matched"])
        self.assertEqual(len(last["actions"][3]["result"]["rules"]), 2)
        self.restart()
        self.assertEqual(self.service.observe(self.room, dict(TOOL, tool_chars=10)), [])
        self.assertEqual(self.service.observe(self.room, TOOL), ["空文本"])
        self.model.answer = ("已复查", [{"op": "remove", "name": "空文本"}])
        await self.service.process(self.room)
        self.assertEqual(self.model.asks[1][0]["唤醒"]["reasons"], ["空文本"])
        self.assertEqual(len(self.model.asks[1][1]), 2)
        self.clock.advance(9)
        self.assertEqual(self.service.observe(self.room, TOOL), [])
        self.assertEqual([rule["name"] for rule in self.room.board.dump()], ["回看"])
        self.clock.advance(1)
        self.assertEqual(self.service.observe(self.room), ["回看"])
        self.restart()
        self.assertEqual(self.room.board.dump(), [])
        self.assertEqual(self.service.observe(self.room), [])
        self.model.answer = ("定时检查完成", [])
        await self.service.process(self.room)
        self.restart()
        await self.service.process(self.room)
        self.assertEqual(len(self.model.asks), 3)
        self.assertEqual(self.room.data["last"]["reasons"], ["回看"])

    async def test_worker_picks_up_overdue_timer_without_incoming_event(self):
        self.service.control(self.room, timer())
        self.clock.advance(30)
        self.restart()
        worker = asyncio.create_task(self.service.worker())
        self.addAsyncCleanup(self.finish_task, worker)
        await asyncio.wait_for(self.model.entered.wait(), 2)
        self.assertEqual(self.room.data["last"]["reasons"], ["回看"])
        self.assertEqual(self.room.board.dump(), [])
        self.assertEqual(len(self.model.asks), 1)
        self.assertEqual(self.service.stats["errors"], 0)

    async def test_cooldown_expiry_and_multi_reason_merge(self):
        self.service.control(self.room, pattern(ttl_seconds=12, cooldown_seconds=5))
        self.service.control(self.room, pattern("首次", once=True))
        self.assertCountEqual(self.service.observe(self.room, TOOL), ["空文本", "首次"])
        self.assertEqual(self.line(850), [LINE])
        self.assertCountEqual(
            self.room.data["pending"]["reasons"], ["空文本", "首次", LINE]
        )
        self.restart()
        await self.service.process(self.room)
        self.clock.advance(4)
        self.assertEqual(self.service.observe(self.room, TOOL), [])
        self.clock.advance(1)
        self.assertEqual(self.service.observe(self.room, TOOL), ["空文本"])
        await self.service.process(self.room)
        self.clock.advance(7)
        self.assertEqual(self.service.observe(self.room, TOOL), [])
        self.restart()
        self.assertEqual(self.room.board.dump(), [])

    async def test_no_model_keeps_local_measurements_and_unspent_timers(self):
        passive = desk.Desk(self.root, clock=self.clock)
        room = passive.room("passive")
        passive.control(room, timer())
        self.clock.advance(11)
        self.assertFalse(
            passive.observe(
                room,
                dict(kind="request", input_tokens=90, context_limit=100),
                check_line=True,
            )
        )
        self.assertEqual(room.metrics["input_tokens"], 90)
        self.assertIsNone(room.data["pending"])
        self.assertFalse(room.data["above"])
        with self.assertRaises(ValueError):
            passive.control(room, dict(op="wake", text="手动"))
        await passive.process(room)
        self.assertEqual(room.data["wakes"], 0)
        restored = self.open()
        self.assertEqual(restored.observe(restored.room("passive")), ["回看"])

    async def test_pause_discards_inflight_and_pending_results(self):
        self.service.control(self.room, pattern())
        self.model.answer = ("迟到的结果", [timer()])
        self.wake()
        task = await self.hold_request()
        self.assertTrue(self.service.observe(self.room, TOOL))
        self.service.control(self.room, {"op": "pause", "value": True})
        self.assertIsNone(self.room.data["pending"])
        self.model.release.set()
        await task
        self.assertFalse(self.room.busy)
        self.restart()
        self.assertTrue(self.room.data["paused"])
        self.assertEqual(self.room.data["history"], [])
        self.assertEqual(len(self.room.board.dump()), 1)
        self.assertEqual(self.line(900), [])
        with self.assertRaises(ValueError):
            self.wake()
        self.service.control(self.room, {"op": "pause", "value": False})
        self.assertEqual(self.line(900), [LINE])

    async def test_admin_revokes_rule_during_model_call(self):
        self.service.control(self.room, pattern())
        self.service.observe(self.room, TOOL)
        self.model.answer = ("旧订阅", [pattern(), timer()])
        task = await self.hold_request()
        self.service.control(self.room, {"op": "remove", "name": "空文本"})
        self.model.release.set()
        await task
        self.restart()
        self.assertEqual(self.room.board.dump(), [])
        self.assertIsNone(self.room.data["last"])
        self.assertIsNone(self.room.data["pending"])
        self.assertEqual(self.room.data["wakes"], 0)

    async def test_shutdown_replays_after_unrelated_commit(self):
        self.assertEqual(self.line(900), [LINE])
        task = await self.hold_request()
        self.assertEqual(self.line(50), [])
        # Load the durable state as if the process stopped during model I/O.
        snapshot = self.open().room("fixture-umo", "first")
        self.assertFalse(snapshot.data["above"])
        self.assertEqual(snapshot.data["pending"]["reasons"], [LINE])
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.room.busy)
        self.model.release.set()
        self.restart()
        await self.service.process(self.room)
        self.assertEqual(self.room.data["wakes"], 1)
        self.assertIsNone(self.room.data["pending"])
        self.assertEqual(self.room.data["failures"], 0)

    async def test_shutdown_merges_manual_inflight_with_new_trigger(self):
        self.service.control(self.room, pattern(once=True))
        self.wake("核对上一批")
        task = await self.hold_request()
        self.assertEqual(self.service.observe(self.room, TOOL), ["空文本"])
        durable = self.open().room("fixture-umo", "first").data["pending"]
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.restart()
        for pending in (durable, self.room.data["pending"]):
            self.assertEqual(pending["manual"], "核对上一批")
            self.assertCountEqual(pending["reasons"], ["管理员", "空文本"])
            self.assertEqual(pending["event"]["kind"], "tool")
        self.model.release.set()
        await self.service.process(self.room)
        self.restart()
        self.assertEqual(self.room.data["wakes"], 1)
        self.assertIsNone(self.room.data["pending"])
        self.assertEqual(self.room.board.dump(), [])

    async def check_worker_shutdown(self, mode):
        if mode == "late_summary":
            self.full_history()
        else:
            self.wake("甲")
        other = self.service.room("fixture-umo", "second")
        self.wake("乙", other)
        saved = [copy.deepcopy(room.data) for room in (self.room, other)]
        self.model.release.clear()
        original = self.model._result

        async def provider(value):
            try:
                return await original(value)
            except asyncio.CancelledError:
                # Only interfere with the first dispatch, never test cleanup.
                if len(self.model.asks) + len(self.model.summaries) != 1:
                    raise
                if mode == "error":
                    raise RuntimeError("provider interrupted") from None
                if mode == "late_reply":
                    return "迟到的回复", [timer("过时操作")]
                if mode == "late_summary":
                    return "迟到的摘要"
                raise

        fault = OSError("storage offline") if mode == "disk" else None
        with patch.object(self.model, "_result", provider):
            worker = asyncio.create_task(self.service.worker())
            self.addAsyncCleanup(self.finish_task, worker)
            await asyncio.wait_for(self.model.entered.wait(), 2)
            with patch.object(desk, "save", wraps=desk.save, side_effect=fault):
                worker.cancel()
                # A timeout must not silently issue a second cancellation.
                done, _ = await asyncio.wait({worker}, timeout=2)
        self.assertEqual(len(self.model.asks) + len(self.model.summaries), 1)
        self.assertIn(worker, done)
        if not worker.cancelled():
            worker.result()

        self.model.release.set()
        self.restart()
        for cid, before in zip(("first", "second"), saved, strict=True):
            room = self.service.room("fixture-umo", cid)
            self.assertEqual(room.data, before)
            await self.service.process(room)
            await self.service.process(room)
            self.assertEqual(room.data["wakes"], 1)
            self.assertIsNone(room.data["pending"])
        self.assertEqual(
            [p["唤醒"]["manual"] for p, _ in self.model.asks[-2:]],
            [state["pending"]["manual"] for state in saved],
        )

    async def test_worker_shutdown_with_storage_failure(self):
        await self.check_worker_shutdown("disk")

    async def test_worker_shutdown_with_provider_error(self):
        await self.check_worker_shutdown("error")

    async def test_worker_shutdown_with_late_reply(self):
        await self.check_worker_shutdown("late_reply")

    async def test_worker_shutdown_with_late_summary(self):
        await self.check_worker_shutdown("late_summary")

    async def test_worker_coalesces_concurrent_triggers_then_goes_idle(self):
        self.service.control(self.room, pattern(cooldown_seconds=0))
        self.wake("先查一次")
        self.model.release.clear()
        worker = asyncio.create_task(self.service.worker())
        self.addAsyncCleanup(self.finish_task, worker)
        await asyncio.wait_for(self.model.entered.wait(), 2)
        self.model.entered.clear()

        async def offer():
            self.clock.advance(1)
            return self.service.observe(self.room, TOOL)

        offers = await asyncio.gather(*(offer() for _ in range(40)))
        self.assertEqual(offers, [["空文本"]] * 40)
        self.assertEqual(len(self.model.asks), 1)
        self.model.release.set()
        await asyncio.wait_for(self.model.entered.wait(), 2)
        # Let any self-signalled extra iterations run. No events or time advance.
        with patch.object(
            self.service, "observe", wraps=self.service.observe
        ) as observed:
            for _ in range(16):
                await asyncio.sleep(0)
            self.assertLessEqual(observed.call_count, 1)
        self.assertFalse(worker.done())
        self.assertEqual(len(self.model.asks), 2)
        self.assertEqual(self.model.asks[1][0]["唤醒"]["event"]["count"], 40)
        self.assertEqual(self.room.data["last"]["reasons"], ["空文本"])
        self.assertIsNone(self.room.data["pending"])
        self.assertFalse(self.room.busy)
        self.assertFalse(self.service.changed.is_set())
        self.assertEqual(self.service.stats["errors"], 0)

    async def test_worker_throttles_and_resumes_at_minute_boundary(self):
        for _ in range(4):
            self.wake()
            await self.service.process(self.room)
        self.model.entered.clear()
        self.wake("第五次")
        worker = asyncio.create_task(self.service.worker())
        self.addAsyncCleanup(self.finish_task, worker)
        for offset in (0, 59):
            self.clock.advance(offset)
            self.service.changed.set()
            for _ in range(6):
                await asyncio.sleep(0)
            self.assertEqual(len(self.model.asks), 4)
            self.assertIsNotNone(self.room.data["pending"])
        self.clock.advance(1)
        self.service.changed.set()
        await asyncio.wait_for(self.model.entered.wait(), 2)
        self.assertEqual(len(self.model.asks), 5)
        self.assertEqual(self.room.data["wakes"], 5)
        self.assertIsNone(self.room.data["pending"])

    async def test_busy_room_preserves_next_event_without_duplicate_claim(self):
        self.service.control(self.room, pattern(once=True))
        self.wake("首次检查")
        task = await self.hold_request()
        self.assertFalse(desk.in_background.get())
        self.assertTrue(self.room.busy)
        self.assertEqual(self.service.observe(self.room, TOOL), ["空文本"])
        await asyncio.wait_for(self.service.process(self.room), 2)
        self.assertEqual(len(self.model.asks), 1)
        self.model.release.set()
        await task
        self.restart()
        self.assertEqual(self.room.data["pending"]["reasons"], ["空文本"])
        await self.service.process(self.room)
        self.assertEqual(self.room.data["wakes"], 2)
        self.assertEqual(len(self.model.asks), 2)
        self.assertIsNone(self.room.data["pending"])

    async def test_conversation_history_isolation_and_allowlist(self):
        other = self.service.room("fixture-umo", "second")
        external = self.service.room("other-umo", "first")
        self.wake("甲方交接", self.room)
        self.wake("乙方交接", other)
        self.wake("丙方交接", external)
        await asyncio.gather(
            *(self.service.process(r) for r in (self.room, other, external))
        )
        restricted = desk.Desk(
            self.root, self.model, allowed=["fixture-umo"], clock=self.clock
        )
        self.assertIsNone(restricted.room("other-umo", "first"))
        self.assertEqual(len(restricted.rooms), 2)
        self.restart()
        self.wake("后续工作")
        await self.service.process(self.room)
        previous = desk.encode(self.model.asks[-1][1])
        self.assertIn("甲方交接", previous)
        self.assertNotIn("乙方交接", previous)
        self.assertNotIn("丙方交接", previous)
        self.assertNotIn("fixture-umo", self.room.path.name)

    async def test_bad_model_actions_do_not_erase_note_or_valid_action(self):
        self.model.answer = (
            "只做观察",
            [
                {"op": "wake", "text": "模型不得递归唤醒"},
                pattern(condition_typo="unknown"),
                None,
                timer(),
            ],
        )
        self.wake()
        await self.service.process(self.room)
        self.restart()
        last = self.room.data["last"]
        self.assertEqual(
            [result["ok"] for result in last["actions"]], [False] * 3 + [True]
        )
        self.assertEqual(last["note"], "只做观察")
        self.assertEqual(len(self.room.board.dump()), 1)
        self.assertIn("只做观察", self.room.data["history"][-1]["content"])
        self.assertIsNone(self.room.data["pending"])
        self.assertEqual(self.room.data["failures"], 0)

    async def test_request_failure_is_bounded_then_recovers(self):
        self.model.answer = RuntimeError("synthetic-provider-secret")
        self.wake()
        await self.service.process(self.room)
        self.assertNotIn("synthetic-provider-secret", self.room.path.read_text("utf-8"))
        self.assertEqual(self.room.data["error"], "RuntimeError")
        self.assertFalse(self.room.busy)
        self.assertEqual(self.room.data["history"], [])
        self.restart()
        self.model.answer = ("", [])
        self.wake()
        await self.service.process(self.room)
        self.assertEqual(self.room.data["failures"], 2)
        self.assertEqual(self.room.data["wakes"], 0)
        self.model.answer = ("已恢复", [])
        self.wake()
        await self.service.process(self.room)
        self.assertEqual(self.room.data["wakes"], 1)
        self.assertEqual(self.room.data["error"], "")
        self.assertEqual(self.model.summaries, [])

    async def test_failed_save_rolls_back_one_shot(self):
        self.service.control(self.room, pattern(once=True))
        original = self.room.path.read_bytes()
        with patch.object(desk, "save", side_effect=OSError("offline storage fault")):
            with self.assertRaises(OSError):
                self.service.observe(self.room, TOOL)
        self.assertEqual(self.room.path.read_bytes(), original)
        self.assertIsNone(self.room.data["pending"])
        self.assertEqual(self.service.observe(self.room, TOOL), ["空文本"])
        self.assertEqual(self.service.observe(self.room, TOOL), [])

    async def test_extra_json_copies_do_not_replay_pending_work(self):
        self.wake()
        path = self.room.path
        snapshot = path.read_bytes()
        copies = [
            path.with_name(path.stem + "-copy.json"),
            path.with_name("backup.json"),
        ]
        for copy_path in copies:
            copy_path.write_bytes(snapshot)
        self.restart()
        self.assertEqual(list(self.service.rooms.values()), [self.room])
        await self.service.process(self.room)
        self.assertEqual(len(self.model.asks), 1)
        self.assertTrue(all(p.read_bytes() == snapshot for p in copies))

    async def test_unreadable_room_never_overwrites_original(self):
        self.wake()
        path = self.room.path
        path.write_bytes(b'{"history":')
        restored = self.open()
        self.assertEqual(restored.stats["unreadable"], 1)
        with self.assertRaises(ValueError):
            restored.room("fixture-umo", "first")
        self.assertEqual(path.read_bytes(), b'{"history":')

    def full_history(self):
        self.model.window = 4096
        history = []
        for marker in ("较早甲", "较早乙", "最近丙"):
            history.extend(
                [
                    {"role": "user", "content": marker + "问" * 700},
                    {"role": "assistant", "content": marker + "答" * 560},
                ]
            )
        self.room.commit(history=history)
        self.wake("当次丁")
        return copy.deepcopy(history)

    async def test_private_summary_keeps_recent_pair_separate_from_pending(self):
        before = self.full_history()
        await self.service.process(self.room)
        self.assertEqual(len(self.model.summaries), 1)
        source = self.model.summaries[0]
        self.assertIn("较早甲", source)
        self.assertIn("较早乙", source)
        self.assertNotIn("最近丙", source)
        self.assertNotIn("当次丁", source)
        prompt, prior = self.model.asks[0]
        self.assertEqual(prompt["唤醒"]["manual"], "当次丁")
        self.assertEqual(prior[1]["content"], self.model.summary)
        self.assertEqual(prior[2:], before[-2:])
        self.assertNotIn("当次丁", desk.encode(prior))
        self.restart()
        history = self.room.data["history"]
        self.assertEqual(history[:-2], prior)
        self.assertEqual(desk.encode(history).count("当次丁"), 1)
        self.assertEqual(self.room.data["summaries"], 1)
        self.assertEqual(self.room.data["wakes"], 1)

    async def test_summary_failure_skips_investigation_and_preserves_history(self):
        before = self.full_history()
        for bad in (RuntimeError("private detail"), "   ", "超" * 3500):
            self.model.summary = bad
            self.wake("当次丁")
            await self.service.process(self.room)
            self.restart()
            self.assertEqual(self.room.data["history"], before)
            self.assertEqual(self.room.data["summaries"], 0)
            self.assertEqual(self.room.data["wakes"], 0)
            self.assertEqual(self.room.data["error"], memory.CompactError.__name__)
            self.assertFalse(self.room.busy)
        self.assertEqual(self.model.asks, [])
        self.assertEqual(self.room.data["failures"], 3)
        self.model.summary = "已恢复。"
        self.wake()
        await self.service.process(self.room)
        self.assertEqual(self.room.data["summaries"], 1)

    async def test_summary_success_but_ask_failure_is_atomic(self):
        before = self.full_history()
        self.model.answer = TimeoutError("offline")
        await self.service.process(self.room)
        self.assertEqual(len(self.model.summaries), 1)
        self.assertEqual(len(self.model.asks), 1)
        self.restart()
        self.assertEqual(self.room.data["history"], before)
        self.assertEqual(self.room.data["summaries"], 0)
        self.assertEqual(self.room.data["failures"], 1)

    async def test_pause_during_summary_never_calls_ask(self):
        before = self.full_history()
        task = await self.hold_request()
        self.service.control(self.room, dict(op="pause", value=True))
        self.model.release.set()
        await task
        self.restart()
        self.assertTrue(self.room.data["paused"])
        self.assertEqual(self.room.data["history"], before)
        self.assertEqual(self.room.data["summaries"], 0)
        self.assertEqual(self.room.data["failures"], 0)
        self.assertEqual(self.model.asks, [])

    async def test_current_rules_included_in_prompt_budget(self):
        self.model.window = 2048
        for i in range(12):
            self.service.control(
                self.room,
                {
                    "op": "set",
                    "name": f"规则{i}",
                    "condition": "code == '" + "测" * 105 + "'",
                },
            )
        self.wake()
        await self.service.process(self.room)
        self.assertEqual(len(self.model.asks), 0)
        self.assertEqual(self.room.data["failures"], 1)
        self.assertEqual(len(self.room.board.dump()), 12)


if __name__ == "__main__":
    unittest.main()
