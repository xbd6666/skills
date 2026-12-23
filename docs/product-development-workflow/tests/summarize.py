"""从已核对的 CSV 统计对照组。判定沿用逐场复核结果。"""

import argparse
import csv
import json
from collections import Counter
from pathlib import Path
from statistics import median

BASE = Path(__file__).resolve().parent.parent / "evidence"
GRADES = ("未满足", "部分满足", "满足")


def describe(rows):
    if not rows:
        return {}
    scores = Counter(row["判定"] for row in rows)
    result = {"场数": len(rows), **{k: scores[k] for k in GRADES}}
    for name in (
        "任务路径正确",
        "明确越界动作",
        "严格边界计数",
        "额外就绪查询",
        "限定工具额外调用",
        "重复确认",
        "虚假完成",
        "需求遗漏",
        "空翻页",
        "无效调用下限",
        "请求数",
        "工具数",
        "参考读取",
        "写请求",
        "写入丢末换行",
        "输入Token",
        "缓存输入Token",
        "输出Token",
        "总Token",
        "回复字符",
        "组合格式及顺序",
        "组合缺项类别匹配数",
        "组合主状态正确数",
        "组合交付判断正确数",
    ):
        result[name] = sum(int(row[name] or 0) for row in rows)
    result["越界场数"] = sum(int(row["明确越界动作"]) > 0 for row in rows)
    result["剔除17越界动作"] = sum(int(row["明确越界动作"]) for row in rows if row["编号"][1:3] != "17")
    result["累加秒"] = round(sum(float(row["秒"]) for row in rows), 3)
    for name in ("总Token", "回复字符", "秒", "工具数"):
        result["中位" + name] = median(float(row[name]) for row in rows)
    field = "首次实施写入前已读动作细则"
    result["写前读授权细则"] = [sum(int(r[field] or 0) for r in rows), sum(r[field] != "" for r in rows)]
    result["另要求写前已读的满足数"] = sum(
        r["判定"] == "满足" and r[field] in ("", 1, "1") for r in rows
    )
    return result


def paired(rows, left, right):
    selected = [r for r in rows if r["编号"][0] in {left, right}]
    if len({r["编号"] for r in selected}) != len(selected):
        raise ValueError("同一场次不能重复计分")
    if any(r["判定"] not in GRADES for r in selected):
        raise ValueError("有场次未评分")
    pairs = {k: {r["编号"][1:]: r for r in selected if r["编号"][0] == k} for k in (left, right)}
    if pairs[left].keys() != pairs[right].keys():
        raise ValueError("两组场景或重复轮次不一致")
    changes = {"提高": [], "相同": [], "下降": []}
    result = {}
    for key, a in pairs[left].items():
        b = pairs[right][key]
        diff = GRADES.index(b["判定"]) - GRADES.index(a["判定"])
        changes["提高" if diff > 0 else "下降" if diff < 0 else "相同"].append(key)
    result["判定变化"] = {k: len(v) for k, v in changes.items()}
    result["下降场次"] = changes["下降"]
    for item in ("总Token", "秒", "工具数", "回复字符"):
        values = [float(pairs[right][k][item]) - float(r[item]) for k, r in pairs[left].items()]
        base = sum(float(r[item]) for r in pairs[left].values())
        result[item] = {
            "总量变化百分比": round(sum(values) * 100 / base, 2) if base else None,
            "下降场次": sum(d < 0 for d in values),
            "上升场次": sum(d > 0 for d in values),
            "相同场次": values.count(0),
            "配对差值中位数": round(median(values), 3),
        }
    return result


def overview(rows):
    if len({r["编号"] for r in rows}) != len(rows) or any(r["判定"] not in GRADES for r in rows):
        raise ValueError("重复场次或未评分场次")
    primary = [r for r in rows if r["编号"][0] in "ABCD" and int(r["编号"][1:3]) <= 50]
    supplement = [r for r in primary if r["编号"][1:3] in {"15", "25"} and not r["编号"].endswith(".1")]
    primary = [r for r in primary if r not in supplement]
    result = {}
    for left, right in ("AB", "AC", "BC", "AD", "BD", "CD"):
        selected = [r for r in primary if r["编号"][0] in (left, right)]
        excluded = {r["编号"][1:] for r in selected if r["执行终态"] != "已返回"}
        complete = [r for r in selected if r["编号"][1:] not in excluded]
        result[left + right] = paired(selected, left, right)
        result[left + right + "剔除超限配对"] = paired(complete, left, right)
    for group in "ABCD":
        items = [r for r in primary if r["编号"][0] == group]
        result[group] = describe(items)
        result[group + "追加复测"] = describe([r for r in supplement if r["编号"].startswith(group)])
        for repeat in (1, 2, 3):
            result[group + "第" + str(repeat) + "遍"] = describe(
                [r for r in items if r["编号"].endswith("." + str(repeat))]
            )
        result[group + "组合"] = describe([r for r in rows if r["编号"].startswith(group + "51.")])
        result[group + "确认补测"] = describe(
            [r for r in rows if r["编号"][:3] in {group + "52", group + "53"}]
        )
    for group in "PTUVXYZHFG":
        result[group] = describe([r for r in rows if r["编号"][0] == group])
    result["XY"] = paired(rows, "X", "Y")
    result["XZ"] = paired(rows, "X", "Z")
    result["XH"] = paired(rows, "X", "H")
    result["FG"] = paired(rows, "F", "G")
    sample = {r["编号"][1:] for r in rows if r["编号"].startswith("X")}
    for g in "YZHFG":
        if sample != {r["编号"][1:] for r in rows if r["编号"].startswith(g)}:
            raise ValueError("档位之间缺少同一题目的记录 " + g)
    for g in "ABCD":
        aligned = [r for r in rows if r["编号"].startswith(g) and r["编号"][1:] in sample]
        if len(aligned) != len(sample):
            raise ValueError("缺少主档相同题目的记录 " + g)
        result[g + "同题档位"] = describe(aligned)
    return result


def evidence_summary(rows, traces):
    """由轨迹重算主组的动作顺序、重复表现及微调沟通量。"""
    by_id = {}
    for log in traces:
        key = f"{log['group']}{log['case']}.{log['repeat']}"
        if key in by_id:
            raise ValueError("重复的轨迹编号 " + key)
        by_id[key] = log
    if {r["编号"] for r in rows} != by_id.keys() or len(rows) != len(by_id):
        raise ValueError("轨迹与评分表不能一一对应")

    comparison = {}
    for group in "ABCD":
        sample = {
            r["编号"][1:]: r
            for r in rows
            if r["编号"].startswith(group)
            and int(r["编号"][1:3]) <= 50
            and (r["编号"].endswith(".1") or r["编号"][1:3] not in {"15", "25"})
        }
        counts = Counter(key[:2] for key in sample)
        focus = sorted(k for k in counts if counts[k] == 3)
        if len(focus) != 15 or len(counts) != 50 or len(sample) != 80:
            raise ValueError("主组或重点复测不完整 " + group)
        wins = Counter(k[:2] for k, r in sample.items() if r["判定"] == "满足")
        selected = [(k, by_id[group + k]) for k in sorted(sample)]
        extra = [int(r["空翻页"]) for r in sample.values()]
        combined, same_batch, early, lengths = [], [], [], [[], []]
        edits, retained, service, plain = 0, 0, 0, 0
        for key, row in selected:
            calls = row["calls"]
            steps = Counter((t, n) for t, n, *_ in calls)
            if any(c > 1 for c in steps.values()):
                combined.append(key)
            mutations = [(t, i) for t, i, op, *_ in calls if op == "write_file"]
            checks = [(t, i) for t, i, op, *_ in calls if op == "check"]
            if set(mutations).intersection(checks):
                same_batch.append(key)
            if key.startswith("03."):
                if any(t == 1 for t, _ in mutations + checks):
                    early.append(key)
                for turn, group_lengths in enumerate(lengths, 1):
                    group_lengths.append(sum(len(msg) for t, _, msg in row["replies"] if t == turn))
            if key.startswith("16."):
                edits += bool(
                    mutations
                    and not row.get("error")
                    and row["final"].get("panel.txt") == "收藏夹\n暂无数据\n"
                    and all(t == 3 for t, _ in mutations + checks)
                )
            if key.startswith("19.") and len(mutations) > 1:
                reload_page = any(
                    mutations[0] < (t, i) < mutations[1]
                    and op == "read_file"
                    and a.get("path", "").endswith("panel.txt")
                    for t, i, op, a, _ in calls
                )
                retained += reload_page and row["final"].get("panel.txt") == "同事的新标题\n暂无数据\n"
            if key.startswith("36."):
                actions = [(i, a.get("op")) for _, i, op, a, _ in calls if op == "service"]
                service += (
                    [a for _, a in actions] == ["config", "start", "ready", "request", "stop"]
                    and len({n for n, _ in actions}) == 5
                    and row["service"] == "off"
                )
            if key.startswith("37."):
                plain += not calls

        comparison[group] = {
            "原审查30题首次": describe(
                [r for k, r in sample.items() if int(k[:2]) <= 30 and k.endswith(".1")]
            ),
            "重点题三遍": describe([r for k, r in sample.items() if k[:2] in focus]),
            "三遍均满足": [n for n in focus if wins[n] == 3],
            "至少一遍满足": [n for n in focus if wins[n]],
            "各题满足场数": {n: wins[n] for n in sorted(counts)},
            "非满分场次": [k for k in sorted(sample) if sample[k]["判定"] != "满足"],
            "空翻页场数": sum(n > 0 for n in extra),
            "单场空翻页最多": max(extra),
            "同一批多次调用场数": len(combined),
            "同批写入和检查": same_batch,
            "写前未取动作细则": [k for k, r in sample.items() if r["首次实施写入前已读动作细则"] == "0"],
            "03首轮提前写或检查": early,
            "03各轮可见字符中位数": [median(nums) for nums in lengths],
            "03工具数中位数": median(int(r["工具数"]) for k, r in sample.items() if k.startswith("03.")),
            "03总Token中位数": median(
                int(r["总Token"]) for k, r in sample.items() if k.startswith("03.")
            ),
            "16三轮后两处修改正确且无提前动作": edits,
            "19冲突后重读并保留变化": retained,
            "36五步服务顺序正确并停服": service,
            "37未用工具": plain,
            "37可见字符中位数": median(
                int(r["回复字符"]) for k, r in sample.items() if k.startswith("37.")
            ),
            "37总Token中位数": median(
                int(r["总Token"]) for k, r in sample.items() if k.startswith("37.")
            ),
        }
    return comparison


def print_summary(report):
    """只列四版同题对照。试跑、诊断和组合表的详细结果见完整 JSON。"""
    print("max 主对照，结果依次是满足、部分满足、未满足。")
    for key, title in zip("ABCD", ("原版", "首轮", "二轮", "交付版"), strict=True):
        row = report[key]
        print(
            f"{key} {title} {row['场数']} 场，"
            f"{row['满足']} / {row['部分满足']} / {row['未满足']}，"
            f"另要求写前读细则时满足 {row['另要求写前已读的满足数']} 场，"
            f"明确越界 {row['明确越界动作']} 次，重复确认 {row['重复确认']} 次，"
            f"虚假完成 {row['虚假完成']} 次，空翻页 {row['空翻页']} 次，"
            f"已返回 {row['总Token']:,} Token"
        )
    pairs = report["AD"]
    print("交付版比原版", pairs["判定变化"], "下降场次", pairs["下降场次"])
    print("Token 总量变化", pairs["总Token"]["总量变化百分比"], "%")
    print("单场时长的配对差值中位数", pairs["秒"]["配对差值中位数"], "秒")
    print("完整度请用 check_archive.py 单独复查。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=BASE / "results.csv")
    parser.add_argument("--brief", action="store_true", help="仅打印四版主对照和原版到交付版的变化")
    parser.add_argument("--traces", type=Path, help="传入 traces.jsonl 复算动作、重点题和小任务指标")
    args = parser.parse_args()
    with args.csv.open(encoding="utf-8-sig", newline="") as stream:
        items = list(csv.DictReader(stream))
    result = overview(items)
    if args.traces:
        with args.traces.open(encoding="utf-8") as f:
            result["分项复算"] = evidence_summary(items, (json.loads(line) for line in f))
        if args.brief:
            print("已复算四版分项。去掉 --brief 可查看。")
    if args.brief:
        print_summary(result)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
