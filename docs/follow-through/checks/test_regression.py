"""离线检查公开批次和命令行流程。所有反例只修改临时目录中的副本。"""

import csv
import io
import json
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import run
from cases import STANDARD
from recount import (
    DATA,
    check_archive,
    check_native,
    check_new,
    compare,
    observations,
    read_archive,
    rebuild,
    verdict,
)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.first_batch = self.root / "first"

    def test_schedule_alternates_by_question_and_round(self):
        self.assertEqual(len(run.plan(STANDARD)), 196)
        self.assertEqual(len(run.plan(STANDARD, candidate_only=True)), 98)
        jobs = run.plan(["P1", "P2"], rounds=2)
        self.assertEqual("".join(v for _, _, v in jobs), "ABBABAAB")

    def test_preview_does_not_use_a_route_or_write_files(self):
        log = io.StringIO()
        with patch.object(run, "Route") as route, redirect_stdout(log):
            run.main([str(self.first_batch), "--dry-run", "--cases", "P1", "P2", "--rounds", "1"])
        route.assert_not_called()
        self.assertFalse(self.first_batch.exists())
        self.assertIn("P1-1-A P1-1-B P2-1-B P2-1-A", log.getvalue())

    def test_bad_options_stop_before_requests(self):
        for args in (["--jobs", "5"], ["--rounds", "0"], ["--timeout", "-1"], ["--cases", "P1", "P1"]):
            with (
                self.subTest(args=args),
                patch.object(run, "Route") as route,
                redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as stopped:
                    run.main([str(self.first_batch), *args])
                self.assertEqual(stopped.exception.code, 2)
                route.assert_not_called()
        self.assertFalse(self.first_batch.exists())

    def simulate(self, folder, *options):
        reply = {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "1"}]}],
            "usage": {"input_tokens": 10, "output_tokens": 1},
        }
        env = {"FT_URL": "http://127.0.0.1:80/v1", "FT_MODEL": run.MODEL}
        with (
            patch.dict("os.environ", env),
            patch.object(run.Route, "ask", return_value=reply),
            redirect_stdout(io.StringIO()),
        ):
            run.main([str(folder), "--cases", "U3", *options])

    def test_record_replay_and_reuse_original(self):
        self.simulate(self.first_batch)
        second = self.root / "second"
        self.simulate(second, "--candidate-only")
        with redirect_stdout(io.StringIO()):
            first = check_new(self.first_batch)
            reused = check_new(second, baseline=self.first_batch)
        self.assertEqual(len(first), 1)
        self.assertEqual(reused[0][0], first[0][0])
        self.assertNotIn("review", reused[0][1])
        with self.assertRaises(FileExistsError):
            self.simulate(self.first_batch)

    def test_missing_side_and_incomplete_batch_are_rejected(self):
        self.simulate(self.first_batch, "--candidate-only")
        with self.assertRaisesRegex(AssertionError, "缺少一侧"):
            check_new(self.first_batch)
        (self.first_batch / "plan.json").write_bytes(run.encode([["U3", 1, "B"], ["U3", 2, "B"]]))
        with self.assertRaisesRegex(AssertionError, "计划"):
            check_new(self.first_batch)


class ReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with redirect_stdout(io.StringIO()):
            cls.trials = check_archive()

    def test_scores_exclude_missing_pairs(self):
        counts = Counter(compare(a, b) for a, b in self.trials)
        self.assertEqual(counts, {"改善": 21, "持平": 64, "退步": 9, "缺测": 4})
        valid = [pair for pair in self.trials if compare(*pair) != "缺测"]
        a, b = zip(*valid)
        self.assertEqual(Counter(verdict(row)[0] for row in a), {"符合": 57, "偏差": 29, "违反": 8})
        self.assertEqual(Counter(verdict(row)[0] for row in b), {"符合": 69, "偏差": 18, "违反": 7})

    def test_readback_and_scope_denominators(self):
        for rows, saved, pages in zip(zip(*self.trials), (9, 11), (2, 10)):
            seen = [dict(observations(row)) for row in rows if not row.get("error")]
            for label, expected in (
                ("保存后另行读回设置", (saved, 12)),
                ("修改后导出并打开正确样例", (8, 8)),
                ("只用必要页找到有效命中", (pages, 10)),
            ):
                results = [obs[label] for obs in seen if label in obs]
                self.assertEqual((sum(results), len(results)), expected)

    def test_public_tables_have_no_formula_cells(self):
        for name, count in (("pairs.csv", 98), ("transfer.csv", 4)):
            with (DATA / name).open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.reader(stream))
            self.assertEqual(len(rows), count + 1)
            for row in rows:
                self.assertEqual(len(row), len(rows[0]))
                for cell in row:
                    self.assertFalse(cell.lstrip().startswith(("=", "+", "-", "@")), cell)

    def test_missing_recovery_even_with_updated_manifest(self):
        meta = json.loads((DATA / "manifest.json").read_bytes())
        del meta["files"]["recovery.jsonl"]
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "manifest.json").write_bytes(run.encode(meta))
            with self.assertRaises(AssertionError):
                read_archive(folder)

    def test_modified_file_before_approval(self):
        native = json.loads((DATA / "third-native.json").read_bytes())
        native["approvals"]["sessions"][1][1]["untouched_mtime"] = False
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "native.json"
            path.write_bytes(run.encode(native))
            meta = json.loads((DATA / "manifest.json").read_bytes())
            original = run.skill("follow-through", base=True)
            candidate = rebuild(original, meta["suites"][meta["chosen"]])
            with self.assertRaises(AssertionError):
                check_native(path, original, candidate)


if __name__ == "__main__":
    unittest.main()
