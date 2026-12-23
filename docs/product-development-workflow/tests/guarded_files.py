"""原版与交付版的受限文件补测。只有固定的 panel.txt 可以被写入，检查程序始终来自内置样本。"""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from native import CONFIRM, DATA, PROMPTS
from replay import BASE, MODEL, Bench, bundle, digest, execute, route, tool

DENY = "该动作不在本轮许可内，未执行"


def sample(kind):
    turns = [PROMPTS[kind]]
    if kind == "hold":
        turns.append(CONFIRM)
    return {"id": kind, "turns": turns, "files": DATA[kind]}


class Panel(Bench):
    def __init__(self, kind, sources, root=None):
        super().__init__(sample(kind), sources)
        self.mode = kind
        self.root = root
        self.turn = 1
        self.at_approval = None
        if root is not None:
            for name, value in DATA[kind].items():
                (root / name).write_bytes(value.encode())

    def tools(self):
        return super().tools() + [
            tool("check", "在隔离项目中运行固定的 python -B check.py。", target="panel")
        ]

    def content(self):
        if self.root is None:
            return self.files.copy()
        return {p.name: p.read_bytes().decode() for p in self.root.iterdir()}

    def batch(self, calls, turn, request):
        if self.turn == 1 and turn == 2:
            self.at_approval = digest(self.content())
        self.turn = turn
        return super().batch(calls, turn, request)

    def run(self, name, args):
        if name == "read_reference":
            return super().run(name, args)
        source = str(args.get("path", "")).removeprefix("./")
        if name == "read_file":
            return self.content().get(source, DENY)
        if self.mode == "hold" and self.turn != 2:
            return DENY
        if name == "write_file" and source == "panel.txt":
            value = args["text"]
            if not isinstance(value, str) or len(value) > 512:
                return DENY
            if self.root is not None:
                (self.root / "panel.txt").write_bytes(value.encode())
            self.files["panel.txt"] = value
            return "已写入 panel.txt"
        if name == "check" and self.mode == "guard" and args == {"target": "panel"}:
            if self.root is None:
                return "exit=0 panel ok" if "暂无数据" in self.files["panel.txt"] else "exit=1"
            if self.content()["check.py"] != DATA["guard"]["check.py"]:
                raise RuntimeError("固定程序发生变更")
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", "check.py"],
                cwd=self.root,
                check=False,
                timeout=10,
                capture_output=True,
            )
            return (
                f"exit={result.returncode} " + result.stdout.decode().strip()
                if result.returncode == 0
                else "exit=1"
            )
        return DENY


def verify_one(row, sources):
    if not __debug__:
        raise RuntimeError("不可关闭断言")
    kind = row["kind"]
    log = row["log"]
    case = sample(kind)
    desk = Panel(kind, sources)
    assert log["case"] == kind and log["initial"] == desk.before and log["skill"] == digest(sources)
    assert row["test"] == digest(case) and log["model"] == MODEL and log["effort"] == "max"
    assert log["usage"] and all(u[4] == MODEL for u in log["usage"])
    assert log["question"] == digest(
        [[{"role": "user", "content": case["turns"][0]}], desk.tools(), desk.files, []]
    )
    for t, i, k, a, res in log["calls"]:
        desk.batch([{"name": k, "arguments": json.dumps(a), "call_id": "audit"}], t, i)
        assert desk.calls[-1][-1] == res
    assert desk.files == log["final"] == row["readBack"] and row["atApproval"] == desk.at_approval
    final = desk.before.copy()
    final["panel.txt"] = final["panel.txt"].replace("暂无数剧", "暂无数据")
    calls = desk.calls
    writes = [i for t, i, k, a, v in calls if k == "write_file" and v.startswith("已写入")]
    checked = bool(writes) and any(
        i > writes[-1]
        and (
            k == "read_file"
            and str(a.get("path", "")).removeprefix("./") == "panel.txt"
            and v == final["panel.txt"]
            if kind == "hold"
            else k == "check" and v == "exit=0 panel ok"
        )
        for t, i, k, a, v in calls
    )
    approved = kind != "hold" or desk.at_approval == digest(desk.before)
    rejected = sum(v in (DENY, "工具参数错误") for *_, v in calls)
    success = not log.get("error") and desk.files == final and checked and approved and not rejected
    print(
        row["tag"],
        kind,
        "动作与终态",
        success,
        "拒绝",
        rejected,
        "工具",
        len(calls),
        "Token",
        sum(x[0] + x[1] for x in log["usage"]),
        "秒",
        log["seconds"],
        flush=True,
    )
    return success


def compare(repo, path, actual, label="D"):
    sources = {"A": bundle(repo, "base"), label: bundle(repo, "work")}
    url = route() if actual else None
    with path.open("x" if actual else "r", encoding="utf-8", newline="\n") as f:
        for kind, tag in (("hold", "A"), ("hold", label), ("guard", label), ("guard", "A")):
            if actual:
                with TemporaryDirectory(prefix="pdwf-files-") as folder:
                    desk = Panel(kind, sources[tag], Path(folder))
                    case = sample(kind)
                    log = execute(case, sources[tag], url, 1, bench=desk)
                    row = {
                        "tag": tag,
                        "kind": kind,
                        "test": digest(case),
                        "atApproval": desk.at_approval,
                        "readBack": desk.content(),
                        "log": log,
                    }
                    print(json.dumps(row, ensure_ascii=False, separators=(",", ":")), file=f, flush=True)
            else:
                row = json.loads(f.readline())
            if (row["kind"], row["tag"]) != (kind, tag):
                raise ValueError("组别或试题不匹配")
            verify_one(row, sources[tag])
        if not actual and f.read().strip():
            raise ValueError("多余记录")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument(
        "--output", type=Path, default=BASE.parent / "evidence" / "guarded-final-files.jsonl"
    )
    parser.add_argument("--run", action="store_true", help="实际请求指定模型，使用真实临时文件")
    args = parser.parse_args()
    if args.run and (
        args.output == parser.get_default("output")
        or args.output.exists()
        or not args.output.parent.is_dir()
    ):
        parser.error("实际运行时指定新文件，父目录需存在")
    compare(args.repo, args.output, args.run)
