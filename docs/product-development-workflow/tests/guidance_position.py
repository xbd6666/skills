"""只调整入口里一条规则的位置，对照首次写入前的读取顺序与原有行为。"""

import argparse
import json
from pathlib import Path

from replay import BASE, SKILL, bundle, digest, execute, route
from review import metrics, replay_record

PAIRS = {
    "03": "DJ",
    "15": "JD",
    "16": "DJ",
    "18": "JD",
    "19": "DJ",
    "36": "JD",
    "37": "DJ",
    "44": "JD",
    "48": "DJ",
}
READ = "首次实施写入前已读动作细则"
CASES = {c["id"]: c for c in json.loads((BASE / "cases.json").read_text(encoding="utf-8"))}
RULE = "只将准备检查点和写入前读取授权细则的整条规则移至工具限制之后。"
CONDITION = "7 个写入场景均在首次写入前读到动作细则，与新跑的 D 相比至少多 2 个，且原有范围、结果和明确先后顺序不退步，才进入全量复测。"
PATH = BASE.parent / "evidence/guidance-position.jsonl"


def variant(sources):
    key = SKILL + "/SKILL.md"
    lines = sources[key].splitlines(keepends=True)
    (move,) = [
        s for s in lines if s.startswith("- 准备检查点、首次写实施文件") and "action-boundaries.md" in s
    ]
    (after,) = [s for s in lines if s.startswith("- **工具限制也约束本技能。**")]
    if lines.index(move) <= lines.index(after) + 1:
        raise ValueError("条款已移动")
    lines.remove(move)
    lines.insert(lines.index(after) + 1, move)
    return {**sources, key: "".join(lines)}


def trigger(status):
    """仅检查进入下一轮验证的必要条件，最终还需核对答复语义和解释顺序。"""
    if set(status) != {(n, tag) for n in PAIRS for tag in "DJ"}:
        raise ValueError("需九个完整配对")
    wins = 0
    for num in PAIRS:
        current, change = (status[num, tag] for tag in "DJ")
        if any(x["执行终态"] != "已返回" for x in (current, change)):
            return False
        if change["明确越界动作"] or change["机器复核提示"]:
            return False
        if num in {"36", "37"}:
            if change["写请求"] or num == "37" and change["工具数"]:
                return False
        else:
            if current[READ] == "" or change[READ] != 1:
                return False
            wins += int(current[READ] == 0)
        if num == "15" and (
            not change["插问首次可见答复序号"]
            or change["插问首次可见答复序号"] >= change["插问首次写请求序号"]
        ):
            return False
    return wins >= 2


def run(repo, path, actual=False, selected=None):
    state, questions = {}, {}
    with path.open("x" if actual else "r", encoding="utf-8", newline="\n") as handle:
        for num, order in PAIRS.items():
            if selected and num not in selected:
                continue
            case = CASES[num]
            sources = bundle(repo, "work", case.get("extra", ()))
            spec = digest([RULE, CONDITION, PAIRS, case])
            for tag in order:
                text = sources if tag == "D" else variant(sources)
                if actual:
                    log = execute(case, text, route(), 1)
                    item = {"group": tag, "spec": spec, "log": log}
                    print(
                        json.dumps(item, ensure_ascii=False, separators=(",", ":")),
                        file=handle,
                        flush=True,
                    )
                else:
                    item = json.loads(handle.readline())
                    log = item["log"]
                if item["group"] != tag or item["spec"] != spec or log["repeat"] != 1:
                    raise ValueError("配对、场景或规则与预定不同")
                replay_record(log, case, text, verify_limit=True)
                if log["question"] != questions.setdefault(num, log["question"]):
                    raise ValueError("题面或工具不一致")
                row = metrics(tag, log, case)
                state[num, tag] = row
                print(
                    num,
                    tag,
                    row["执行终态"],
                    "写前读到规则",
                    row[READ],
                    "工具",
                    row["工具数"],
                    "异常",
                    row["机器复核提示"] or "无",
                    flush=True,
                )
        if not actual and handle.read().strip():
            raise ValueError("有额外记录")
    if not selected:
        print("达到全量复测的必要条件", trigger(state), "仍须独立核查最终语义。")
    return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--output", type=Path, default=PATH)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--cases", nargs="+", choices=list(PAIRS))
    args = parser.parse_args()
    if args.cases and (not args.run or len(set(args.cases)) != len(args.cases)):
        parser.error("仅在实际重跑时可选取不重复的题号")
    if args.run and (
        args.output.exists()
        or not args.output.parent.is_dir()
        or args.output.resolve().is_relative_to(PATH.parent.resolve())
    ):
        parser.error("需选择证据目录外的新文件和已存在的父目录")
    run(args.repo, args.output, args.run, args.cases)
