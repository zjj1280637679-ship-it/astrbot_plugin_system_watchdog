"""Offline retirement checks. Run with python -I -B -S tests/test_retirement.py."""

import asyncio
import importlib.util
import json
import unittest
from pathlib import Path


spec = importlib.util.spec_from_file_location(
    "_retirement_fixture", Path(__file__).with_name("test_desk.py")
)
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
NAME = "空文本"
OTHER = "空文本复查"
STOP = "kind == 'tool' and success and tool_chars >= 10"
OK = dict(base.TOOL, tool_chars=10)


class RetirementTests(unittest.IsolatedAsyncioTestCase):
    # Share only the temporary directory, clock and model helpers, not test methods.
    setUp = base.DeskTests.setUp
    tearDown = base.DeskTests.tearDown
    open = base.DeskTests.open
    restart = base.DeskTests.restart
    line = base.DeskTests.line
    wake = base.DeskTests.wake
    hold_request = base.DeskTests.hold_request
    finish_task = base.DeskTests.finish_task

    def control(self, action):
        return self.service.control(self.room, action)

    def observe(self, event=None):
        return self.service.observe(self.room, event)

    def names(self):
        return {row["name"] for row in self.room.board.dump()}

    def remove(self, name=NAME):
        return self.control(dict(op="remove", name=name))

    def queued(self):
        return (self.room.data["pending"] or {}).get("reasons", [])

    def trigger(self, timed):
        if timed:
            self.control(base.timer(NAME, 2))
            self.clock.advance(2)
            self.assertEqual(self.observe(), [NAME])
        else:
            self.control(base.pattern(NAME, once=True))
            self.assertEqual(self.observe(base.TOOL), [NAME])
        self.assertNotIn(NAME, self.names())

    async def test_threshold_inclusive_and_stop_beats_wake(self):
        self.control(base.timer("旁路", 90))
        self.control(
            dict(op="set", name=NAME, condition="tool_chars >= 10", stop_when=STOP)
        )
        self.assertEqual(self.observe(dict(OK, tool_chars=9)), [])
        self.assertIn(NAME, self.names())
        self.assertEqual(self.observe(OK), [])
        self.restart()
        await self.service.process(self.room)
        self.assertEqual(self.names(), {"旁路"})
        self.assertEqual(self.model.asks, [])
        self.assertEqual(self.model.summaries, [])

    async def test_paused_recovery_ignored_then_cooldown_does_not_block_exit(self):
        self.control(base.pattern(stop_when=STOP, cooldown_seconds=120))
        self.assertEqual(self.observe(base.TOOL), [NAME])
        await self.service.process(self.room)
        self.control(dict(op="pause", value=True))
        self.clock.advance(1)
        self.observe(OK)
        self.restart()
        self.assertIn(NAME, self.names())
        self.control(dict(op="pause", value=False))
        self.assertEqual(self.observe(base.TOOL), [])
        self.assertEqual(self.observe(OK), [])
        self.restart()
        self.assertNotIn(NAME, self.names())
        await self.service.process(self.room)
        self.assertEqual(len(self.model.asks), 1)

    async def test_invalid_exit_or_timer_rejected_without_overwrite(self):
        self.control(base.pattern(stop_when=STOP))
        original = self.room.board.dump()
        invalid = [
            base.pattern(stop_when=s) for s in ("unknown_field", "count", "f()", 42)
        ]
        invalid.append(dict(base.timer(NAME), stop_when=STOP))
        for action in invalid:
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.control(action)
        self.restart()
        self.assertEqual(self.room.board.dump(), original)

    async def test_admin_cancels_consumed_one_shot_or_timer_after_reload(self):
        for timed in (False, True):
            with self.subTest(timed=timed):
                self.trigger(timed)
                self.restart()
                self.assertEqual(self.queued(), [NAME])
                self.remove()
                self.restart()
                await self.service.process(self.room)
                self.assertIsNone(self.room.data["pending"])
                self.assertEqual(self.model.asks, [])

    async def test_admin_cancels_inflight_one_shot_or_timer(self):
        self.model.answer = ("迟到", [base.pattern()])
        for timed in (False, True):
            with self.subTest(timed=timed):
                self.trigger(timed)
                task = await self.hold_request()
                self.remove()
                self.model.release.set()
                await task
                self.restart()
                self.assertNotIn(NAME, self.names())
                self.assertIsNone(self.room.data["pending"])
                self.assertEqual(self.room.data["wakes"], 0)

    async def test_stop_removes_queued_cause_but_not_other_or_manual(self):
        self.control(base.pattern(stop_when=STOP))
        self.control(base.pattern(OTHER))
        self.observe(base.TOOL)
        self.wake("核对收货")
        self.observe(OK)
        self.restart()
        self.assertCountEqual(self.queued(), [OTHER, "管理员"])
        self.assertEqual(self.room.data["pending"]["manual"], "核对收货")
        self.assertEqual(self.names(), {OTHER})

    async def test_terminal_signal_cannot_be_undone_by_inflight_reply(self):
        self.control(base.pattern(stop_when=STOP))
        self.observe(base.TOOL)
        self.model.answer = ("旧建议", [base.pattern()])
        task = await self.hold_request()
        self.observe(OK)
        self.model.release.set()
        await task
        self.restart()
        self.assertNotIn(NAME, self.names())
        self.assertEqual(self.queued(), [])

    async def test_expired_trigger_no_replay_or_late_reinstatement(self):
        self.model.answer = ("旧建议", [base.pattern()])
        for started in (False, True):
            with self.subTest(started=started):
                self.control(base.pattern(ttl_seconds=3))
                self.observe(base.TOOL)
                task = await self.hold_request() if started else None
                self.clock.advance(3)
                self.observe()
                if task:
                    self.model.release.set()
                    await task
                self.restart()
                await self.service.process(self.room)
                self.assertNotIn(NAME, self.names())
                self.assertEqual(self.queued(), [])
                self.assertEqual(len(self.model.asks), int(started))

    async def test_model_remove_filters_next_pending_by_exact_name(self):
        self.control(base.pattern())
        self.control(base.pattern(OTHER))
        self.wake("只结束空文本")
        self.model.answer = ("已处理", [dict(op="remove", name=NAME)])
        task = await self.hold_request()
        self.observe(base.TOOL)
        self.line(930)
        self.model.release.set()
        await task
        self.restart()
        self.assertEqual(self.names(), {OTHER})
        self.assertCountEqual(self.queued(), [OTHER, base.LINE])
        self.assertEqual(self.room.data["wakes"], 1)

    async def test_trimmed_name_removal_spares_similar_name_and_builtin_wakes(self):
        self.control(base.pattern())
        self.control(base.pattern(OTHER))
        self.observe(base.TOOL)
        self.line(840)
        self.wake("单独检查")
        self.remove("  空文本  ")
        self.remove(NAME)
        self.restart()
        self.assertEqual(self.names(), {OTHER})
        self.assertCountEqual(self.queued(), [OTHER, base.LINE, "管理员"])
        for name in (base.LINE, "管理员"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.control(base.timer(name))

    async def test_once_can_still_stop_while_queued_across_restart(self):
        self.control(base.pattern(once=True, stop_when=STOP))
        self.observe(base.TOOL)
        self.restart()
        self.assertEqual(self.queued(), [NAME])
        self.observe(OK)
        self.restart()
        await self.service.process(self.room)
        self.assertEqual(self.model.asks, [])
        self.assertEqual(self.queued(), [])

    async def test_once_can_still_stop_in_flight(self):
        self.control(base.pattern(once=True, stop_when=STOP))
        self.observe(base.TOOL)
        self.model.answer = ("旧建议", [base.pattern()])
        task = await self.hold_request()
        self.observe(OK)
        self.model.release.set()
        await task
        self.restart()
        self.assertEqual(self.names(), set())
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.room.data["wakes"], 0)

    async def test_unrelated_exit_never_repeats_inflight_or_restores_changed_rule(self):
        self.control(
            dict(op="set", name=NAME, condition="tool_chars > 100", stop_when=STOP)
        )
        self.control(base.pattern(OTHER))
        self.assertEqual(self.observe(base.TOOL), [OTHER])
        self.model.answer = ("保留本项", [base.pattern(), base.timer("后续")])
        task = await self.hold_request()
        self.observe(OK)
        saved = self.open().room("fixture-umo", "first")
        self.assertEqual(saved.data["pending"]["reasons"], [OTHER])
        self.assertEqual([r["name"] for r in saved.board.dump()], [OTHER])
        self.model.release.set()
        await task
        self.restart()
        await self.service.process(self.room)
        self.assertEqual(len(self.model.asks), 1)
        self.assertEqual(self.names(), {OTHER, "后续"})
        self.assertEqual(
            [r["ok"] for r in self.room.data["last"]["actions"]], [False, True]
        )

    async def test_burst_preserves_builtin_wakes_and_only_kept_metadata(self):
        self.wake("检查")
        self.line(900)
        for n in range(27):
            self.control(base.pattern(str(n), once=True, stop_when=STOP))
            self.observe(base.TOOL)
        self.restart()
        kept = [str(n) for n in range(3, 27)]
        self.assertCountEqual(self.queued(), ["管理员", base.LINE] + kept)
        for key in ("deadlines", "stop_checks"):
            self.assertCountEqual(self.room.data["pending"][key], kept)
        self.observe(OK)
        self.assertCountEqual(self.queued(), ["管理员", base.LINE])

    async def test_model_cannot_turn_business_totals_into_event_counters(self):
        self.control(base.pattern())
        original = self.room.board.dump()
        self.model.answer = (
            "检查",
            [
                base.pattern(stop_when="kind == 'done' and count == 36"),
                base.pattern(stop_when="age_s >= 36"),
            ],
        )
        self.wake("等待最后一张回单")
        await self.service.process(self.room)
        self.assertEqual(
            [r["ok"] for r in self.room.data["last"]["actions"]], [False, False]
        )
        for _ in range(36):
            self.observe({"kind": "done"})
        self.restart()
        self.assertEqual(self.room.board.dump(), original)
        self.assertEqual(self.observe(base.TOOL), [NAME])

    async def test_explicit_admin_counter_and_automatic_single_event_remain_supported(
        self,
    ):
        self.control(base.pattern(stop_when="kind == 'done' and count == 2"))
        self.model.answer = ("设置", [base.pattern(OTHER, stop_when=STOP)])
        self.wake()
        await self.service.process(self.room)
        self.assertTrue(self.room.data["last"]["actions"][0]["ok"])
        self.observe({"kind": "done"})
        self.assertEqual(self.names(), {NAME, OTHER})
        self.observe({"kind": "done"})
        self.assertEqual(self.names(), {OTHER})
        self.observe(OK)
        self.assertEqual(self.names(), set())

    async def test_resume_is_idempotent_before_and_during_dispatch(self):
        self.trigger(True)
        self.control(dict(op="pause", value=False))
        self.assertEqual(self.queued(), [NAME])
        task = await self.hold_request()
        self.control(dict(op="pause", value=False))
        self.model.release.set()
        await task
        self.restart()
        self.assertEqual(self.room.data["wakes"], 1)

    async def test_replay_old_manual_cannot_reset_a_revoked_rule(self):
        self.control(base.timer(NAME, 30))
        self.wake("改为十秒")
        self.model.answer = ("收到", [base.timer(NAME), base.timer(OTHER)])
        task = await self.hold_request()
        self.remove()
        snap = self.open().room("fixture-umo", "first")
        self.assertIn(NAME, snap.data["pending"]["blocked"])
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.model.release.set()
        self.restart()
        await self.service.process(self.room)
        self.assertEqual(self.names(), {OTHER})
        self.assertNotIn("blocked", self.model.asks[-1][0]["唤醒"])
        self.wake("重新登记")
        await self.service.process(self.room)
        self.assertEqual(self.names(), {NAME, OTHER})

    async def test_merged_task_replays_only_the_valid_sample(self):
        self.control(base.pattern(stop_when=STOP))
        self.line(840)
        self.observe(base.TOOL)
        self.observe(OK)
        self.restart()
        await self.service.process(self.room)
        seen = self.model.asks[0][0]["唤醒"]
        self.assertEqual(seen["reasons"], [base.LINE])
        self.assertEqual(seen["event"]["input_tokens"], 840)
        self.assertNotIn("samples", seen)

    async def test_pending_manual_cannot_be_silently_overwritten(self):
        self.assertTrue(self.wake("甲")["queued"])
        self.assertFalse(self.wake("乙")["queued"])
        task = await self.hold_request()
        self.assertFalse(self.wake("丙")["queued"])
        self.model.release.set()
        await task
        self.assertEqual(self.model.asks[0][0]["唤醒"]["manual"], "甲")
        self.assertTrue(self.wake("丁")["queued"])

    async def test_aggregate_stop_check_uses_the_parsed_expression(self):
        self.model.answer = (
            "检查",
            [
                base.pattern(stop_when="#备注\rcount > 1"),
                base.pattern(stop_when="#备注\rage_s > 1"),
                base.pattern(stop_when="code == 'count'"),
            ],
        )
        self.wake()
        await self.service.process(self.room)
        self.assertEqual(
            [op["ok"] for op in self.room.data["last"]["actions"]], [False, False, True]
        )

    async def test_newer_manual_survives_older_model_write_or_noop(self):
        for mode in ("missing", "remove", "replace"):
            with self.subTest(mode=mode):
                self.remove()
                if mode != "missing":
                    self.control(base.timer(NAME, 60))
                self.control(base.timer(OTHER, 1))
                self.clock.advance(1)
                self.assertEqual(self.observe(), [OTHER])
                old = (
                    base.timer(NAME, 5)
                    if mode == "replace"
                    else dict(op="remove", name=NAME)
                )
                self.model.answer = ("自动", [old])
                task = await self.hold_request()
                self.assertTrue(self.wake("改成42秒")["queued"])
                self.model.release.set()
                await task
                self.restart()
                self.model.answer = ("手动", [base.timer(NAME, 42)])
                await self.service.process(self.room)
                self.assertEqual(
                    self.room.board.dump(),
                    [dict(name=NAME, once=True, due_at=self.clock() + 42)],
                )

    async def test_direct_revocation_after_queued_manual_still_wins(self):
        self.control(base.timer(NAME, 60))
        self.control(base.timer(OTHER, 1))
        self.clock.advance(1)
        self.observe()
        self.model.answer = ("自动", [base.timer(NAME, 5)])
        task = await self.hold_request()
        self.wake("改成42秒")
        self.remove()
        self.model.release.set()
        await task
        self.restart()
        self.model.answer = ("手动", [base.timer(NAME, 42)])
        await self.service.process(self.room)
        self.assertEqual(self.names(), set())

    async def test_redline_sample_survives_due_timer_and_restart(self):
        self.control(base.timer(OTHER, 1))
        self.line(901)
        self.restart()
        self.clock.advance(1)
        self.observe()
        await self.service.process(self.room)
        job = self.model.asks[0][0]["唤醒"]
        self.assertEqual(job["event"]["input_tokens"], 901)
        self.assertCountEqual(job["reasons"], [base.LINE, OTHER])

    async def test_persistent_rooms_do_not_lock_out_administrators(self):
        for n in range(256):
            row = self.service.room("synthetic", str(n))
            self.service.control(row, base.timer(OTHER, 60))
        another = self.service.room("synthetic", "257")
        self.assertIsNotNone(another)
        self.assertEqual(len(self.service.room("synthetic", "0").board.dump()), 1)

    async def test_active_observer_survives_idle_cache_pressure_and_registers_once(
        self,
    ):
        for n in range(256):
            record = self.service.room("persisted", n + 1)
            self.service.control(record, base.timer("将来", 1000))
        held = self.service.room("active", "A")
        other = self.service.room("active", "B")
        self.service.observe(
            other, dict(kind="response", success=True, elapsed_ms=2200)
        )
        for n in range(300):
            self.service.room("distinct", n + 1)
        self.assertEqual(len(self.service._recent), 256)
        self.assertIs(self.service.room("active", "A"), held)
        self.assertEqual(
            self.service.observe(
                held,
                dict(kind="request", input_tokens=900, context_limit=1000),
                check_line=True,
            ),
            [base.LINE],
        )
        worker = asyncio.create_task(self.service.worker())
        try:
            for _ in range(20):
                await asyncio.sleep(0)
                if held.data["wakes"]:
                    break
            self.assertEqual(held.data["wakes"], 1)
            self.assertIsNone(held.data["pending"])
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(list(self.service.room("active", "B").response_times), [2200])
        self.restart()
        self.assertEqual(self.service.room("active", "A").data["wakes"], 1)

    async def test_incomplete_wake_records_never_enter_worker(self):
        self.wake()
        path = self.room.path
        saved = self.room.data
        for patch in (
            {"reasons": None},
            {"stop_checks": 0},
            {"deadlines": []},
            {"samples": {"管理员": 2}},
            {"at": "invalid"},
        ):
            raw = json.dumps(dict(saved, pending=dict(saved["pending"], **patch)))
            path.write_text(raw, encoding="utf8")
            desk = self.open()
            self.assertEqual(desk.stats["unreadable"], 1)
            with self.assertRaises(ValueError):
                desk.room("fixture-umo", "first")
            self.assertEqual(path.read_text("utf8"), raw)


if __name__ == "__main__":
    unittest.main()
