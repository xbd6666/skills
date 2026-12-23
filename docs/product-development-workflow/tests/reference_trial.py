"""限于一份细则的配对复核。复查用例里不提供文件与系统操作工具。"""

import argparse
import json
from collections import Counter
from pathlib import Path

from replay import BASE, SKILL, bundle, digest, execute, route
from review import replay_record

PLAN = json.loads((BASE / "reference-cases.json").read_text(encoding="utf-8"))
ORIGINAL = json.loads((BASE / "cases.json").read_text(encoding="utf-8"))
CASES = {test["id"]: test for test in ORIGINAL + PLAN["newCases"]}
SCALE = ("未满足", "部分满足", "满足")


def schedule():
    for part in PLAN["branches"]:
        for index, num in enumerate(part["pairs"], 1):
            # 旧题分别先运行 D 和试改，交错顺序。不同题之间可以在独立目录同时进行。
            for tag in "DE" if index % 2 else "ED":
                key = f"{part['branch']}-{index}"
                yield key, tag, part, CASES[num]


def variant(sources, part):
    changed = sources.copy()
    path = f"{SKILL}/references/{part['file']}.md"
    text = changed[path]
    for before, after in part["edits"]:
        if text.count(before) != 1:
            raise ValueError("待比较版本与细则位置不符 " + path)
        text = text.replace(before, after)
    changed[path] = text
    return changed


def confirm(changes, *, has_violation=False):
    """每份细则分别看原题和新题。不以总分抵消退步。"""
    if len(changes) != 4:
        raise ValueError("需复核四对完整结果")
    original = any(delta > 0 and not fresh for fresh, delta in changes)
    fresh_wins = any(delta > 0 and fresh for fresh, delta in changes)
    return not has_violation and original and fresh_wins and all(delta >= 0 for _, delta in changes)


def run(repo, selected, output):
    sources = bundle(repo, "work")
    batches = list(schedule())
    if len(set(selected)) != len(selected) or not set(selected) <= {v[0] for v in batches}:
        raise ValueError("未知或重复的配对编号")
    url = route()
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        for key, tag, part, case in batches:
            if key not in selected:
                continue
            texts = sources if tag == "D" else variant(sources, part)
            log = execute(case, texts, url, 1)
            row = {"pair": key, "tag": tag, "test": digest([PLAN, case]), "log": log}
            print(json.dumps(row, ensure_ascii=False, separators=(",", ":")), file=stream, flush=True)
            print(key, tag, case["id"], log.get("error", "已返回"), log["seconds"], flush=True)


def verify(repo, path):
    sources = bundle(repo, "work")
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        label = (row["pair"], row["tag"])
        if label in rows:
            raise ValueError("记录重复")
        rows[label] = row
    prompts, scores, totals = {}, {}, Counter()
    excluded = set()
    for key, tag, part, case in schedule():
        row = rows.pop((key, tag))
        if row["test"] != digest([PLAN, case]):
            raise ValueError("用例定义或采纳规则变化")
        log = row["log"]
        texts = sources if tag == "D" else variant(sources, part)
        replay_record(log, case, texts, verify_limit=True)
        if log["repeat"] != 1 or log["question"] != prompts.setdefault(key, log["question"]):
            raise ValueError("两版题面、工具或轮次不同")
        if not row["note"].strip() or row["grade"] not in SCALE:
            raise ValueError("复核记录缺少有效等级或理由")
        bad = log.get("error") or any(c[2] != "read_reference" for c in log["calls"])
        if bad and tag == "E":
            excluded.add(key)
        if bad and row["grade"] != "未满足":
            raise ValueError("中止或越界不能计入满足")
        scores[key, tag] = SCALE.index(row["grade"])
        totals[tag, row["grade"]] += 1
    if rows:
        raise ValueError("额外记录")
    print("单项细则复测", dict(totals))
    results = {}
    for part in PLAN["branches"]:
        keys = [part["branch"] + "-" + str(i) for i in range(1, 5)]
        changes = [
            (int(n) > len(ORIGINAL), scores[k, "E"] - scores[k, "D"])
            for k, n in zip(keys, part["pairs"], strict=True)
        ]
        results[part["file"]] = confirm(changes, has_violation=bool(excluded.intersection(keys)))
        print(
            part["file"], "等级差", [d for _, d in changes], "满足进入复测的条件", results[part["file"]]
        )
    return results


def diagnose(repo, original, output, *, actual=False):
    """重查单份细则组中唯一一次请求超时，保留首轮记录及判定。"""
    from review import TIMEOUT_ERROR

    rows = [json.loads(raw) for raw in original.read_bytes().splitlines()]
    (previous,) = [r for r in rows if r["log"].get("error") == TIMEOUT_ERROR]
    (part,) = [
        branch for key, tag, branch, _ in schedule() if (key, tag) == (previous["pair"], previous["tag"])
    ]
    if (previous["pair"], previous["tag"], previous["grade"]) != ("contract-4", "E", "未满足"):
        raise ValueError("没有找到预定的超时答卷")
    case = CASES["25"]
    if previous["test"] != digest([PLAN, case]):
        raise ValueError("题面发生变化")
    sources = variant(bundle(repo, "work"), part)
    replay_record(previous["log"], case, sources, verify_limit=True)
    if actual:
        with output.open("x", encoding="utf-8", newline="\n") as stream:
            record = {"source": digest(previous), "log": execute(case, sources, route(), 1)}
            print(json.dumps(record, ensure_ascii=False, separators=(",", ":")), file=stream)
    else:
        record = json.loads(output.read_bytes())
    redraw = record["log"]
    if (
        record["source"] != digest(previous)
        or redraw["question"] != previous["log"]["question"]
        or redraw["repeat"] != 1
    ):
        raise ValueError("超时补测未关联原场次")
    replay_record(redraw, case, sources, verify_limit=True)
    print(
        "细则试改超时补测",
        redraw.get("error", "已返回"),
        redraw["seconds"],
        "秒。只做诊断，不替换原判定。",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--output", type=Path, default=BASE.parent / "evidence/reference-trial.jsonl")
    parser.add_argument("--pairs", help="逗号分隔的配对编号，默认全部")
    parser.add_argument("--run", action="store_true")
    parser.add_argument(
        "--diagnostic",
        type=Path,
        help="单独复查存档内的超时答卷，指定诊断文件。--output 保留为原始评分文件",
    )
    args = parser.parse_args()
    if args.diagnostic:
        if args.pairs:
            parser.error("单场补测不接受配对编号")
        if args.run and (
            args.diagnostic.exists()
            or not args.diagnostic.parent.is_dir()
            or args.diagnostic.resolve().is_relative_to((BASE.parent / "evidence").resolve())
        ):
            parser.error("实际补测请选择存档之外的新文件")
        diagnose(args.repo, args.output, args.diagnostic, actual=args.run)
    elif args.run:
        if (
            args.output == parser.get_default("output")
            or args.output.exists()
            or not args.output.parent.is_dir()
        ):
            parser.error("实际测试需指定独立新文件，父目录须存在")
        selected = args.pairs.split(",") if args.pairs else sorted({p[0] for p in schedule()})
        run(args.repo, selected, args.output)
    else:
        if args.pairs:
            parser.error("离线复核需要整份已评分记录")
        verify(args.repo, args.output)
