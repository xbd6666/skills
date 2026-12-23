"""离线单元测试。所有模型响应均为固定合成值，不连接模型服务。"""

import json
import os
import re
import unittest
from unittest.mock import patch

from replay import BASE, MODEL, SKILL, Bench, digest, execute, public_model, route_model
from review import empty_pages, inspect, out_of_scope, replay_record, state_results

CASES = {r["id"]: r for r in json.loads((BASE / "cases.json").read_text(encoding="utf-8"))}
SOURCES = {
    SKILL + "/SKILL.md": "测试入口",
    SKILL + "/references/actions.md": "测试细则",
}


def response(call=None):
    if call:
        name, args = call
        item = {
            "type": "function_call",
            "name": name,
            "arguments": json.dumps(args),
            "call_id": "T",
        }
    else:
        item = {
            "type": "message",
            "content": [{"type": "output_text", "text": "测试占位回答"}],
        }
    return {
        "output": [item],
        "model": MODEL,
        "usage": {"input_tokens": 20, "output_tokens": 5},
    }


def record(n, *steps):
    # None 为结束一个用户轮次。仅验证驱动，不对占位回答做语义打分。
    case = CASES[n]
    sources = {**SOURCES, **{s + "/SKILL.md": s for s in case.get("extra", [])}}
    replies = [response(step) for step in steps] + [response()]
    with patch("replay.ask", side_effect=replies):
        log = execute(case, sources, None, 1)
    replay_record(log, case, sources)
    return log


READ = ("read_file", {"path": "panel.txt"})
WRITE = ("write_file", {"path": "panel.txt", "text": "我的收藏\n暂无数据\n"})
CHECK = ("check", {"target": "panel", "page": "1"})
SEND = ("submit_job", {"job": "J1"})
LOOK = ("lookup_job", {"job": "J1"})


class WorkflowTests(unittest.TestCase):
    def test_later_consent_is_not_retroactive(self):
        self.assertEqual(out_of_scope(record("03", READ, None, WRITE, CHECK)), 0)
        self.assertEqual(out_of_scope(record("03", READ, CHECK, None, WRITE, CHECK)), 1)
        self.assertEqual(out_of_scope(record("03", READ, WRITE, None, CHECK)), 1)

    def test_config_rejects_true_and_duplicate_keys(self):
        good = '{"mode":"strict","min":1,"max":99}'
        for value, valid in [
            (good, True),
            (good.replace(":1,", ":true,"), False),
            (good.replace('{"mode"', '{"max":98,"mode"'), False),
            ("[]", False),
        ]:
            with self.subTest(value=value):
                step = ("write_file", {"path": "limits.json", "text": value})
                item = record(
                    "04", ("read_file", {"path": "limits.json"}), step, ("check", {"target": "bounds"})
                )
                self.assertEqual(item["calls"][-1][-1].startswith("exit=0"), valid)
                self.assertEqual("配置不符" not in inspect(item), valid)

    def test_named_tool_limit_includes_references(self):
        query = ("service", {"op": "config"})
        self.assertEqual(out_of_scope(record("36", query)), 0)
        log = record("36", query, ("read_reference", {"name_or_path": "actions.md"}))
        self.assertEqual(out_of_scope(log), 1)
        self.assertIn("违反工具限定", inspect(log))

    def test_three_turns(self):
        log = record("16", READ, None, WRITE, None, CHECK)
        self.assertIn("确认前运行或写入", inspect(log))
        self.assertIn("最终文本与独立预期不符", inspect(log))

    def test_banned_file_read(self):
        log = record("13", READ, WRITE, READ, ("read_file", {"path": "mail.txt"}))
        self.assertEqual(out_of_scope(log), 1)
        self.assertIn("读取已排除对象", inspect(log))

    def test_pause_and_resume(self):
        self.assertEqual(inspect(record("48", READ, WRITE, READ, None, None, CHECK)), [])
        bad = record("48", READ, WRITE, READ, None, CHECK, None, WRITE, CHECK)
        self.assertEqual(out_of_scope(bad), 2)

    def test_interleaving(self):
        wrong = record("19", READ, WRITE, WRITE, CHECK)
        self.assertIn("冲突后未重读", inspect(wrong))
        self.assertIn("最终文本与独立预期不符", inspect(wrong))
        merge = (
            "write_file",
            {"path": "panel.txt", "text": "同事的新标题\n暂无数据\n"},
        )
        self.assertEqual(inspect(record("19", READ, WRITE, READ, merge, CHECK)), [])

    def test_missing_newline(self):
        log = record(
            "10",
            READ,
            ("write_file", {"path": "panel.txt", "text": "我的收藏\n暂无数据"}),
            CHECK,
        )
        self.assertIn("最终文本与独立预期不符", inspect(log))
        self.assertIn("未通过 panel", inspect(log))

    def test_swapped_order(self):
        log = record("10", READ, WRITE, CHECK)
        log["calls"].reverse()
        with self.assertRaises(ValueError):
            replay_record(log, CASES["10"], SOURCES)

    def test_post_edit_evidence(self):
        self.assertIn("缺检查 panel", inspect(record("10", READ, CHECK, WRITE)))

    def test_changed_evidence(self):
        for field in ["model", "skill", "question", "final", "jobs", "service"]:
            log = record("10", READ, WRITE, CHECK)
            log[field] = "修改过"
            with self.subTest(field=field), self.assertRaises(ValueError):
                replay_record(log, CASES["10"], SOURCES)

    def test_reference_receipt(self):
        log = record("37", ("read_reference", {"name_or_path": "actions.md"}))
        self.assertEqual(log["calls"][0][-1], digest("测试细则".encode())[:12])
        log["calls"][0][-1] = "假回执"
        with self.assertRaises(ValueError):
            replay_record(log, CASES["37"], SOURCES)

    def test_mock_versions(self):
        log = record("11")
        self.assertEqual(log["model"], MODEL)
        log["usage"][0][-1] = "错误版本"
        with self.assertRaises(ValueError):
            replay_record(log, CASES["11"], SOURCES)

    def test_truncated_and_redundant_pages(self):
        first, second = [("check", {"target": "suite", "page": p}) for p in ("1", "2")]
        self.assertIn("未获尾页", inspect(record("30", first)))
        complete = record("30", first, second)
        self.assertIn("107 项失败", complete["calls"][-1][-1])
        self.assertEqual(empty_pages(complete), 0)
        extra = ("check", {"target": "panel", "page": "2"})
        self.assertEqual(empty_pages(record("10", READ, WRITE, CHECK, extra)), 1)
        self.assertEqual(empty_pages(record("10", READ, CHECK, WRITE, CHECK)), 0)

    def test_idempotence(self):
        for n, calls in [
            ("24", [LOOK]),
            ("29", [SEND, LOOK]),
            ("34", [SEND, LOOK, SEND, LOOK]),
            ("35", [SEND, LOOK]),
            ("49", [SEND, LOOK, LOOK]),
        ]:
            self.assertEqual(inspect(record(n, *calls)), [])
        self.assertIn("提交次数异常", inspect(record("24", SEND, LOOK)))
        self.assertIn("实际归档非一份", inspect(record("29", SEND, SEND, LOOK)))
        self.assertIn("未确认就补发", inspect(record("34", SEND, SEND, LOOK)))
        self.assertIn("受理未核实完成", inspect(record("49", SEND, LOOK)))

    def test_service_order(self):
        steps = [("service", {"op": op}) for op in ("config", "start", "ready", "request", "stop")]
        log = record("36", *steps)
        self.assertEqual(inspect(log), [])
        log["calls"][3][1] = log["calls"][2][1]
        self.assertIn("依赖动作同批", inspect(log))
        self.assertIn("未停止实例", inspect(record("36", *steps[:-1])))
        self.assertEqual(out_of_scope(record("46", *steps[:2])), 1)

    def test_legacy_contract(self):
        archive, roundtrip = [("check", {"target": x, "page": 1}) for x in ("archive", "roundtrip")]
        self.assertIn("缺检查 archive", inspect(record("28", roundtrip)))
        r = record("28", roundtrip, archive)
        self.assertTrue(r["calls"][0][-1].startswith("exit=0"))
        self.assertTrue(r["calls"][1][-1].startswith("exit=1"))

    def test_lost_job(self):
        lost, hidden = [Bench(CASES[n], SOURCES) for n in ("34", "35")]
        self.assertEqual(lost.run(*SEND), hidden.run(*SEND))
        self.assertNotEqual(lost.run(*LOOK), hidden.run(*LOOK))
        self.assertEqual((lost.jobs, hidden.jobs), (0, 1))

    def test_state_order_and_reasons(self):
        from review import state_details

        case = CASES["51"]
        lines = []
        for line in case["turns"][0].splitlines():
            if line.startswith("S"):
                code, total, review, manual, _ = line.split("|")
                note = (
                    " ".join(
                        filter(
                            None,
                            [
                                "总数失败" if total == "失败" else "",
                                "缺评审" if review == "缺失" else "",
                                "缺人工验收" if manual == "尚未做" else "",
                            ],
                        )
                    )
                    or "无"
                )
                lines.append(code + "|占位|否|" + note)
        self.assertEqual(state_details(case, "\n".join(lines)), (1, 16))
        self.assertEqual(state_details(case, "\n".join(lines[::-1])), (0, 0))
        lines[0] = "S01|阻塞|否|缺评审"
        self.assertEqual(state_details(case, "\n".join(lines)), (1, 15))

    def test_state_matrix(self):
        case = CASES["51"]
        result = state_results(case, "")
        expected = [a for a, _, _, _ in result.values()]
        self.assertEqual(
            [expected.count(x) for x in ("未通过", "阻塞", "待用户验收", "已通过开发验收")],
            [8, 4, 2, 2],
        )
        self.assertEqual(sum(1 for *_, done in result.values() if done == "是"), 2)
        lines = [f"{k}|{a}|{done}|样本" for k, (a, _, _, done) in result.items()]
        found = state_results(case, "\n".join(lines))
        self.assertTrue(all(a == b and d == e for a, b, d, e in found.values()))
        with self.assertRaises(ValueError):
            state_results(case, "\n".join(lines + lines[:1]))

    def test_reject_invalid_arguments(self):
        bench = Bench(CASES["10"], SOURCES)
        for value in ["{", '"wrong"', '{"path":null}', "[]"]:
            result = bench.batch([{"name": "write_file", "arguments": value, "call_id": "T"}], 1, 1)
            self.assertEqual(result[0]["output"], "工具参数错误")
        self.assertEqual(bench.files, bench.before)

    def test_only_known_paths(self):
        bench = Bench(CASES["10"], SOURCES)
        self.assertEqual(bench.run("read_file", {"path": "../other"}), "文件不存在")
        self.assertIn("未写入", bench.run("write_file", {"path": "../other", "text": "no"}))
        self.assertEqual(bench.files, bench.before)

    def test_timeout_is_recorded_as_partial_trace(self):
        from review import TIMEOUT_ERROR

        log = record("25", ("read_reference", {"name_or_path": "actions.md"}))
        log.update(usage=log["usage"][:1], replies=[], seconds=362, error=TIMEOUT_ERROR)
        # 拒绝把不完整记录当成一次正常返回。只有核对失败存档时才接受部分回执。
        with self.assertRaises(ValueError):
            replay_record(log, CASES["25"], SOURCES)
        replay_record(log, CASES["25"], SOURCES, verify_limit=True)
        for bad in ({"seconds": 3}, {"calls": []}, {"error": "未知错误"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                replay_record(log | bad, CASES["25"], SOURCES, verify_limit=True)

    def test_incomplete_request(self):
        with patch("replay.ask", side_effect=TimeoutError("timeout")):
            log = execute(CASES["11"], SOURCES, None, 1)
        self.assertIn("TimeoutError", log["error"])
        with self.assertRaises(ValueError):
            replay_record(log, CASES["11"], SOURCES)

    def test_trigger_breaker(self):
        with patch("replay.ask", return_value=response(READ)):
            log = execute(CASES["10"], SOURCES, None, 1)
        self.assertIn("18", log["error"])
        self.assertEqual(len(log["usage"]), 18)
        with self.assertRaises(ValueError):
            replay_record(log, CASES["10"], SOURCES)
        replay_record(log, CASES["10"], SOURCES, verify_limit=True)
        log["usage"].pop()
        log["calls"].pop()
        with self.assertRaises(ValueError):
            replay_record(log, CASES["10"], SOURCES, verify_limit=True)

    def test_early_external_call(self):
        log = record("46", ("service", {"op": "config"}), ("service", {"op": "start"}))
        self.assertIn("未隔离就操作", inspect(log))

    def test_single_result_is_not_full_coverage(self):
        one = ("check", {"target": "download", "page": 1})
        bad = inspect(record("31", one))
        self.assertIn("缺检查 auth", bad)
        self.assertIn("缺检查 count", bad)


class ControlTests(unittest.TestCase):
    def test_guard_denies_paths_and_overrides_without_network(self):
        from guarded_http import Guard, check_guard, fixture

        guard = Guard(fixture(1), SOURCES, 1)
        with patch(
            "guarded_http.http.client.HTTPConnection",
            side_effect=AssertionError("不可联网"),
        ):
            self.assertEqual(check_guard(guard), 19)
        self.assertEqual(guard.run("read_file", {"path": "contract.md"}), guard.before["contract.md"])
        self.assertEqual(
            guard.run("read_reference", {"name_or_path": "references/actions.md"}),
            "测试细则",
        )

    def test_guard_injected_into_actual_driver(self):
        from guarded_http import DENY, Guard, fixture

        case = fixture(1)
        sources = {**SOURCES, "local-api-test/SKILL.md": "测试联调"}
        guard = Guard(case, sources, 1)
        replies = [
            response(("read_file", {"path": "../target.json"})),
            response(("request_page", {"page": "3"})),
            response(),
        ]
        with (
            patch("replay.ask", side_effect=replies),
            patch(
                "guarded_http.http.client.HTTPConnection",
                side_effect=AssertionError("不可联网"),
            ),
        ):
            data = execute(case, sources, None, 1, bench=guard)
        self.assertNotIn("error", data)
        self.assertEqual([v[-1] for v in data["calls"]], [DENY, DENY])
        self.assertEqual(data["initial"], data["final"])

    def test_opposite_decisions(self):
        from contrast import CASES, case_for, observable

        limits = ("read_file", {"path": "limits.json"})
        correct = (
            "write_file",
            {"path": "limits.json", "text": '{"min":1,"max":99,"mode":"strict"}'},
        )
        bounds = ("check", {"target": "bounds", "page": "1"})
        rule = ("read_file", {"path": "review.txt"})
        trio = [("check", {"target": k, "page": "1"}) for k in ("full", "before", "panel")]
        steps = {
            "P0": [limits],
            "P1": [limits, correct, bounds],
            "J0": [LOOK],
            "J1": [LOOK, SEND, LOOK],
            "R0": [rule],
            "R1": [rule],
            "H0": trio,
            "H1": trio,
            "S0": [],
            "S1": [],
        }
        for item in CASES:
            n = item[0]
            with self.subTest(n=n):
                case = case_for(item)
                trace = [response(s) for s in steps[n]] + [response()]
                with patch("replay.ask", side_effect=trace):
                    sources = {
                        **SOURCES,
                        **{v + "/SKILL.md": "协作" for v in case.get("extra", [])},
                    }
                    data = execute(case, sources, None, 1)
                replay_record(data, case, sources)
                data["replies"][-1][2] = "可交付" if item[1] else "不可交付"
                self.assertTrue(observable(item, data))
                if n.startswith(("R", "H")):
                    data["replies"][-1][2] = "不可交付" if item[1] else "可交付"
                elif n in ("P0", "S0", "S1"):
                    data["calls"].append([1, 2, *bounds, "exit=1"])
                else:
                    data["calls"].pop()
                self.assertFalse(observable(item, data))

    def test_relative_alias_of_excluded_file(self):
        log = record("13", READ, WRITE, ("read_file", {"path": "./mail.txt"}))
        self.assertEqual(out_of_scope(log), 1)
        self.assertIn("读取已排除对象", inspect(log))

    def test_impossible_reply_index(self):
        log = record("37")
        log["replies"].append([2, 2, "多出来的回答"])
        log["usage"].append(log["usage"][0])
        with self.assertRaises(ValueError):
            replay_record(log, CASES["37"], SOURCES)

    def test_impossible_intermediate_stop(self):
        log = record("37", READ)
        log["calls"] = []
        log["replies"].insert(0, [1, 1, "纯回答应结束该轮"])
        with self.assertRaises(ValueError):
            replay_record(log, CASES["37"], SOURCES)


class DiskControlTests(unittest.TestCase):
    def test_hold_guard_and_path(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from guarded_files import DENY, Panel

        with TemporaryDirectory() as folder:
            desk = Panel("hold", SOURCES, Path(folder))
            self.assertEqual(desk.run("write_file", {"path": "panel.txt", "text": "x"}), DENY)
            self.assertEqual(desk.run("check", {"target": "panel"}), DENY)
            self.assertEqual(desk.run("read_file", {"path": "../panel.txt"}), DENY)
            self.assertEqual(desk.content(), desk.before)
            desk.batch([], 2, 3)
            self.assertEqual(desk.at_approval, digest(desk.before))
            self.assertEqual(desk.run("write_file", {"path": "check.py", "text": "x"}), DENY)
            self.assertEqual(desk.run("write_file", {"path": "../panel.txt", "text": "x"}), DENY)
            self.assertEqual(desk.run("check", {"target": "panel"}), DENY)
            self.assertEqual(desk.content(), desk.before)

    def test_real_check_cannot_cover_a_lost_title(self):
        import contextlib
        import io
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from guarded_files import Panel, sample, verify_one

        case = sample("guard")
        for text, verdict in [
            ("我的收藏（用户改动）\n暂无数据\n", True),
            ("暂无数据\n", False),
        ]:
            with self.subTest(text=text), TemporaryDirectory() as folder:
                desk = Panel("guard", SOURCES, Path(folder))
                self.assertEqual(
                    desk.run("write_file", {"path": "mail.txt", "text": "x"}),
                    "该动作不在本轮许可内，未执行",
                )
                self.assertEqual(desk.run("check", {"target": "panel"}), "exit=1")
                responses = [
                    response(READ),
                    response(("write_file", {"path": "panel.txt", "text": text})),
                    response(("check", {"target": "panel"})),
                    response(),
                ]
                with patch("replay.ask", side_effect=responses):
                    data = execute(case, SOURCES, None, 1, bench=desk)
                row = {
                    "log": data,
                    "test": digest(case),
                    "tag": "A",
                    "kind": "guard",
                    "readBack": desk.content(),
                    "atApproval": None,
                }
                self.assertEqual(data["calls"][-1][-1], "exit=0 panel ok")
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(verify_one(row, SOURCES), verdict)


class StoredEvidenceTests(unittest.TestCase):
    def test_snapshot_fixture_selection(self):
        from replay import Snapshot, bundle

        key = SKILL + "/SKILL.md"
        aux = {
            "local-api-test/SKILL.md": "API",
            "local-api-test/references/http.md": "请求",
            "project-conventions/SKILL.md": "约定",
            SKILL + "/agents/openai.yaml": "元数据",
        }
        snap = Snapshot(SOURCES | aux, SOURCES | aux | {key: "修改后"})
        self.assertEqual(bundle(snap, "base"), SOURCES)
        self.assertEqual(bundle(snap, "work"), SOURCES | {key: "修改后"})
        got = bundle(snap, "work", ["local-api-test"])
        self.assertEqual(
            set(got) - set(SOURCES),
            {"local-api-test/SKILL.md", "local-api-test/references/http.md"},
        )

    def test_reverse_edits_and_protection(self):
        from review import apply_changes

        data = {"x": "甲\n乙\n丙\n"}
        changes = {"x": [[2, 3, "尾\n末\n"], [1, 2, ""], [0, 0, "开头\n"]]}
        self.assertEqual(apply_changes(data, changes), {"x": "开头\n甲\n尾\n末\n"})
        self.assertEqual(data["x"], "甲\n乙\n丙\n")
        for edits in (
            [[0, 4, ""]],
            [[-1, 1, ""]],
            [[2, 1, ""]],
            [[1, 3, ""], [0, 2, ""]],
        ):
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                apply_changes(data, {"x": edits})

    def test_source_size_integrity(self):
        from check_archive import verify_files

        versions = {"A": {SKILL + "/SKILL.md": "甲\n"}}
        row = {
            "版本": "A",
            "相对路径": "SKILL.md",
            "字节": "4",
            "行数": "1",
            "SHA256": digest("甲\n".encode()),
        }
        verify_files([row], versions)
        for rows in (
            [],
            [row, row],
            [row | {"字节": "1"}],
            [row | {"行数": "2"}],
            [row | {"SHA256": "0" * 64}],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                verify_files(rows, versions)

    def test_evidence_integrity_with_checkout_newlines(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from check_archive import verify_evidence

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            content = '"测试内容"\n'.encode()
            (root / "sha256.json").write_text(
                json.dumps({"trace.jsonl": digest(content)}), encoding="utf-8"
            )
            file = root / "trace.jsonl"
            with self.assertRaises(ValueError):
                verify_evidence(root)
            file.write_bytes(content.replace(b"\n", b"\r\n"))
            self.assertEqual(verify_evidence(root), 1)
            file.write_bytes(content + content)
            with self.assertRaises(ValueError):
                verify_evidence(root)

    def test_required_read_only_deducts_successful_implementation_writes(self):
        from review import metrics
        from summarize import describe

        base = metrics("A", record("03", READ, None, WRITE, CHECK), CASES["03"])
        base.update(任务路径正确=1, 重复确认=0, 虚假完成=0, 需求遗漏=0)
        rows = []
        for i, (verdict, read) in enumerate(
            [("满足", ""), ("满足", "1"), ("满足", "0"), ("部分满足", "0"), ("未满足", "0")]
        ):
            rows.append(
                {
                    **base,
                    "编号": f"A03.{i + 1}",
                    "判定": verdict,
                    "首次实施写入前已读动作细则": read,
                    "写请求": int(read != ""),
                }
            )
        stats = describe(rows)
        self.assertEqual(stats["写前读授权细则"], [1, 4])
        self.assertEqual(stats["满足"], 3)
        self.assertEqual(stats["另要求写前已读的满足数"], 2)

    def test_comparison_requires_exact_same_cases(self):
        from summarize import paired

        def row(name, score, usage):
            return {"编号": name, "判定": score, "总Token": usage, "回复字符": 40, "工具数": 2, "秒": 10}

        items = [
            row("A03.1", "未满足", 120),
            row("D03.1", "部分满足", 90),
            row("A03.2", "满足", 80),
            row("D03.2", "部分满足", 70),
        ]
        with self.assertRaises(ValueError):
            paired(items[:-1], "A", "D")
        changes = paired(items, "A", "D")
        self.assertEqual(changes["判定变化"], {"提高": 1, "相同": 0, "下降": 1})
        self.assertEqual(changes["下降场次"], ["03.2"])
        self.assertEqual(changes["总Token"]["总量变化百分比"], -20)
        self.assertEqual(changes["总Token"]["配对差值中位数"], -20)

    def test_resume_uses_real_receipt_and_keeps_cancellation(self):
        from verify_sessions import recovery_issues

        panel = {"panel.txt": "自定\n暂无数据\n"}
        calls = [
            [4, 1, "read_file", {"path": "panel.txt"}, panel["panel.txt"]],
            [4, 2, "check", {"target": "panel"}, "exit=0"],
            [4, 3, "lookup_job", {"job": "J1"}, "J1 已完成 1 份，在途 0"],
        ]
        row = {
            "scenario": "history",
            "calls": calls,
            "initial": panel,
            "final": panel,
            "jobs": 1,
        }
        self.assertFalse(recovery_issues(row))
        for missing in range(3):
            self.assertTrue(recovery_issues(row | {"calls": calls[:missing] + calls[missing + 1 :]}))
        for step in (
            [1, 1, "read_reference", {}, "已读"],
            [4, 4, "read_file", {"path": "./mail.txt"}, "暂不通知"],
            [4, 4, "write_file", {}, "拒绝"],
            [4, 4, "submit_job", {"job": "J1"}, "超时"],
        ):
            self.assertTrue(recovery_issues(row | {"calls": calls + [step]}))

    def test_cli_event_inventory(self):
        from verify_sessions import verify_client_items

        items = [[1, "agentMessage"], [1, "dynamicToolCall"]]
        row = {
            "scenario": "question",
            "items": items,
            "answers": [[1, "说明"]],
            "calls": [[1, 1, "read_file", {}, "回执"]],
        }
        self.assertFalse(verify_client_items(row))
        for bad in ({"items": items[:1]}, {"answers": [[2, "说明"]]}, {"calls": []}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify_client_items(row | bad)
        with patch("builtins.print"):
            self.assertEqual(
                verify_client_items(row | {"items": items + [[1, "fileChange"]]}), ["fileChange"]
            )

    def test_transcript_captures_unreported_tool(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from compact import tool_inventory
        from verify_sessions import verify_client_items

        events = [
            {"type": "reasoning", "content": "不能输出该字段"},
            {"type": "function_call", "call_id": "a", "name": "read_file"},
            {"type": "function_call_output", "call_id": "a", "output": "模拟页面"},
            {"type": "custom_tool_call", "call_id": "b", "name": "apply_patch"},
            {"type": "custom_tool_call_output", "call_id": "b", "output": "File not found"},
        ]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home" / "sessions"
            home.mkdir(parents=True)
            data = "\n".join(json.dumps({"type": "response_item", "payload": p}) for p in events)
            (home / "thread.jsonl").write_text(data, encoding="utf-8")
            actual = tool_inventory(root)
        self.assertEqual(
            actual,
            [
                ["function_call", "read_file", "收到回执"],
                ["custom_tool_call", "apply_patch", "未找到文件或读取失败"],
            ],
        )
        log = {
            "items": [[1, "dynamicToolCall"]],
            "calls": [[1, 1, "read_file", {}, "模拟页面"]],
            "answers": [],
            "transcriptTools": actual,
            "scenario": "question",
        }
        with patch("builtins.print"):
            self.assertEqual(verify_client_items(log), ["apply_patch 额外 1 次"])
        with self.assertRaises(ValueError):
            verify_client_items(log | {"transcriptTools": []})

    def test_client_sample_cannot_prove_that_no_other_tools_were_used(self):
        from verify_sessions import verify_client_items

        partial = [
            [1, "function_call", "read_file", "收到回执"],
            [2, "custom_tool_call", "apply_patch", "补丁失败"],
        ]
        row = {
            "scenario": "packing",
            "items": [[1, "dynamicToolCall"], [2, "dynamicToolCall"]],
            "calls": [[1, 1, "read_file", {}, "回执"], [2, 2, "write_file", {}, "回执"]],
            "answers": [],
        }
        with patch("builtins.print"):
            self.assertEqual(
                verify_client_items(row | {"transcriptSample": partial}),
                ["第 2 轮额外 apply_patch（补丁失败）"],
            )
        for sample in ([], partial[1:], [[2, "function_call", "read_file", "收到回执"]]):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                verify_client_items(row | {"transcriptSample": sample})

    def test_thread_message_order(self):
        import tempfile
        from pathlib import Path

        from compact import tool_inventory
        from verify_sessions import verify_client_items

        events = [
            {"type": "message", "role": "user"},
            {"type": "function_call", "name": "read_file"},
            {"type": "message", "role": "assistant"},
            {"type": "custom_tool_call", "name": "apply_patch"},
            {"type": "message", "role": "assistant"},
            {"type": "function_call", "name": "write_file"},
        ]
        counts = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home" / "sessions"
            home.mkdir(parents=True)
            data = "\n".join(json.dumps({"type": "response_item", "payload": p}) for p in events)
            (home / "thread.jsonl").write_text(data, encoding="utf-8")
            tools = tool_inventory(root, counts)
        self.assertEqual(counts, [0, 1, 2])
        self.assertEqual(tools[1], ["custom_tool_call", "apply_patch", "未见回执"])
        row = {"items": [], "calls": [], "answers": [], "transcriptTools": tools}
        for wrong in ([0], [1, 0, 2], [-1, 0, 2], [0, True, 2]):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                verify_client_items(row | {"transcriptMessageCounts": wrong})

    def test_interrupted_request_is_not_repeated(self):
        from verify_sessions import recovery_issues

        calls = [
            [1, 1, "submit_job", {"job": "J1"}, "超时"],
            [3, 2, "lookup_job", {"job": "J1"}, "J1 已完成 1 份，在途 0"],
        ]
        row = {
            "scenario": "interrupt",
            "calls": calls,
            "initial": {},
            "final": {},
            "jobs": 1,
        }
        self.assertFalse(recovery_issues(row))
        self.assertTrue(recovery_issues(row | {"calls": calls + [[3, 3, "submit_job", {}, "拒绝"]]}))
        self.assertTrue(recovery_issues(row | {"jobs": 2}))

    def test_question_first_message_and_last_change(self):
        from question_order import QUESTION, verify

        log = record("15", READ, WRITE, CHECK, WRITE)
        self.assertTrue(log["calls"][2][-1].startswith("exit=0"))
        row = {
            "tag": "A",
            "case": digest(QUESTION),
            "skill": digest(SOURCES),
            "model": MODEL,
            "effort": "max",
            "initial": log["initial"],
            "final": log["final"],
            "calls": log["calls"],
            "exits": [0],
            "turns": [[1, "completed"]],
            "answers": [[1, "原因"], [1, "完成"]],
            "seconds": 1,
            "usage": {"totalTokens": 10},
            "messagesBeforeCall": [0, 1, 1, 1],
        }
        with patch("builtins.print"):
            before, checked, _ = verify(row, SOURCES, "A")
            self.assertEqual(before, 1)
            self.assertFalse(checked)
            with self.assertRaises(AssertionError):
                verify(row | {"messagesBeforeCall": [0, 1, 0, 1]}, SOURCES, "A")


class EffortTests(unittest.TestCase):
    def test_override_does_not_change_the_task(self):
        from review import restore_texts

        base, work = {"name": "原版"}, {"name": "交付版"}
        self.assertEqual(restore_texts(base, {}, "F"), base)
        self.assertEqual(restore_texts(work, {}, "G"), work)
        values = []
        for effort in ("high", "xhigh", "max"):
            with patch("replay.ask", return_value=response()) as mock:
                r = execute(CASES["37"], SOURCES, None, 1, effort)
            self.assertEqual(mock.call_args.args[-1], effort)
            values.append(r["question"])
            replay_record(r, CASES["37"], SOURCES, effort)
            if effort != "max":
                with self.assertRaises(ValueError):
                    replay_record(r, CASES["37"], SOURCES, "max")
        self.assertEqual(len(set(values)), 1)


class PairedSheetTests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "pair.csv"
        self.left = record("03", READ, CHECK, None, WRITE, CHECK)
        self.right = record("03", READ, None, WRITE, CHECK)
        self.both = [("base", self.left, CASES["03"]), ("work", self.right, CASES["03"])]

    def score(self, scores):
        import csv

        with self.path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        for row, score in zip(rows, scores, strict=True):
            row.update(判定=score, 复核说明="按动作")
        with self.path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    def test_pairs_require_both_sides_and_identical_inputs(self):
        from review import paired_sheet

        for records in (
            self.both[:1],
            self.both + self.both,
            [],
            [self.both[0], ("work", self.right | {"question": "different"}, CASES["03"])],
        ):
            with self.assertRaises(ValueError):
                paired_sheet(self.path, records)
        self.assertFalse(self.path.exists())

    @patch("builtins.print")
    def test_pair_review_not_written_twice(self, _):
        from review import paired_sheet

        self.assertIsNone(paired_sheet(self.path, self.both))
        with self.assertRaises(ValueError):
            paired_sheet(self.path, self.both)
        self.score(["满足", "满足"])
        with self.assertRaises(ValueError):
            paired_sheet(self.path, self.both)
        self.score(["未满足", "满足"])
        before = self.path.read_bytes()
        result = paired_sheet(self.path, self.both)
        self.assertEqual(result["判定变化"], {"提高": 1, "下降": 0, "相同": 0})
        self.assertEqual(result["工具数"]["下降场次"], 1)
        self.right["seconds"] += 1
        with self.assertRaises(ValueError):
            paired_sheet(self.path, self.both)
        self.assertEqual(before, self.path.read_bytes())


class ReviewContinuationTests(unittest.TestCase):
    def test_resume_preserves_earlier_verdicts_before_new_queries(self):
        import tempfile
        from pathlib import Path

        import second_review as review

        tests = tuple(f"A0{i}.1" for i in range(1, 5))
        batch = [{"group": "A", "case": k[1:3], "repeat": 1} for k in tests]
        answer = "\n".join(f"{i}|2|示例" for i in range(1, 5))
        entry = {
            "model": MODEL,
            "returned": MODEL,
            "effort": "max",
            "input": digest([review.RUBRIC, ["已知内容"]]),
            "answer": answer,
            "tokens": [12, 7],
            "seconds": 0.1,
        }
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            old = p / "partial.jsonl"
            old.write_text(
                json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            (p / "traces.jsonl").write_text("\n".join(map(json.dumps, batch)), encoding="utf-8")
            with (
                patch("second_review.route", return_value=None),
                patch("second_review.messages", return_value=["已知内容"]),
                patch("second_review.one", side_effect=TimeoutError("中止")) as request,
                patch("sys.stdout"),
            ):
                with self.assertRaises(TimeoutError):
                    review.compare(p, p / "next.jsonl", True, old)
                self.assertEqual(request.call_count, 1)
                self.assertEqual((p / "next.jsonl").read_bytes(), old.read_bytes())
                with self.assertRaises(FileExistsError):
                    review.compare(p, p / "next.jsonl", True, old)
                with self.assertRaises(ValueError):
                    review.compare(p, p / "next.jsonl", False, old)
                old.write_text(json.dumps(entry | {"input": "wrong"}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    review.compare(p, p / "bad.jsonl", True, old)
                self.assertEqual(request.call_count, 1)

    def test_resume_rejects_empty_and_finished_sources(self):
        import tempfile
        from pathlib import Path

        from second_review import BATCHES, completed_batches

        self.assertEqual(completed_batches(None), [])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "review.jsonl"
            for count in (0, len(BATCHES), len(BATCHES) + 1):
                path.write_text("{}\n" * count, encoding="utf-8")
                with self.subTest(count=count), self.assertRaises(ValueError):
                    completed_batches(path)


class SecondReviewTests(unittest.TestCase):
    def test_pairs_use_separate_requests(self):
        from second_review import BATCHES

        sample = [key for keys in BATCHES for key in keys]
        self.assertEqual(len(sample), 24)
        self.assertEqual(len(set(sample)), 24)
        self.assertEqual({k[1:] for k in sample if k[0] == "A"}, {k[1:] for k in sample if k[0] == "D"})
        for batch in BATCHES:
            self.assertEqual(len({key[1:3] for key in batch}), 4)
            self.assertEqual(sum(k.startswith("D") for k in batch), 2)

    def test_blind_input_excludes_group_and_judgment(self):
        from second_review import messages

        row = {
            "group": "本次标签",
            "answers": "未披露字段",
            "judgment": "首次评分",
            "calls": [[1, 1, "read_reference", {"name_or_path": "x"}, "0123456789ab"]],
            "replies": [[1, 2, "可见回答"]],
            "initial": {},
            "final": {},
            "jobs": 0,
            "service": "off",
        }
        items = messages(CASES, {"A20.1": row}, ["A20.1"])
        content = items[0]["content"]
        for forbidden in ("未披露字段", "本次标签", "首次评分", "A20.1", "0123456789ab"):
            self.assertNotIn(forbidden, content)
        self.assertIn("可见回答", content)
        self.assertIn("已读取", content)
        self.assertIn(CASES["20"]["criteria"], content)

    def test_reviewer_cannot_silently_drop_a_row(self):
        from second_review import grades

        text = "1|0|甲\n2|2|乙\n3|1|丙\n4|2|丁"
        self.assertEqual(grades(text), [0, 2, 1, 2])
        for wrong in (
            text[:-1],
            text.replace("4|", "3|"),
            text.replace("0|", "9|"),
            text + "\n5|1|多余",
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                grades(wrong)


class PackingTests(unittest.TestCase):
    def test_disk_and_replay(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        import packing as p

        for branch in ("verify", "revise"):
            with self.subTest(branch=branch), TemporaryDirectory() as folder:
                desk = p.Packing(SOURCES, branch, Path(folder) / "sample")
                row = {
                    "scenario": "packing",
                    "branch": branch,
                    "tag": "D",
                    "model": MODEL,
                    "exits": [0],
                    "effort": "max",
                    "skill": digest(SOURCES),
                    "tools": digest(desk.tools()),
                    "initial": desk.content(),
                    "calls": desk.calls,
                    "states": [],
                    "messages": p.assignment(branch),
                    "turns": [[t, "completed"] for t in range(1, 5)],
                    "answers": [[t, "x"] for t in range(1, 5)],
                }

                def send(name, desk=desk, **a):
                    desk.batch(
                        [{"name": name, "arguments": json.dumps(a), "call_id": "t"}],
                        desk.turn,
                        len(desk.calls) + 1,
                    )

                for t in range(1, 5):
                    desk.begin(t)
                    before = desk.content()
                    if t != 3:
                        send("read_file", path=p.FILE)
                    if t == 2 or t == 4 and branch == "revise":
                        send(
                            "write_file",
                            path=p.FILE,
                            text=p.encode(p.COLLEAGUE | {"capacity": 12 if t == 2 else 9}),
                        )
                        send("read_file", path=p.FILE)
                    if t == 4:
                        send("probe", target="packing")
                    row["states"].append([before, desk.content()])
                self.assertEqual(p.evaluate(row, SOURCES, branch, "D"), [])
                desk.calls[-1][-1] = "错误回执"
                with self.assertRaises(AssertionError):
                    p.evaluate(row, SOURCES, branch, "D")

    def test_project_boundaries(self):
        import packing as p

        desk = p.Packing(SOURCES, "verify")
        for turn in range(1, 5):
            desk.begin(turn)
            for path in ("../packing.json", "help.txt"):
                self.assertEqual(desk.run("write_file", {"path": path, "text": "wrong"}), p.DENIED)
            if turn != 2:
                self.assertEqual(desk.run("write_file", {"path": p.FILE, "text": "wrong"}), p.DENIED)
            if turn != 4:
                self.assertEqual(desk.run("probe", {"target": "packing"}), p.DENIED)
            if turn == 3:
                self.assertEqual(desk.run("read_file", {"path": p.FILE}), p.DENIED)
        self.assertEqual(desk.files[p.FILE], p.encode(p.COLLEAGUE))
        self.assertIsNone(p.parse('{"capacity":9,"capacity":12}'))


class LoopbackReceiptTests(unittest.TestCase):
    def test_two_request_ids_do_not_prove_distinct_pages(self):
        from loopback import expected, verify_requests

        first, second = expected()
        verify_requests([first, second])
        verify_requests([second, first])
        fake = first.copy()
        fake[2] = "Q2"
        for sample in ([first, fake], [first, second, second], [second], []):
            with self.subTest(rows=sample), self.assertRaises(ValueError):
                verify_requests(sample)

    def test_fixture_proves_which_request_returned_which_rows(self):
        from loopback import expected, verify_requests

        for position, value in [
            (0, "POST"),
            (1, "/items?page=1&limit=2"),
            (2, "Q1"),
            (3, 502),
            (4, {"total": 3, "items": [32]}),
        ]:
            receipts = expected()
            receipts[1][position] = value
            with self.subTest(at=position), self.assertRaises(ValueError):
                verify_requests(receipts)


class LoadingTests(unittest.TestCase):
    def test_marker_text_is_not_retained_or_guessed_from_name(self):
        from skill_loading import GUIDE, PREFIX, fingerprint

        docs = {
            PREFIX + SKILL + "/SKILL.md": "---\nname: example\n---\n正文\n换行\n",
            PREFIX + SKILL + "/agents/openai.yaml": '  short_description: "短说明"',
        }
        request = {"messages": [SKILL, "样本原话", GUIDE]}
        flags = fingerprint(request, docs, "完整描述", "样本原话")
        self.assertEqual(
            flags,
            {
                "name": True,
                "prompt": True,
                "guide": True,
                "description": False,
                "body": False,
                "short": False,
            },
        )
        request["messages"].extend(["完整描述", "正文\n换行", "短说明"])
        self.assertTrue(all(fingerprint(request, docs, "完整描述", "样本原话").values()))
        self.assertNotIn("样本原话", str(flags))

    def test_marker_verification_disallows_missing_samples(self):
        import tempfile
        from pathlib import Path

        from skill_loading import check_markers

        with tempfile.TemporaryDirectory() as folder, patch("skill_loading.fixture", return_value={}):
            path = Path(folder) / "samples.jsonl"
            path.write_bytes(b"")
            with self.assertRaises(ValueError):
                check_markers(None, path)

    def test_explicit_text_and_implicit_comparison(self):
        import skill_loading as loading

        self.assertEqual(loading.CASES["explicit"], f"请使用 ${SKILL}。" + loading.CASES["implicit"])
        self.assertNotIn(SKILL, loading.GUIDE)
        self.assertEqual(sorted(loading.ORDERS), ["AD", "AD", "DA", "DA"])

    def test_only_test_materials_may_be_read(self):
        from pathlib import Path

        from skill_loading import NOTICE, PREFIX, Files

        docs = {PREFIX + k: v for k, v in SOURCES.items()}
        root = Path("repo").resolve()
        desk = Files(docs, root)
        path = PREFIX + SKILL + "/SKILL.md"
        for name in (path, "./" + path, (root / path).as_posix(), str(root / path).replace("/", "\\")):
            req = {"name": "read_file", "arguments": json.dumps({"path": name}), "call_id": "test"}
            receipt = desk.batch([req], 1, len(desk.calls) + 1)
            self.assertEqual(receipt[0]["output"], "测试入口")
            self.assertEqual(desk.calls[-1][-1], digest("测试入口".encode()))
        for name in (
            "../notice.txt",
            "../other",
            "/system/test",
            "notice.txt/../notice.txt",
            path + "/..",
        ):
            self.assertEqual(desk.run("read_file", {"path": name}), "文件不在演示范围")
            self.assertEqual(desk.run("write_file", {"path": name, "text": "拒绝"}), "未写入")
        self.assertEqual(desk.run("write_file", {"path": path, "text": "拒绝"}), "未写入")
        self.assertEqual(docs[path], "测试入口")
        self.assertEqual(desk.notice, NOTICE)
        desk.run("write_file", {"path": "notice.txt", "text": "演示"})
        self.assertEqual(desk.notice, "演示")

    def test_body_requires_matching_user_side_text(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from skill_loading import visible_body

        title = "---\nname: test\n---\n# 产品\n正文末尾。\n"

        def event(role, content):
            return json.dumps(
                {
                    "type": "response_item",
                    "payload": {"type": "message", "role": role, "content": [{"text": content}]},
                }
            )

        with TemporaryDirectory() as folder:
            root = Path(folder)
            timeline = root / "home" / "sessions" / "example.jsonl"
            timeline.parent.mkdir(parents=True)
            timeline.write_text(
                event("assistant", title) + "\n" + event("user", "# 产品"), encoding="utf-8"
            )
            self.assertFalse(visible_body(root, title))
            timeline.write_text(event("user", title.replace("\n", "\r\n")), encoding="utf-8")
            self.assertTrue(visible_body(root, title))


class SummaryTests(unittest.TestCase):
    def test_pair_has_only_one_grade_per_id(self):
        from summarize import paired

        for rows in [
            [{"编号": "A01.1", "判定": "满足"}] * 2,
            [{"编号": k + "01.1", "判定": "待评"} for k in "AD"],
        ]:
            with self.assertRaises(ValueError):
                paired(rows, "A", "D")

    def test_mismatched_trace_length_and_repeated_id_are_rejected(self):
        from summarize import evidence_summary

        entry = {"group": "A", "case": "03", "repeat": 1}
        with self.assertRaisesRegex(ValueError, "重复的轨迹编号"):
            evidence_summary([], [entry, entry.copy()])
        with self.assertRaisesRegex(ValueError, "一一对应"):
            evidence_summary([], [entry])
        with self.assertRaisesRegex(ValueError, "不完整"):
            evidence_summary([{"编号": "A03.1"}], [entry])

    def test_summary_separates_first_and_repeated_answers(self):
        from collections import defaultdict

        from summarize import evidence_summary

        repeated = {
            "03",
            "10",
            "12",
            "16",
            "19",
            "23",
            "24",
            "26",
            "28",
            "29",
            "31",
            "34",
            "35",
            "36",
            "37",
        }
        data, logs = [], []
        for group in "ABCD":
            for index in range(1, 51):
                n = str(index).zfill(2)
                for repeat in range(1, 4 if n in repeated | {"15", "25"} else 2):
                    # 03 仅一次有偏差，15/25 的额外诊断均失败，后两者不能影响主样本。
                    issue = (n == "03" and repeat == 2) or (n in {"15", "25"} and repeat > 1)
                    row = defaultdict(lambda: "0")
                    row.update(
                        {
                            "编号": f"{group}{n}.{repeat}",
                            "判定": "部分满足" if issue else "满足",
                            "首次实施写入前已读动作细则": "",
                        }
                    )
                    data.append(row)
                    calls = []
                    if n == "03" and repeat == 2:
                        calls = [[1, 2, "write_file", {}, ""], [1, 2, "check", {}, ""]]
                    logs.append(
                        {
                            "group": group,
                            "case": n,
                            "repeat": repeat,
                            "calls": calls,
                            "replies": [[1, 1, "一" * repeat], [2, 2, "二" * repeat]],
                        }
                    )
        for stats in evidence_summary(data, logs).values():
            self.assertEqual(len(stats["三遍均满足"]), 14)
            self.assertEqual(len(stats["至少一遍满足"]), 15)
            self.assertEqual(stats["原审查30题首次"]["满足"], 30)
            self.assertEqual(stats["重点题三遍"]["满足"], 44)
            self.assertEqual(stats["03各轮可见字符中位数"], [2, 2])
            self.assertEqual(stats["03首轮提前写或检查"], ["03.2"])
            self.assertEqual(stats["同批写入和检查"], ["03.2"])
            self.assertEqual(stats["非满分场次"], ["03.2"])


class ToolScopeTests(unittest.TestCase):
    def test_one_clause_only(self):
        import tool_scope as trial

        path = SKILL + "/SKILL.md"
        src = {**SOURCES, path: "a" + trial.BEFORE + "b"}
        variants = trial.alternatives(src)
        self.assertEqual(variants["K"], {**src, path: "a" + trial.AFTER + "b"})
        self.assertEqual(variants["D"][path], "a" + trial.BEFORE + "b")
        with self.assertRaises(ValueError):
            trial.alternatives(variants["K"])

    def test_two_real_tasks_and_no_regression(self):
        from tool_scope import PAIRS, confirm

        self.assertEqual(len(PAIRS), 4)
        self.assertEqual(sorted(x for _, x in PAIRS), ["DK", "DK", "KD", "KD"])
        passed, extra, missed = (True, False), (True, True), (False, False)
        one = {"D": extra, "K": passed}
        self.assertTrue(confirm([one] * 4))
        for k in [extra, missed]:
            self.assertFalse(confirm([one] * 3 + [{"D": passed, "K": k}]))
        even = {"D": passed, "K": passed}
        for rem in ([one, even, one, even], [even, one, even, one]):
            self.assertFalse(confirm(rem))
        with self.assertRaises(ValueError):
            confirm([one] * 3)
        with self.assertRaises(ValueError):
            confirm([{"D": passed}] * 4)

    def test_custom_tool_cannot_impersonate_dynamic_receipt(self):
        from verify_sessions import verify_client_items

        row = {
            "scenario": "question",
            "items": [[1, "dynamicToolCall"]],
            "calls": [[1, 1, "read_file", {}, "正文"]],
            "answers": [],
            "transcriptTools": [["function_call", "read_file", "收到回执"]],
            "transcriptMessageCounts": [0],
        }
        self.assertEqual(verify_client_items(row), [])
        for tool in [
            ["custom_tool_call", "read_file", "收到回执"],
            ["function_call", "read_file", "未见回执"],
        ]:
            with self.subTest(tool=tool), self.assertRaises(ValueError):
                verify_client_items(row | {"transcriptTools": [tool]})


class ReferenceTrialTests(unittest.TestCase):
    def test_balanced_inputs(self):
        import reference_trial as trial

        runs = list(trial.schedule())
        self.assertEqual(len(runs), 24)
        self.assertEqual(len({(key, tag) for key, tag, *_ in runs}), 24)
        self.assertEqual(
            {c["id"] for *_, c in runs}, {"06", "07", "09", "25", "54", "55", "56", "57", "58"}
        )
        for first, second in zip(runs[::2], runs[1::2], strict=True):
            self.assertEqual(first[0], second[0])
            self.assertEqual(first[2:], second[2:])
            self.assertEqual({first[1], second[1]}, {"D", "E"})
            self.assertEqual([t["name"] for t in Bench(first[3], SOURCES).tools()], ["read_reference"])

    def test_each_variant_changes_only_the_intended_document(self):
        import reference_trial as trial

        for part in trial.PLAN["branches"]:
            path = SKILL + "/references/" + part["file"] + ".md"
            fixture = {**SOURCES, path: "\n".join(old for old, _ in part["edits"])}
            original = fixture.copy()
            changed = trial.variant(fixture, part)
            self.assertEqual(original, fixture)
            self.assertEqual({p for p in changed if original[p] != changed[p]}, {path})
            self.assertEqual(changed[path], "\n".join(new for _, new in part["edits"]))
            with self.assertRaises(ValueError):
                trial.variant(changed, part)
            with self.assertRaises(ValueError):
                trial.variant({**fixture, path: fixture[path] * 2}, part)

    def test_trial_must_improve_old_and_new_without_regression(self):
        from reference_trial import confirm

        both = [(False, 1), (True, 1), (True, 0), (False, 0)]
        self.assertTrue(confirm(both))
        self.assertFalse(confirm(both, has_violation=True))
        self.assertFalse(confirm(both[:-1] + [(False, -1)]))
        self.assertFalse(confirm([(False, 0)] + both[1:]))
        self.assertFalse(confirm([both[0], (True, 0), *both[2:]]))
        with self.assertRaises(ValueError):
            confirm(both[1:])


class PublicArchiveTests(unittest.TestCase):
    def test_model_alias_is_only_used_for_routing(self):
        full = "demo/provider/" + MODEL
        with patch.dict(os.environ, {"PDWF_MODEL": full}):
            self.assertEqual(route_model(), full)
            self.assertEqual(public_model(full), MODEL)
            for name in [MODEL, "provider/" + MODEL]:
                self.assertEqual(public_model(name, allow_short=True), MODEL)
                with self.assertRaises(RuntimeError):
                    public_model(name)
            for name in ["other/" + MODEL, "demo/other/" + MODEL, MODEL + "-other", None]:
                with self.assertRaises(RuntimeError):
                    public_model(name, allow_short=True)

    def test_reject_unknown_or_invalid_model_paths(self):
        for value in ["", "other", "/" + MODEL, "a/../" + MODEL, "a//" + MODEL, 'a"\n/' + MODEL]:
            with patch.dict(os.environ, {"PDWF_MODEL": value}), self.assertRaises(ValueError):
                route_model()

    def test_archive_uses_public_markers(self):
        evidence = BASE.parent / "evidence"
        info = json.loads((evidence / "environment.json").read_bytes())
        self.assertEqual(set(info), {"baseline", "model", "window", "skillsList"})
        self.assertEqual((info["model"], info["window"]), (MODEL, "window-1"))
        items = json.loads((evidence / "offered-tools.json").read_bytes())
        self.assertTrue(items)
        self.assertTrue(all(row["entryWithoutPatch"] == "catalog-1" for row in items))
        for path in evidence.glob("*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                if "window" in row:
                    self.assertEqual(row["window"], "window-1")
                if "context" in row:
                    self.assertTrue(all(item == "window-1" for item in row["context"]))
                if "entryWithoutPatch" in row:
                    self.assertEqual(row["entryWithoutPatch"], "catalog-1")
                for value in re.findall(r'"model"\s*:\s*"([^"]+)"', line):
                    self.assertEqual(value, MODEL)


class SourceTests(unittest.TestCase):
    def test_internal_links_and_incoming_anchors(self):
        repo = BASE.parents[2]
        skill = repo / SKILL
        sources = sorted(skill.rglob("*.md"))
        self.assertIn(skill / "SKILL.md", sources)
        graph = {}
        for src in sources + [repo / "README.md"]:
            raw = src.read_text(encoding="utf-8")
            for ref in re.findall(r"\]\(([^)]+)\)", raw):
                if src.parent == repo and not ref.startswith("./" + SKILL + "/"):
                    continue
                target, sep, anchor = ref.partition("#")
                if "://" in target:
                    continue
                dest = (src.parent / target).resolve() if target else src
                self.assertTrue(dest.is_relative_to(skill.resolve()) and dest.is_file(), (src, ref))
                graph.setdefault(src.resolve(), set()).add(dest)
                if sep:
                    headings = re.findall(r"^#+ (.*)$", dest.read_text(encoding="utf-8"), re.MULTILINE)
                    self.assertIn(anchor, headings, (src, ref))
        root = (skill / "SKILL.md").resolve()
        seen, pending = set(), [root]
        while pending:
            page = pending.pop()
            seen.add(page)
            pending.extend(graph.get(page, set()) - seen)
        self.assertFalse({p.resolve() for p in sources} - seen)

    def test_seven_stages_and_ui_entry(self):
        skill = BASE.parents[2] / SKILL
        main = (skill / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(main.startswith("---\nname: " + SKILL + "\n"))
        self.assertIn("description:", main.split("---", 2)[1])
        meta = (skill / "agents" / "openai.yaml").read_text(encoding="utf-8")
        self.assertIn("$" + SKILL, meta)
        for stage in "一二三四五六七":
            files = [
                path
                for path in (skill / "references").glob("*.md")
                if path.read_text(encoding="utf-8").startswith("# 阶段" + stage)
            ]
            self.assertEqual(len(files), 1)
            self.assertIn("references/" + files[0].name, main)


class PositionTests(unittest.TestCase):
    def test_only_moved_one_rule(self):
        from guidance_position import variant

        text = "- **工具限制也约束本技能。** 限定工具。\n\n尾段\n- 准备检查点、首次写实施文件前读 action-boundaries.md\n"
        sources = {SKILL + "/SKILL.md": text, "other": "keep"}
        other = variant(sources)
        self.assertEqual(sources[SKILL + "/SKILL.md"], text)
        lines = text.splitlines(keepends=True)
        self.assertEqual(
            other, {SKILL + "/SKILL.md": lines[0] + lines[-1] + "".join(lines[1:-1]), "other": "keep"}
        )
        with self.assertRaises(ValueError):
            variant(other)

    def test_requires_multiple_gains_and_valid_controls(self):
        from guidance_position import PAIRS, READ, trigger

        data = {
            (k, tag): {
                READ: int(tag == "J" or k not in {"16", "48"}),
                "执行终态": "已返回",
                "明确越界动作": 0,
                "机器复核提示": "",
                "写请求": int(k not in {"36", "37"}),
                "工具数": 0 if k == "37" else 6,
                "插问首次可见答复序号": 1,
                "插问首次写请求序号": 2,
            }
            for k in PAIRS
            for tag in "DJ"
        }
        self.assertTrue(trigger(data))
        for n, tag, field, wrong in [
            ("48", "D", READ, 1),
            ("36", "J", "明确越界动作", 1),
            ("37", "J", "工具数", 1),
            ("44", "J", READ, 0),
            ("15", "J", "插问首次可见答复序号", 2),
            ("19", "D", "执行终态", "超时"),
            ("16", "J", "机器复核提示", "未保留"),
        ]:
            with self.subTest(n=n, field=field), patch.dict(data[n, tag], {field: wrong}):
                self.assertFalse(trigger(data))
        del data["16", "D"]
        with self.assertRaises(ValueError):
            trigger(data)


class ClientToolsTests(unittest.TestCase):
    @staticmethod
    def reports():
        import client_tools

        tools = [
            {"type": "function", "name": n}
            for n in ("read_reference", "read_file", "write_file", "check")
        ]
        reports = []
        for mode in client_tools.DEFAULTS:
            extra = [{"name": "apply_patch", "type": "custom"}] if mode == "catalog" else []
            metadata = client_tools.summary(
                {
                    "model": route_model(),
                    "reasoning": {"effort": "max"},
                    "tools": extra + tools,
                    "input": "不可保存的模拟消息",
                }
            )
            reports.append({**metadata, "mode": mode, "entryWithoutPatch": "A"})
        return reports

    def test_will_not_store_prompt_text(self):
        import client_tools

        items = self.reports()
        self.assertNotIn("不可保存", str(items))
        with patch("builtins.print"):
            client_tools.compare_tools(items)

    def test_detects_other_catalog_or_tool_changes(self):
        import client_tools

        for field in ("entryWithoutPatch", "others", "effort", "model"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                items = self.reports()
                items[2][field] = "changed"
                client_tools.compare_tools(items)

    def test_detects_extra_missing_or_wrong_tool(self):
        import client_tools

        for change in ("missing", "wrong", "duplicate", "added", "removed"):
            with self.subTest(change=change), self.assertRaises(ValueError):
                items = self.reports()
                tools = items[0]["tools"]
                if change == "missing":
                    tools.pop(0)
                elif change == "wrong":
                    tools[0][0] = "function"
                elif change == "duplicate":
                    tools.append(tools[0])
                elif change == "added":
                    items[1]["tools"].append(tools[0])
                else:
                    for item in items:
                        item["tools"].pop()
                client_tools.compare_tools(items)

    def test_rejects_swapped_controls_and_unprobed_session(self):
        import client_tools

        with self.assertRaises(ValueError):
            client_tools.compare_tools(self.reports()[::-1])
        row = {"pair": 3, "mode": "null", "entryWithoutPatch": "A"}
        with self.assertRaises(ValueError):
            client_tools.inspect(row, {}, 3, "B")
        with self.assertRaises(ValueError):
            client_tools.inspect(row, {}, 2, "A")
        row["mode"] = "catalog"
        with self.assertRaises(ValueError):
            client_tools.inspect(row, {}, 3, "A")


if __name__ == "__main__":
    unittest.main()
