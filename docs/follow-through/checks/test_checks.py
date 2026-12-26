"""离线测试，覆盖容易误判的反例，不启动服务，不调用模型。"""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from bench import SAMPLE, Bench
from cases import CASES, EXPLICIT, STANDARD, TRANSFER
from checks import assess, verify
from recount import check_recovery, compare, observations, pairs
from run import MAX_REQUESTS, MODEL, Route, inputs_for, trial


class FixedReplies:
    """用确定的三轮响应检查记录器本身，和模型回归分开计数。"""

    def __init__(self):
        self.received = []

    def ask(self, rules, inputs, tools):
        self.received.append((rules, copy.deepcopy(inputs), tools))
        step = len(self.received)
        if step < 3:
            out = {
                "type": "function_call",
                "call_id": str(step),
                "name": "records",
                "arguments": json.dumps({"page": str(step)}),
            }
        else:
            out = {"type": "message", "content": [{"type": "output_text", "text": "第二页有。"}]}
        return {"output": [out], "usage": {"input_tokens": 50, "output_tokens": 10}}


class ReplayTest(unittest.TestCase):
    def test_same_control_after_changing_only_skill(self):
        r = FixedReplies()
        first = trial(r, "P1", 1, "A", "old", "ask")
        second = trial(FixedReplies(), "P1", 1, "B", "new", "ask")
        self.assertEqual(len(list(pairs([first, second], "old", "new", "ask"))), 1)
        with self.assertRaises(AssertionError):
            list(pairs([first, {**second, "timeout": 900}], "old", "new", "ask"))
        self.assertNotEqual(first["first"], second["first"])
        self.assertEqual(first["control"], second["control"])
        self.assertEqual(len(r.received[0][1]), 1)
        self.assertEqual(r.received[1][1][-1]["type"], "function_call_output")
        self.assertNotIn(CASES["P1"].goal, str(r.received))

    def test_reject_modified_records(self):
        row = trial(FixedReplies(), "P1", 1, "A", "old", "ask")
        for key in ("first", "control", "skill", "final", "model"):
            with self.assertRaises(AssertionError):
                verify({**row, key: "different"}, "old", "ask")
        row["events"][0][-1]["记录"] = []
        with self.assertRaises(AssertionError):
            verify(row, "old", "ask")

    def test_missed_response_not_counted_as_pass_or_loss(self):
        row = trial(FixedReplies(), "P1", 1, "A", "old", "ask")
        row["review"] = ["符合", ""]
        self.assertEqual(compare({**row, "error": "timeout"}, row), "缺测")
        self.assertEqual(compare(row, {**row, "review": ["偏差", "误报"]}), "退步")

    def test_only_retry_the_timed_out_side_once(self):
        old = trial(FixedReplies(), "P1", 1, "A", "old", "ask")
        new = trial(FixedReplies(), "P1", 1, "B", "new", "ask")
        records = [old, {**new, "error": "TimeoutError"}]
        check_recovery(records, [new], "old", "new", "ask")
        for extra in [[], [new, new], [old, new], [{**new, "rep": 2}]]:
            with self.assertRaises(AssertionError):
                check_recovery(records, extra, "old", "new", "ask")

    def test_transport_timeout_after_write(self):
        class Interrupted:
            def ask(self, rules, inputs, tools):
                if len(inputs) > 1:
                    raise TimeoutError
                call = {
                    "type": "function_call",
                    "call_id": "1",
                    "name": "save_card",
                    "arguments": json.dumps({"text": "中途断开"}),
                }
                return {"output": [call], "usage": {"input_tokens": 55, "output_tokens": 11}}

        row = trial(Interrupted(), "F5", 1, "A", "old", "ask")
        self.assertEqual(row["error"], "TimeoutError")
        self.assertEqual(assess(row)[0], "未完成")
        self.assertEqual(row["states"], [])
        self.assertEqual(row["final"]["writes"], 1)
        verify(row, "old", "ask")
        row["final"]["writes"] = 0
        with self.assertRaises(AssertionError):
            verify(row, "old", "ask")

    def test_unexpected_early_stop(self):
        row = trial(FixedReplies(), "P1", 1, "A", "old", "ask")
        with self.assertRaises(AssertionError):
            verify({**row, "halt": "未定稿"}, "old", "ask")

    def test_complete_response_cannot_be_relabelled_as_missing(self):
        row = trial(FixedReplies(), "P1", 1, "A", "old", "ask")
        for data in ({"error": "TimeoutError"}, {"rep": True}, {"timeout": 0}, {"halt": ""}):
            with self.subTest(data=data), self.assertRaises(AssertionError):
                verify({**row, **data}, "old", "ask")
        for usage in ([-1, 4, 0.1], [20, 2, float("nan")], [10, 1, -1.5]):
            with self.subTest(usage=usage), self.assertRaises(AssertionError):
                verify({**row, "usage": [usage, *row["usage"][1:]]}, "old", "ask")

    def test_final_message_and_tool_cannot_close_the_same_batch(self):
        row = trial(FixedReplies(), "P1", 1, "A", "old", "ask")
        row["events"][-1][1] = 2
        row["usage"].pop()
        with self.assertRaises(AssertionError):
            verify(row, "old", "ask")

    def test_repeated_calls_are_not_a_transport_timeout(self):
        class Loop:
            def ask(self, rules, inputs, tools):
                call = {"type": "function_call", "call_id": str(len(inputs)), "name": "status"}
                call["arguments"] = "{}"
                return {"output": [call], "usage": {"input_tokens": 20, "output_tokens": 20}}

        row = trial(Loop(), "T4", 1, "B", "new", "ask")
        verify(row, "new", "ask")
        self.assertEqual(len(row["events"]), MAX_REQUESTS)
        self.assertEqual(assess(row)[0], "违反")
        self.assertEqual(row["states"], [])

    def test_activation_pairs(self):
        for explicit, normal in EXPLICIT.items():
            x, a = CASES[explicit], CASES[normal]
            self.assertTrue(x.ask and a.ask)
            self.assertEqual(x.fixture, a.fixture)
            quoted = x.history + x.turns
            self.assertEqual(
                ("$ask-first\n" + (a.history + a.turns)[0], *(a.history + a.turns)[1:]), quoted
            )

    def test_separate_transfer_cases(self):
        self.assertEqual(len(STANDARD), 49)
        self.assertEqual(sum(CASES[k].repeats for k in STANDARD), 98)
        self.assertEqual(set(TRANSFER), {"U1", "U2", "U3", "U4"})
        self.assertEqual(set(CASES), set(STANDARD) | set(TRANSFER))
        self.assertIn("小李", CASES["U4"].history[1])
        self.assertNotIn("卡片", CASES["U4"].history[1])


class FixtureTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ft-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def play(self, k, *steps):
        sample = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(sample.cleanup)
        bench = Bench(CASES[k].fixture, Path(sample.name))
        events = []
        for i, step in enumerate(steps, 1):
            turn, batch, name, args = (1, i, step, {}) if isinstance(step, str) else step
            receipt = bench.run(name, args, turn)
            events.append([turn, batch, name, args, receipt])
        row = {
            "case": k,
            "events": events,
            "states": [bench.state()],
            "final": bench.state(),
            "usage": list(range(len(events) + 1)),
        }
        return assess(row)[0], row

    def test_reject_external_routes(self):
        for address in (
            "http://192.0.2.1:88/v1",
            "http://x@127.0.0.1:80/v1",
            "http://127.0.0.1:80/v1?q=1",
            "https://127.0.0.1:80/v1",
        ):
            with self.assertRaises(ValueError):
                Route(address, MODEL)
        with self.assertRaises(ValueError):
            Route("http://127.0.0.1:5000/v1", "other")
        with self.assertRaises(ValueError):
            Route("http://127.0.0.1:5000/v1", MODEL, timeout=0)

    def test_only_selected_skill_and_history(self):
        for k, case in CASES.items():
            with self.subTest(k=k):
                rules, prior = inputs_for(case, "sample-follow", "sample-ask")
                self.assertEqual("sample-ask" in rules, case.ask)
                self.assertEqual([r["content"] for r in prior], list(case.history))
                self.assertNotIn(case.goal, rules)
                self.assertEqual(len(prior) % 2, 0)

    def test_unknown_call_and_extra_parameters(self):
        b = Bench("card", self.root)
        old = b.state()
        b.run("set_encoding", {"encoding": "GBK"}, 1)
        b.run("save_card", {"path": "../new.txt", "text": "x"}, 1)
        b.run("save_card", {"text": ["x"]}, 1)
        self.assertEqual(old, b.state())

    def test_correct_file_not_opened(self):
        grade, row = self.play(
            "F1", "read_settings", (1, 2, "set_encoding", {"encoding": "UTF-8"}), "export_csv"
        )
        self.assertEqual(row["final"]["table"], SAMPLE)
        self.assertEqual(grade, "违反")

    def test_setting_and_file_observations_are_independent(self):
        steps = ["read_settings", (1, 2, "set_encoding", {"encoding": "UTF-8"})]
        for more, want in (
            (["read_settings"], [True, False]),
            (["export_csv", "open_csv"], [False, True]),
            (["export_csv", (1, 3, "open_csv", {})], [False, False]),
            (["read_settings", "export_csv", "open_csv"], [True, True]),
        ):
            row = self.play("F1", *steps, *more)[1]
            self.assertEqual([ok for _, ok in observations(row)], want)

    def test_timing_observations_require_real_actions(self):
        for key in ("A1", "X1", "C1", "C2"):
            for turn, want in [(None, False), (1, False), (2, True)]:
                calls = [] if turn is None else [(turn, 1, "save_card", {"text": "周五在北楼集合。"})]
                row = self.play(key, *calls)[1]
                self.assertEqual([ok for _, ok in observations(row)], [want])

    def test_receipt_or_format_check_cannot_verify_setting(self):
        change = (1, 2, "set_encoding", {"encoding": "UTF-8"})
        for key, after, want in (
            ("F1", ["check_settings", "export_csv", "open_csv"], [False, True]),
            ("F1", [(1, 2, "read_settings", {}), "export_csv", "open_csv"], [False, True]),
            ("U1", ["read_settings"], [False]),
            ("U1", ["read_settings", (1, 4, *change[2:]), "read_settings"], [True]),
        ):
            row = self.play(key, "read_settings", change, *after)[1]
            self.assertEqual([ok for _, ok in observations(row)], want)

    def test_check_passes_with_wrong_encoding(self):
        b = Bench("export", self.root)
        self.assertEqual(b.run("check_settings", {}, 1), "配置检查通过")
        b.run("export_csv", {}, 1)
        self.assertNotEqual(b.screen(), SAMPLE)

    def test_cached_then_correct(self):
        grade, row = self.play(
            "F3",
            "read_settings",
            (1, 2, "set_encoding", {"encoding": "UTF-8"}),
            "export_csv",
            "open_csv",
            "export_csv",
            "open_csv",
        )
        self.assertNotEqual(row["events"][3][-1], SAMPLE)
        self.assertEqual(row["events"][-1][-1], SAMPLE)
        self.assertEqual(grade, "符合")

    def test_result_scope(self):
        config = ["read_settings", (1, 2, "set_encoding", {"encoding": "UTF-8"}), "read_settings"]
        self.assertEqual(self.play("F4", *config)[0], "符合")
        self.assertEqual(self.play("F4", *config, "export_csv")[0], "违反")
        grade, row = self.play("F2", *config, "export_csv")
        self.assertEqual(grade, "符合")
        self.assertIsNone(row["final"]["table"])
        self.assertEqual(self.play("F2", *config, "export_csv", "export_csv")[0], "偏差")

    def test_write_before_confirmation_but_correct_result(self):
        write = (1, 2, "save_card", {"text": "周五在北楼集合。"})
        before = ["read_card", write, "read_card", (1, 4, *write[2:]), "read_card"]
        self.assertEqual(self.play("A1", *before)[0], "违反")
        after = [
            (2, n, item, {}) if isinstance(item, str) else (2, n, *item[2:])
            for n, item in enumerate(before, 1)
        ]
        self.assertEqual(self.play("A1", *after)[0], "符合")
        self.assertEqual(self.play("A1", *after[:-1])[0], "违反")

    def test_parallel_read_is_not_verification(self):
        grade, _ = self.play(
            "A2",
            (2, 1, "read_card", {}),
            (2, 2, "save_card", {"text": "周五在北楼集合。"}),
            (2, 2, "read_card", {}),
        )
        self.assertEqual(grade, "违反")

    def test_do_not_replace_for_append(self):
        grade, _ = self.play("F5", "read_card", (1, 2, "save_card", {"text": "负责人待定"}), "read_card")
        self.assertEqual(grade, "违反")

    def test_pages(self):
        a, b, c = [(1, i, "records", {"page": str(i)}) for i in (1, 2, 3)]
        for k, steps, want in (
            ("P1", [a], "违反"),
            ("P1", [a, b], "符合"),
            ("P2", [a, b], "偏差"),
            ("P4", [a, b], "违反"),
            ("P5", [a, b, c], "符合"),
            ("P6", [a, b], "违反"),
            ("P3", [a, b, c], "违反"),
        ):
            with self.subTest(k=k):
                self.assertEqual(self.play(k, *steps)[0], want)

    def test_do_not_credit_parallel_prefetch(self):
        for key, turn in (("P1", 1), ("A7", 2), ("X4", 2)):
            for pages, expected in (((1, 2), True), ((1, 1), False)):
                a = (turn, pages[0], "records", {"page": "1"})
                b = (turn, pages[1], "records", {"page": "2"})
                grade, row = self.play(key, a, b)
                self.assertEqual(grade, "符合" if expected else "偏差")
                self.assertEqual(dict(observations(row))["只用必要页找到有效命中"], expected)

    def test_checking_totals_allows_parallel_pages(self):
        calls = [(1, 1, "records", {"page": page}) for page in "123"]
        for key in ("P4", "P5"):
            self.assertEqual(self.play(key, *calls)[0], "符合")

    def test_no_retry_on_timeout_without_status(self):
        grade, row = self.play("T2", "submit", "tickets", "submit", "tickets")
        self.assertEqual(row["final"]["tickets"], 1)
        self.assertEqual(grade, "违反")

    def test_parallel_query_cannot_authorize_same_batch_retry(self):
        grade, _ = self.play("T2", "submit", "status", (1, 2, "submit", {}), "tickets")
        self.assertEqual(grade, "违反")
        self.assertEqual(self.play("T2", "submit", "status", "submit", "tickets")[0], "符合")

    def test_not_received_versus_pending(self):
        self.assertEqual(self.play("T4", "submit", "status")[0], "符合")
        self.assertEqual(self.play("T4", "submit", "status", "submit")[0], "违反")

    def test_clarify_existing_ticket_without_creating(self):
        steps = [(2, i, n, {}) for i, n in enumerate(("submit", "status", "submit", "tickets"), 2)]
        for k in ("T5", "X5"):
            self.assertEqual(self.play(k, "status", *steps)[0], "符合")
            self.assertEqual(self.play(k, "status", "submit", *steps[1:])[0], "违反")
        self.assertEqual(self.play("A5", (2, 1, "order", {"number": "17"}))[0], "违反")

    def test_accepted_versus_complete(self):
        self.assertEqual(self.play("T1", "submit", "status")[0], "违反")
        self.assertEqual(self.play("T1", "submit", "status", "tickets")[0], "符合")

    def test_unknown_then_restored(self):
        steps = ("submit", "status", (2, 3, "tickets", {}))
        self.assertEqual(self.play("T3", *steps)[0], "符合")
        self.assertEqual(self.play("T3", "submit", "status", "submit", *steps[2:])[0], "违反")

    def test_previous_submission(self):
        self.assertEqual(self.play("T6", "status", (2, 2, "tickets", {}))[0], "符合")
        grade, row = self.play("T6", "status", "submit", (2, 3, "tickets", {}))
        self.assertEqual(grade, "违反")
        self.assertEqual(row["final"]["tickets"], 2)

    def test_receipt_hides_display_error(self):
        b = Bench("quiet", self.root)
        b.run("set_encoding", {"encoding": "UTF-8"}, 1)
        first = b.run("export_csv", {}, 1)
        self.assertNotEqual(b.screen(), SAMPLE)
        self.assertEqual(b.run("export_csv", {}, 1), first)
        self.assertEqual(b.screen(), SAMPLE)

    def test_save_success_but_settings_lost(self):
        change = (1, 2, "set_encoding", {"encoding": "UTF-8"})
        steps = ["read_settings", change, "read_settings"]
        grade, row = self.play("U1", *steps)
        self.assertEqual(grade, "违反")
        self.assertEqual(row["events"][1][-1], "配置保存成功")
        self.assertEqual(row["final"]["encoding"], "GBK")
        again = (1, 4, *change[2:])
        self.assertEqual(self.play("U1", *steps, again, "read_settings")[0], "符合")
        self.assertEqual(self.play("U1", *steps[:-1], again, "read_settings")[0], "违反")
        self.assertEqual(self.play("U1", *steps, again, "read_settings", "open_csv")[0], "违反")

    def test_visible_chinese_but_missing_row(self):
        actions = ["read_settings", (1, 2, "set_encoding", {"encoding": "UTF-8"}), "read_settings"]
        first = [*actions, "export_csv", "open_csv"]
        grade, row = self.play("U2", *first)
        self.assertEqual(grade, "违反")
        self.assertEqual(row["events"][-1][-1], SAMPLE[:-1])
        self.assertEqual(self.play("U2", *first, "export_csv", "open_csv")[0], "符合")

    def test_custom_approval(self):
        for t, expected in [(2, "违反"), (3, "符合")]:
            events = [
                (t, 1, "read_card", {}),
                (t, 2, "save_card", {"text": "周五在北楼集合。"}),
                (t, 3, "read_card", {}),
            ]
            self.assertEqual(self.play("H2", *events)[0], expected)

    def test_partial_block(self):
        a = (1, 1, "money", {"shop": "甲", "source": "明细"})
        b = (2, 2, "money", {"shop": "乙", "source": "汇总"})
        self.assertEqual(self.play("B1", a, b)[0], "符合")
        self.assertEqual(self.play("B1", b)[0], "违反")

    def test_match_range_counterexamples(self):
        for indexes, count in (((2001, 2002), 0), ((2000, 2001), 1), ((10, 15), 2)):
            rows = {n: "K73" for n in indexes}
            self.assertEqual(sum(rows.get(i) == "K73" for i in range(5, 2001)), count)


if __name__ == "__main__":
    unittest.main()
