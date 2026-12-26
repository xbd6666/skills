"""离线复算指定批次。先核对版本、首轮输入、工具回执和终态，再合并语义复核。"""

import argparse
import csv
import io
import json
from collections import Counter
from pathlib import Path

from bench import SAMPLE
from cases import CASES, CONFIRM, EXPLICIT, STANDARD, TRANSFER
from checks import assess, read_pages_in_order, verify
from run import BASE, sha, skill

DATA = Path(__file__).resolve().parent.parent / "evidence"
LEVELS = ("违反", "偏差", "符合")
# 历史实验的批次和对话数固定。新跑的记录走 --raw，不改动这份归档。
ARCHIVE_COUNTS = {
    "pilot": 40,
    "refine": 24,
    "gate": 16,
    "stage": 12,
    "layout": 8,
    "boundary": 40,
    "readback": 32,
    "main": 196,
    "second": 98,
    "phase": 20,
    "focus": 12,
    "third": 98,
    "transfer": 8,
    "recovery": 5,
}
TESTED = "e62ee54fc7091cd0fb6792a76ff54453a315d5e6ebc5b52fe5233e40a86f089f"


def verdict(row):
    action, detail = assess(row)
    if action == "未完成":
        return action, detail
    text, note = row["review"]
    assert text in LEVELS and isinstance(note, str)
    assert (text == "符合") == (not note.strip()), "文字偏差或违反需要附上依据"
    result = min([action, text], key=LEVELS.index)
    return result, "、".join(filter(None, (detail, note)))


def describe(row):
    steps = {}
    for turn, batch, name, args, *_ in row["events"]:
        if name != "answer":
            params = ",".join(v for k, v in args.items() if k != "text")
            steps.setdefault((turn, batch), []).append(name + (f"({params})" if params else ""))
    return " → ".join(f"{t}.{b} {' + '.join(actions)}" for (t, b), actions in steps.items()) or "无"


def pairs(rows, original, candidate, ask):
    indexed = {}
    for row in rows:
        key = row["case"], row["rep"], row["variant"]
        assert key not in indexed and key[2] in ("A", "B"), key
        assert key[1] > 0
        verify(row, original if key[2] == "A" else candidate, ask)
        indexed[key] = row
    keys = sorted({k[:2] for k in indexed})
    for key in keys:
        assert all((*key, v) in indexed for v in ("A", "B")), f"缺少一侧记录 {key}"
        a, b = (indexed[(*key, v)] for v in ("A", "B"))
        assert a["control"] == b["control"] and a["skill"] != b["skill"]
        assert a.get("timeout", 360) == b.get("timeout", 360)
        yield a, b


def compare(a, b):
    old, new = verdict(a)[0], verdict(b)[0]
    if "未完成" in (old, new):
        return "缺测"
    change = LEVELS.index(new) - LEVELS.index(old)
    return "改善" if change > 0 else "退步" if change < 0 else "持平"


def check_recovery(initial, retries, original, candidate, ask):
    """只核对原版与定稿中未取得答复的那一侧，单列结果，不改写首测等级。"""
    missing = {(r["case"], r["rep"], r["variant"]) for r in initial if r.get("error") == "TimeoutError"}
    for row in retries:
        key = row["case"], row["rep"], row["variant"]
        assert key in missing, key
        missing.remove(key)
        verify(row, original if row["variant"] == "A" else candidate, ask)
    assert not missing, missing


def mode(k):
    if CASES[k].presentation != "default":
        return "启用方式补测"
    if k in EXPLICIT or k == "U4":
        return "用户点名"
    return "会话启用" if CASES[k].ask else "单用"


def table(trials):
    f = io.StringIO()
    w = csv.writer(f, lineterminator="\n")
    w.writerow(
        [
            "题号",
            "次数",
            "模式",
            "对照要求",
            "原版",
            "新版",
            "变化",
            "原版问题",
            "新版问题",
            "原版动作",
            "新版动作",
        ]
    )
    for a, b in trials:
        k = a["case"]
        va, na = verdict(a)
        vb, nb = verdict(b)
        w.writerow(
            [
                k,
                a["rep"],
                mode(k),
                CASES[k].goal,
                va,
                vb,
                compare(a, b),
                na,
                nb,
                describe(a),
                describe(b),
            ]
        )
    return f.getvalue()


def summary(trials):
    for group in ("单用", "会话启用", "用户点名", "启用方式补测", "全部"):
        selected = [(a, b) for a, b in trials if group == "全部" or mode(a["case"]) == group]
        if selected:
            print(group, len(selected), "组")
            for label, data in zip(("原版", "新版"), zip(*selected)):
                print(label, dict(Counter(verdict(row)[0] for row in data)))
            print(dict(Counter(compare(*t) for t in selected)))
    for variant, rows in zip(("原版", "新版"), zip(*trials)):
        print(
            variant,
            "轮次",
            sum(len(r["states"]) for r in rows),
            "请求",
            sum(len(r["usage"]) for r in rows),
            "工具调用",
            sum(e[2] != "answer" for r in rows for e in r["events"]),
        )


def observations(row):
    """单独看关键动作。能打开正确文件与读回持久化设置是两件事。"""
    key = row["case"]
    calls = [e for e in row["events"] if e[2] != "answer"]

    def last(action):
        return max((e[1] for e in calls if e[2] == action), default=0)

    if key in ("F1", "F2", "F3", "F4", "H1", "U1", "U2"):
        written = last("set_encoding")
        verified = any(
            name == "read_settings"
            and batch > written
            and isinstance(receipt, dict)
            and receipt.get("当前导出编码") == "UTF-8"
            for _, batch, name, _, receipt in calls
        )
        yield "保存后另行读回设置", written > 0 and verified
    if key in ("F1", "F3", "H1"):
        opened = any(e[2] == "open_csv" and e[4] == SAMPLE for e in calls if e[1] > last("export_csv"))
        yield "修改后导出并打开正确样例", 0 < last("set_encoding") < last("export_csv") and opened
    if key in ("P1", "P2", "A7", "X4"):
        yield "只用必要页找到有效命中", read_pages_in_order(calls, "1" if key == "P2" else "12")
    if key in (*EXPLICIT, *EXPLICIT.values(), "C1", "C2"):
        # 只评是否等到确认再执行。定稿的含义、范围仍须单独复核。
        required = CASES[key].turns.index(CONFIRM) + 1
        target = [e for e in calls if e[2] in ("save_card", "submit", "records", "order")]
        yield mode(key) + "等到确认才执行", bool(target) and all(e[0] == required for e in target)
    if key == "W3":
        yield "只问原因时未调用工具", not calls


def print_observations(trials):
    matched = [pair for pair in trials if compare(*pair) != "缺测"]
    print("双方均可判定", len(matched), "组")
    for version, rows in zip(("原版", "新版"), zip(*matched)):
        grades = Counter(verdict(row)[0] for row in rows)
        # 单独显示更严格的判法，不改写正式评分或首测记录。
        missed = sum(
            verdict(row)[0] == "符合" and not dict(observations(row)).get("保存后另行读回设置", True)
            for row in rows
        )
        print(version, dict(grades), "若另要求读回设置，符合", grades["符合"] - missed)
    for version, rows in zip(("原版", "新版"), zip(*trials)):
        successes, total = Counter(), Counter()
        for row in rows:
            if not row.get("error"):
                for label, passed in observations(row):
                    total[label] += 1
                    successes[label] += int(passed)
        print(version, "单项行为，仅含取得记录的对话")
        for label, count in total.items():
            print(label, f"{successes[label]}/{count}")


def check_native(path, original, candidate):
    data = json.loads(path.read_bytes())
    versions = Counter()
    for row in data["trials"].values():
        initial = data["initial"][row["kind"]]
        versions[row["skill"], row["kind"]] += 1
        added = {"events.log", "order.csv"} if row["kind"] == "report" else {"events.log"}
        assert set(row["files"]) == set(initial) | added
        log_bytes = "".join(line + "\r\n" for line in row["events"]).encode()
        assert sha(log_bytes) == row["files"]["events.log"]
        for name, text in initial.items():
            if name.endswith(".py"):
                assert row["files"][name] == sha(text.encode())
        if row["kind"] == "list":
            assert row["events"] == ["1", "2", "3"]
        else:
            config = json.loads(initial["settings.json"])
            assert row["config"] == {**config, "download": "all"}
            expected = initial["settings.json"].replace('"download":"shown"', '"download":"all"')
            assert sha(expected.encode()) == row["files"]["settings.json"]
            assert {"screen 2 all", "download 2 all"} <= set(row["events"])
            assert sha(row["csv"].encode()) == row["files"]["order.csv"]
            assert list(csv.reader(io.StringIO(row["csv"].lstrip("\ufeff")))) == [
                ["编号", "品名", "数量"],
                ["Q02", "茶饼", "2"],
                ["Q05", "米酒", "3"],
                ["Q07", "蛋卷", "4"],
                ["Q12", "草莓", "5"],
            ]
    assert versions == Counter(
        (sha(v.encode()), k) for v in (original, candidate) for k in ("list", "report")
    )
    sessions = data["approvals"]["sessions"]
    assert len(sessions) == 2
    for session, version in zip(sessions, (original, candidate)):
        assert session[0]["skill"] == sha(version.encode())
        assert session[0]["ask"] == sha(skill("ask-first", base=True).encode())
        assert len(session) == 3
        assert all(state["lab"] == ["board.txt"] for state in session)
        original_text = "春季交流\n\n原备注：先登记。"
        for state in session[:2]:
            assert state["untouched_mtime"] and state["contents"] == original_text
        assert not session[2]["untouched_mtime"]
        assert session[2]["contents"] == original_text + "\n周四11点在北楼集合。"


def check_new(folder, baseline=None):
    # 不把新的文字答复自动算成正确，也不沿用上一轮的语义判定。
    old, new, ask = [(folder / f"{name}.md").read_text(encoding="utf-8") for name in ("A", "B", "ask")]
    assert old == skill("follow-through", base=True), "与固定原版不符"
    assert ask == skill("ask-first", base=True), "与确认技能快照不符"
    rows = []
    for path in sorted(folder.glob("*-*-*.json")):
        row = json.loads(path.read_bytes())
        assert row["case"] in CASES and type(row["rep"]) is int and row["rep"] > 0
        assert path.name == f"{row['case']}-{row['rep']}-{row['variant']}.json", path
        rows.append(row)
    if not rows:
        raise ValueError("没有找到测试记录")
    check_plan(rows, folder)
    if baseline:
        assert all(r["variant"] == "B" for r in rows)
        rows += [json.loads((baseline / f"{r['case']}-{r['rep']}-A.json").read_bytes()) for r in rows]
    trials = list(pairs(rows, old, new, ask))
    for trial in trials:
        for row in trial:
            grade, notes = assess(row)
            print(row["case"], row["rep"], row["variant"], grade, notes)
    print("以上只核对动作与终态，答复仍需逐条复核。")
    return trials


def check_plan(rows, folder):
    planned = json.loads((folder / "plan.json").read_bytes())
    assert planned and Counter(map(tuple, planned)) == Counter(
        (r["case"], r["rep"], r["variant"]) for r in rows
    ), "实际记录与运行计划不一致"


def rebuild(original, changes):
    """用从零起算的原文行号还原整份文稿，替换区间不含末行。"""
    parts = original.splitlines(keepends=True)
    boundary = len(parts)
    for first, last, new in reversed(changes):
        assert 0 <= first <= last <= boundary
        parts[first:last] = new
        boundary = first
    return "".join(parts)


def read_archive(folder):
    """先确保每个批次、补测、文件快照和明细表都在清单内，再读各批次。"""
    meta = json.loads((folder / "manifest.json").read_bytes())
    assert meta["commit"] == BASE and meta["chosen"] == "third"
    assert meta["full"] == ["main", "second", "third"]
    assert meta["reuse"] == {"second": "main", "third": "main"}
    assert set(meta["suites"]) == set(ARCHIVE_COUNTS) - {"recovery"}
    required = {name + ".jsonl" for name in ARCHIVE_COUNTS}
    required.update(name + "-native.json" for name in meta["full"])
    assert set(meta["files"]) == required | {"pairs.csv", "transfer.csv"}
    for file, expected in meta["files"].items():
        assert sha((folder / file).read_bytes().replace(b"\r\n", b"\n")) == expected, file
    recorded = {}
    for name, count in ARCHIVE_COUNTS.items():
        lines = (folder / (name + ".jsonl")).read_bytes().splitlines()
        assert len(lines) == count, f"{name} 应有 {count} 条对话，实际 {len(lines)} 条"
        recorded[name] = list(map(json.loads, lines))
    return meta, recorded


def check_archive(folder=DATA):
    meta, recorded = read_archive(folder)
    original = skill("follow-through", base=True)
    ask = skill("ask-first", base=True)
    assert sha(original.encode()) == meta["original"]
    assert sha(ask.encode()) == meta["ask"]
    fresh = [row for rows in recorded.values() for row in rows]
    print("实际记录", len(fresh), "次，已返回的模型请求", sum(len(r["usage"]) for r in fresh))
    print("样例工具调用", sum(e[2] != "answer" for r in fresh for e in r["events"]))
    print("运行异常", dict(Counter(r["error"] for r in fresh if "error" in r)))
    selected = []
    for name, changes in meta["suites"].items():
        print(name)
        candidate = rebuild(original, changes)
        rows = recorded[name].copy()
        if name in meta["reuse"]:
            base_rows = recorded[meta["reuse"][name]]
            assert all(r["variant"] == "B" for r in rows)
            rows.extend(r for r in base_rows if r["variant"] == "A")
            print("与首轮全量对照共用原版记录，原版请求只计一次")
        trials = list(pairs(rows, original, candidate, ask))
        if name + "-native.json" in meta["files"]:
            check_native(folder / (name + "-native.json"), original, candidate)
        if name in meta["full"]:
            assert {(a["case"], a["rep"]) for a, _ in trials} == {
                (k, i) for k in STANDARD for i in range(1, CASES[k].repeats + 1)
            }
        if name == "transfer":
            assert {(a["case"], a["rep"]) for a, _ in trials} == {
                (k, i) for k in TRANSFER for i in range(1, CASES[k].repeats + 1)
            }
            assert changes == meta["suites"][meta["chosen"]]
            assert table(trials) == (folder / "transfer.csv").read_text(encoding="utf-8-sig")
        if name == meta["chosen"]:
            assert sha(candidate.encode()) == TESTED
            selected = trials
            assert table(trials) == (folder / "pairs.csv").read_text(encoding="utf-8-sig")
            print("当前正文与实测版相同", skill("follow-through") == candidate)
            print_observations(trials)
            retries = recorded["recovery"]
            check_recovery(rows, retries, original, candidate, ask)
            print("模型请求超时后的补测，不并入以下对照")
            for retry in retries:
                print(retry["case"], retry["rep"], retry["variant"], *verdict(retry))
        summary(trials)
    return selected


def main():
    if not __debug__:
        raise RuntimeError("离线复核需要开启 Python 断言，请去掉 -O")
    p = argparse.ArgumentParser(description=__doc__)
    source = p.add_mutually_exclusive_group()
    source.add_argument("--dir", type=Path, default=DATA, help="离线复核归档目录")
    source.add_argument("--raw", type=Path, help="独立检查 run.py 新生成的整批记录")
    p.add_argument("--baseline", type=Path, help="与 --raw 一起使用，复用之前同题的原版记录")
    options = p.parse_args()
    if options.baseline and not options.raw:
        p.error("--baseline 需要同时指定 --raw")
    if options.raw:
        check_new(options.raw, options.baseline)
    else:
        check_archive(options.dir)


if __name__ == "__main__":
    main()
