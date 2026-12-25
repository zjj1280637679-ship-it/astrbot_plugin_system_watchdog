"""Pure offline tests for the watchdog's measurement language."""

import unittest

from astrbot_plugin_system_watchdog.conditions import compile_rule


class RuleTests(unittest.TestCase):
    def test_boolean_selection_and_membership(self):
        match = compile_rule(
            "kind in ('image', 'tool') and level not in ['debug', 'info'] "
            "and (not success or repeat >= 3)"
        )
        event = dict(kind="image", level="warn", success=False)
        self.assertIs(match(event), True)
        self.assertIs(match(dict(event, level="info")), False)
        self.assertIs(match(dict(event, success=True, repeat=3)), True)
        self.assertIs(match(dict(event, kind="other")), False)

    def test_all_numeric_fields_and_arithmetic(self):
        match = compile_rule(
            "0 < (input_tokens + output_tokens) / context_limit <= 0.8 "
            "and elapsed_ms - baseline_ms >= 2 * baseline_ms "
            "and images + history_images == count and tool_chars > +500 "
            "and 0 <= age_s < 60 and hop in [-1, 0, 1]"
        )
        event = dict(
            input_tokens=750,
            output_tokens=50,
            context_limit=1000,
            elapsed_ms=300,
            baseline_ms=100,
            images=1,
            history_images=3,
            count=4,
            tool_chars=501,
            age_s=0.5,
            hop=-1,
        )
        self.assertTrue(match(event))
        for field in event:
            with self.subTest(field=field):
                self.assertFalse(match(dict(event, **{field: None})))
        self.assertFalse(match(dict(event, output_tokens=51)))
        self.assertFalse(match(dict(event, age_s=60)))

    def test_message_fields_and_exact_comparison(self):
        match = compile_rule(
            " source == '本地' and code != 'ok' and fingerprint in ('a', 'b') "
        )
        self.assertTrue(match(dict(source="本地", code="down", fingerprint="b")))
        self.assertFalse(match(dict(source="本地", code="down", fingerprint="B")))
        self.assertTrue(compile_rule("success == False")({"success": False}))

    def test_missing_readings_do_not_match_zero_or_negation(self):
        for expression in (
            "count == 0",
            "count != 1",
            "not (count > 0)",
            "count not in [1]",
        ):
            check = compile_rule(expression)
            self.assertTrue(check({"count": 0}))
            for bad in (
                None,
                False,
                "0",
                float("inf"),
                float("-inf"),
                float("nan"),
                10**100,
            ):
                self.assertFalse(check({"count": bad}))
            self.assertFalse(check({}))
        for value in (None, "", "  ", "x" * 129, 1):
            self.assertFalse(compile_rule("source != 'x'")({"source": value}))
        self.assertFalse(compile_rule("not success")({"success": 0}))
        self.assertFalse(compile_rule("not success")({}))
        self.assertFalse(compile_rule("True")(None))

    def test_numeric_faults_and_intermediate_overflow(self):
        for expression in (
            "elapsed_ms / baseline_ms > 2",
            "not (elapsed_ms / baseline_ms < 2)",
            "1 / 0 != 1",
            "count * count / count > 1",
            "1 / 1e-310 > 1",
        ):
            with self.subTest(expression=expression):
                self.assertFalse(
                    compile_rule(expression)(
                        dict(elapsed_ms=10, baseline_ms=0, count=10**8)
                    )
                )

    def test_short_circuit_is_local_to_the_evaluated_path(self):
        self.assertTrue(compile_rule("success or count > 0")({"success": True}))
        self.assertTrue(compile_rule("success or 1 / 0 < 0")({"success": True}))
        self.assertFalse(compile_rule("not (count > 1) or success")({"success": True}))
        self.assertFalse(compile_rule("4 < 2 < 1 / 0")({}))

    def test_disallowed_syntax_is_rejected_before_matching(self):
        for source in (
            "",
            "   ",
            None,
            123,
            "count",
            "'text'",
            "count +",
            "input == 'a'",
            "prompt == ''",
            "True or raw_text == 'x'",
            "kind.lower() == 'tool'",
            "source[0] == 'x'",
            "len(source) > 1",
            "count.__class__",
            "import math",
            "result = True",
            "(count := 3) > 2",
            "True if success else False",
            "lambda: True",
            "any(x for x in [count])",
            "count in {1, 2}",
            "count in [images]",
            "kind in 'alert'",
            "kind in ['alert', 2]",
            "count in [1 + 1]",
            "age_s == None",
            "kind != 0",
            "count == True",
            "success + 1 > 2",
            "count and success",
            "not count",
            "level > 'debug'",
            "source + code == 'a'",
            "code * count == 'x'",
            "count % 3 == 0",
            "count ** 2 > 0",
            "count // 3 > 1",
            "count << 3 > 1",
            "age_s < 1j",
            "source == f'{code}'",
        ):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    compile_rule(source)

    def test_static_limits(self):
        for source in (
            " " * 512 + "True",
            "not " * 20 + "success",
            "count > 1e999",
            "count == 1000000000000001",
            "source == '" + "x" * 129 + "'",
            "count in [" + ",".join(str(i) for i in range(17)) + "]",
            " or ".join(["hop>0"] * 30),
            "(" * 13 + "success" + ")" * 13,
            "(success",
            "ｃｏｕｎｔ > 1",
        ):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    compile_rule(source)

    def test_parentheses_inside_literals_do_not_count_as_syntax(self):
        label = "(" * 24
        self.assertTrue(compile_rule("code == '" + label + "'")({"code": label}))

    def test_custom_operands_are_never_called(self):
        class ForeignNumber(int):
            def __gt__(self, other):
                raise AssertionError("Unexpected comparison")

        class ForeignEvent(dict):
            def get(self, key):
                raise AssertionError("Unexpected dictionary accessor")

        match = compile_rule("count > 0")
        self.assertFalse(match({"count": ForeignNumber(1)}))
        self.assertFalse(match(ForeignEvent(count=1)))


if __name__ == "__main__":
    unittest.main()
