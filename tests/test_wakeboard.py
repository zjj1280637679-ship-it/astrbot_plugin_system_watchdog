"""Offline tests for one scoped board. No host, wall clock or persistence."""

import json
import unittest

from astrbot_plugin_system_watchdog.conditions import compile_rule
from astrbot_plugin_system_watchdog.wakeboard import Board, MAX_RULES, MAX_SECONDS


EMPTY = (
    "kind == 'tool' and success == true and not structured "
    "and tool_chars == 0 and images == 0 and outputs <= 1"
)
TOOL = dict(
    kind="tool", success=True, structured=False, tool_chars=0, images=0, outputs=1
)


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.b = Board()

    def install(self, name="空结果", now=100, **options):
        return self.b.apply(dict(op="set", name=name, **options), now)["rule"]

    def restored(self):
        return Board(json.loads(json.dumps(self.b.dump(), allow_nan=False)))

    def test_no_defaults_scope_and_structured_results(self):
        other = Board()
        self.assertEqual(self.b.apply({"op": "list"}, 0), {"rules": []})
        row = self.install(condition=EMPTY)
        self.assertEqual((row["expires_at"], row["cooldown_seconds"]), (604900, 300))
        self.assertFalse(row["once"])
        for change in (
            dict(structured=True, outputs=0),
            dict(images=1),
            dict(tool_chars=3),
            dict(success=False),
            dict(outputs=2),
        ):
            self.assertEqual(self.b.match(dict(TOOL, **change), 100), [])
        self.assertEqual(self.b.match(TOOL, 100), ["空结果"])
        self.assertEqual(other.match(TOOL, 100), [])
        self.assertEqual(self.b.match(dict(TOOL, outputs=0), 400), ["空结果"])

    def test_boolean_aliases_preserve_strings_and_ast_limits(self):
        test = compile_rule("success in [false, true] and code == 'true' and not false")
        self.assertTrue(test({"success": False, "code": "true"}))
        self.assertFalse(test({"success": True, "code": "True"}))
        self.assertFalse(compile_rule("not structured")({}))
        for bad in (
            "true()",
            "true or prompt == ''",
            "false.value",
            "True[0]",
            "success == TRUE",
            "success == ｔｒｕｅ",
            "structured == 0",
            "outputs == false",
            "not " * 15 + "true",
            "true" + " " * 512,
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                compile_rule(bad)

    def test_test_action_is_pure_and_allows_old_metrics(self):
        self.install(condition="true", ttl_seconds=1)
        before = self.b.dump()
        event = dict(
            source="本地",
            kind="response",
            code="ok",
            level="info",
            success=True,
            elapsed_ms=10,
            baseline_ms=4,
            count=3,
            age_s=0.5,
            fingerprint="safe",
            history_images=3,
            input_tokens=30,
            output_tokens=3,
            repeat=2,
            hop=2,
            context_limit=4096,
        )
        test = dict(
            op="test", event=event, condition="count > 2 and elapsed_ms > 2*baseline_ms"
        )
        self.assertEqual(self.b.apply(test, 101), {"matched": True})
        self.assertEqual(self.b.apply(dict(test, event={}), 101), {"matched": False})
        self.assertEqual(before, self.b.dump())
        self.assertEqual(self.b.apply({"op": "list"}, 101), {"rules": []})

    def test_bad_events_never_consume_a_wake(self):
        self.install(after_seconds=1)
        for bad in (
            [],
            {1: "text"},
            {"prompt": "secret"},
            {"success": 1},
            {"count": False},
            {"source": "x" * 129},
            {"code": "x\n"},
            {"level": " "},
            {"count": float("nan")},
            {"elapsed_ms": float("inf")},
            {"age_s": 10**16},
            {"structured": 1},
            {"outputs": 0.5},
            {"outputs": -1},
            {"outputs": True},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.b.apply(dict(op="test", condition="true", event=bad), 101)
            with self.assertRaises(ValueError):
                self.b.match(bad, 101)
        self.assertEqual(self.b.match(None, 101), ["空结果"])

    def test_timer_both_poll_and_event_are_one_shot(self):
        self.install("观察", condition="true")
        self.install("检查", after_seconds=5)
        self.install("提醒", after_seconds=10, once=True)
        b = self.restored()
        self.assertEqual(b.match(None, 104.999), [])
        self.assertEqual(b.match(None, 105), ["检查"])
        self.assertEqual(b.match(None, 105), [])
        self.assertEqual(b.match(TOOL, 200), ["观察", "提醒"])
        self.assertEqual(Board(b.dump()).match(None, 300), [])

    def test_restart_cooldown_expiry_and_once(self):
        self.install("重复", now=0, condition=EMPTY, ttl_seconds=601)
        self.install("一次", now=0, condition=EMPTY, once=True)
        self.assertEqual(self.b.match(TOOL, 0), ["重复", "一次"])
        b = self.restored()
        self.assertEqual(b.match(TOOL, 299.999), [])
        self.assertEqual(b.match(TOOL, 300), ["重复"])
        self.assertEqual(b.match(TOOL, 600), ["重复"])
        self.assertEqual(b.match(TOOL, 601), [])
        self.assertEqual(b.dump(), [])

    def test_deduplicate_reset_cancel_and_detached_snapshots(self):
        self.install(condition="true", cooldown_seconds=0)
        self.assertEqual(self.b.match({}, 100), ["空结果"])
        self.assertEqual(self.b.match({}, 100), [])
        self.assertEqual(self.b.match({}, 101), ["空结果"])
        row = self.install(after_seconds=3, now=102)
        row["name"] = "corrupt"
        self.b.dump()[0]["name"] = "corrupt"
        self.assertEqual(self.b.match({}, 104), [])
        cmd = {"op": "remove", "name": "空结果"}
        self.assertEqual(self.b.apply(cmd, 104), {"removed": True})
        self.assertEqual(self.b.apply(cmd, 104), {"removed": False})
        self.assertEqual(self.b.match(None, 105), [])

    def test_partial_restore_bad_rows_do_not_hide_valid_rules(self):
        valid = self.install(condition=EMPTY)
        due = self.install("定时", after_seconds=10)
        bad = [
            None,
            {},
            [],
            dict(valid, condition="bad()"),
            dict(valid, name=""),
            dict(valid, once=1),
            dict(valid, last_hit=float("nan")),
            dict(valid, more="x"),
            dict(valid, cooldown_seconds=False),
            dict(due, once=False),
            dict(due, due_at=-1),
        ]
        restored = Board([valid, valid, *bad, due])
        valid["name"] = "mutated"
        self.assertEqual(restored.match(TOOL, 110), ["空结果", "定时"])
        with self.assertRaises(ValueError):
            Board({})

    def test_rule_capacity_allows_replace_and_releases_expired_slots(self):
        for i in range(MAX_RULES):
            self.install(str(i), condition=EMPTY, ttl_seconds=2)
        with self.assertRaises(ValueError):
            self.install("多余", condition=EMPTY)
        self.install("0", after_seconds=4)
        self.install("新", now=102, condition="true")
        self.assertEqual(len(self.b.dump()), 2)
        self.assertEqual(self.b.match(None, 104), ["0"])

    def test_known_null_placeholders(self):
        empty = dict(
            name=None,
            condition=None,
            after_seconds=None,
            ttl_seconds=None,
            cooldown_seconds=None,
            once=None,
            event=None,
        )
        self.b.apply(dict(empty, op="set", name="计时", after_seconds=5), 100)
        self.assertEqual(
            self.b.apply(dict(empty, op="list"), 100)["rules"], self.b.dump()
        )
        test = dict(empty, op="test", condition="success == true", event=TOOL)
        self.assertEqual(self.b.apply(test, 100), {"matched": True})
        self.assertTrue(
            self.b.apply(dict(empty, op="remove", name="计时"), 100)["removed"]
        )

    def test_invalid_actions_are_atomic(self):
        self.install(condition=EMPTY)
        before = self.b.dump()
        for bad in (
            {},
            {"op": "run"},
            {"op": "list", "fake": None},
            {"op": "remove"},
            {"op": []},
            {"op": "test", "condition": "true"},
            [],
            None,
        ):
            with self.assertRaises(ValueError):
                self.b.apply(bad, 100)
        for bad in (
            {},
            dict(condition="bad()"),
            dict(condition="true", after_seconds=4),
            dict(name=" ", condition="true"),
            dict(name="n" * 33, after_seconds=3),
            dict(condition="true", once="no"),
            dict(condition="true", ttl_seconds=0),
            dict(condition="true", cooldown_seconds=-1),
            dict(after_seconds=0),
            dict(after_seconds=True),
            dict(after_seconds=1, once=False),
            dict(after_seconds=MAX_SECONDS + 1),
            dict(after_seconds=1, ttl_seconds=1),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.install(**bad)
        for bad in (True, None, float("nan"), float("inf"), -1):
            with self.assertRaises(ValueError):
                self.b.match(TOOL, bad)
        self.assertEqual(self.b.dump(), before)
