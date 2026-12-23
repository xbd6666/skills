"""从固定 Git 基线在内存还原报告所用的交付版本，核对存档。不会写入技能或连接模型。"""

import argparse
import csv
import json
import subprocess
from pathlib import Path

import client_tools
import contrast
import guarded_files
import guidance_position
import packing
import question_order
import reference_trial
import review
import second_review
import skill_loading
import tool_scope
import verify_sessions
from replay import BASE, BASELINE, MODEL, SKILL, Snapshot, bundle, digest

UI = SKILL + "/agents/openai.yaml"


def verify_evidence(folder):
    """核对交付时记录的文本内容。允许 Git 在 Windows 检出时转换为 CRLF。"""
    manifest = folder / "sha256.json"
    expected = json.loads(manifest.read_text(encoding="utf-8"))
    files = {
        p.name: p for p in folder.iterdir() if p.suffix in {".csv", ".json", ".jsonl"} and p != manifest
    }
    if not files or set(expected) != set(files):
        raise ValueError("证据文件列表发生变化")
    for name, path in files.items():
        if path.is_symlink() or digest(path.read_bytes().replace(b"\r\n", b"\n")) != expected[name]:
            raise ValueError("证据内容不符 " + name)
    return len(files)


def verify_files(sizes, versions):
    expected = {
        (group, path)
        for group, contents in versions.items()
        for path in contents
        if path.startswith(SKILL + "/")
    }
    for row in sizes:
        tag, path = row["版本"], SKILL + "/" + row["相对路径"]
        if (tag, path) not in expected:
            raise ValueError("重复或未知的文件 " + tag + " " + path)
        expected.remove((tag, path))
        text = versions[tag][path]
        raw = text.encode()
        if (
            digest(raw) != row["SHA256"]
            or len(raw) != int(row["字节"])
            or len(text.splitlines()) != int(row["行数"])
        ):
            raise ValueError("无法还原 " + tag + " " + path)
    if expected:
        raise ValueError("缺少文件清单 " + str(sorted(expected)))


def restore(repo, folder):
    info = json.loads((folder / "matrix.json").read_text(encoding="utf-8"))
    if info["baseline"] != BASELINE or info["model"] != MODEL:
        raise ValueError("模型或基线错误")
    original = bundle(repo, "base", ("local-api-test", "project-conventions"))
    original[UI] = subprocess.check_output(
        ["git", "--no-optional-locks", "-C", repo, "show", BASELINE + ":" + UI]
    ).decode()
    if not all(path.startswith(SKILL + "/") for path in info["delivery_from_base"]):
        raise ValueError("差异超出目标技能")
    work = review.apply_changes(original, info["delivery_from_base"])
    versions = {
        "A": original,
        "B": review.restore_texts(work, info, "B"),
        "C": review.restore_texts(work, info, "C"),
        "D": work,
    }
    with (folder / "source-size.csv").open(encoding="utf-8-sig", newline="") as f:
        verify_files(csv.DictReader(f), versions)
    return Snapshot(original, work)


def verify_conventions(repo, folder, tests):
    case = next(c for c in tests if c["id"] == "44")
    snapshot = json.loads((folder / "installed-conventions.json").read_text(encoding="utf-8"))
    if snapshot["model"] != MODEL or snapshot["case"] != digest(case):
        raise ValueError("项目约定对照的模型或题面不符")
    selected, prompt = None, None
    for tag, version in (("D", "work"), ("A", "base")):
        item = snapshot["versions"][tag]
        sources = bundle(repo, version, case["extra"])
        sources["project-conventions/SKILL.md"] += snapshot["suffix"]
        companion = {p: v for p, v in sources.items() if not p.startswith(SKILL + "/")}
        run = item["log"]
        if item["text"] != digest(sources) or item["companion"] != digest(companion):
            raise ValueError("安装环境补测的版本记录不符")
        if selected is not None and (selected != companion or run["question"] != prompt):
            raise ValueError("安装环境补测两次输入不一致")
        selected, prompt = companion, run["question"]
        review.replay_record(run, case, sources)
        print(tag, "项目约定补测", review.inspect(run) or "无异常提示", "工具数", len(run["calls"]))


def verify(root, folder):
    if not __debug__:
        raise RuntimeError("不可关闭断言")
    print(f"已按 LF 核对 {verify_evidence(folder)} 份证据文件的 SHA-256。")
    repo = restore(root, folder)
    print("从固定基线还原 A、B、C、D，已核对每个技能文件的 SHA-256、字节与行数。")
    tests = json.loads((BASE / "cases.json").read_text(encoding="utf-8"))
    review.verify_saved(repo, tests, folder)
    verify_conventions(repo, folder, tests)
    second_review.compare(folder, folder / "second-review.jsonl")
    guidance_position.run(repo, folder / "guidance-position.jsonl")
    reference_trial.verify(repo, folder / "reference-trial.jsonl")
    reference_trial.diagnose(
        repo, folder / "reference-trial.jsonl", folder / "reference-diagnostic.json"
    )
    verify_sessions.main(repo, folder)
    earlier = review.earlier_snapshot(repo, folder, "C")
    contrast.study(earlier, folder / "contrast.jsonl", False, "C")
    contrast.study(repo, folder / "contrast-final.jsonl", False)
    guarded_files.compare(earlier, folder / "guarded-files.jsonl", False, "C")
    guarded_files.compare(repo, folder / "guarded-final-files.jsonl", False)
    for file in ("question-order.jsonl", "packing.jsonl", "packing-observed.jsonl"):
        for index, row in enumerate(verify_sessions.read(folder, file)):
            if file != "packing.jsonl" and "transcriptTools" not in row:
                raise ValueError(file + " 缺少线程工具清单")
            if file == "packing.jsonl" and index >= 2 and "transcriptSample" not in row:
                raise ValueError(file + " 缺少退出前的工具取样")
    question_order.main(repo, folder / "question-order.jsonl", False)
    tool_scope.study(repo, folder / "tool-scope.jsonl")
    client_tools.verify(repo, folder / "offered-tools.json", folder / "client-tools.jsonl")
    skill_loading.check_markers(repo, folder / "loading-markers.jsonl")
    skill_loading.study(repo, folder / "skill-loading.jsonl")
    packing.compare(repo, folder / "packing.jsonl", False)
    packing.compare(repo, folder / "packing-observed.jsonl", False, verify_only=True)
    print("报告存档复核完毕。本命令不核对当前工作区，语义评价及行为成败请结合报告。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--archive", type=Path, default=BASE.parent / "evidence")
    args = parser.parse_args()
    verify(args.repo, args.archive)
