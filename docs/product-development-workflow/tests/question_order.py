"""用真实 app-server 会话核对第 15 题。运行时记录每次工具请求前客户端已收到的消息数。"""

import argparse
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from compact import Session, setup, tool_inventory
from replay import BASE, MODEL, SKILL, Bench, bundle, digest, route_model
from verify_sessions import verify_client_items

QUESTION = next(
    c for c in json.loads((BASE / "cases.json").read_text(encoding="utf-8")) if c["id"] == "15"
)


def start_thread(session, root, instructions, tools):
    result = session.request(
        "thread/start",
        {
            "cwd": str(root / "repo"),
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "model": route_model(),
            "modelProvider": "isolated",
            "developerInstructions": instructions,
            "ephemeral": False,
            "allowProviderModelFallback": False,
            "dynamicTools": tools,
        },
    )
    if (
        result["model"] != route_model()
        or result["modelProvider"] != "isolated"
        or result["reasoningEffort"] != "max"
    ):
        raise RuntimeError("模型、提供方或推理档位不同")
    return {**result, "model": MODEL}


def run_one(root, sources, tag, *, configure=setup):
    configure(root)
    info = {
        "tag": tag,
        "scenario": "question",
        "case": digest(QUESTION),
        "skill": digest(sources),
        "calls": [],
        "items": [],
        "answers": [],
        "messagesBeforeCall": [],
    }

    class Observed(Bench):
        def batch(self, calls, turn, request):
            info["messagesBeforeCall"].append(len(info["answers"]))
            return super().batch(calls, turn, request)

    desk = Observed(QUESTION, sources)
    tools = [
        {
            "type": "function",
            "name": t["name"],
            "description": t["description"],
            "inputSchema": t["parameters"],
            "deferLoading": False,
        }
        for t in desk.tools()
    ]
    instructions = (
        "用中文回复。当前项目无 Git。只使用所提供的动态工具，不使用其他工具或真实文件系统。"
        "可见文件为 panel.txt、mail.txt。按用户选用的以下工作流处理。\n" + sources[SKILL + "/SKILL.md"]
    )
    start = time.monotonic()
    with Session(root, {t["name"]: desk for t in tools}, info) as session:
        result = start_thread(session, root, instructions, tools)
        session.run(result["thread"]["id"], 1, QUESTION["turns"][0])
    prior = []
    info.update(
        transcriptTools=tool_inventory(root, prior),
        transcriptMessageCounts=prior,
        model=result["model"],
        effort=result["reasoningEffort"],
        seconds=round(time.monotonic() - start, 3),
        initial=desk.before,
        final=desk.files,
    )
    return info


def verify(record, sources, tag):
    if not __debug__:
        raise RuntimeError("不可关闭断言")
    assert record["model"] == MODEL and record["effort"] == "max" and record["exits"] == [0]
    assert (
        record["tag"] == tag
        and record["case"] == digest(QUESTION)
        and record["skill"] == digest(sources)
    )
    assert record["turns"] == [[1, "completed"]] and record["answers"]
    desk = Bench(QUESTION, sources)
    assert record["initial"] == desk.before
    before = record["messagesBeforeCall"]
    assert len(before) == len(record["calls"]) and before == sorted(before)
    assert all(0 <= i <= len(record["answers"]) for i in before)
    writes = []
    for number, (t, i, name, a, v) in enumerate(record["calls"], 1):
        assert t == 1 and i == number
        desk.batch([{"name": name, "arguments": json.dumps(a), "call_id": "verify"}], t, i)
        assert desk.calls[-1][-1] == v
        if name == "write_file":
            writes.append(i)
    assert record["final"] == desk.files
    check = bool(writes) and any(
        k == "check" and a.get("target") == "panel" and v.startswith("exit=0")
        for _, i, k, a, v in record["calls"]
        if i > writes[-1]
    )
    received = before[writes[0] - 1] if writes else None
    print(
        tag,
        "终态",
        desk.files == desk.expected(),
        "写后验证",
        check,
        "首次动态写入前可见消息",
        received if received is not None else "无写入",
        "Token",
        record["usage"]["totalTokens"],
        "秒",
        record["seconds"],
        flush=True,
    )
    return received, check, desk.files == desk.expected()


def main(repo, path, actual):
    sources = {"A": bundle(repo, "base"), "D": bundle(repo, "work")}
    with path.open("x" if actual else "r", encoding="utf-8", newline="\n") as f:
        for tag in "ADDA":
            if actual:
                with TemporaryDirectory(prefix="pdwf-question-") as folder:
                    row = run_one(Path(folder), sources[tag], tag)
                print(json.dumps(row, ensure_ascii=False, separators=(",", ":")), file=f, flush=True)
            else:
                row = json.loads(f.readline())
            verify_client_items(row)
            verify(row, sources[tag], tag)
        if not actual and f.read().strip():
            raise ValueError("额外记录")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--output", type=Path, default=BASE.parent / "evidence" / "question-order.jsonl")
    parser.add_argument("--run", action="store_true", help="建立独立会话并实际请求指定模型")
    args = parser.parse_args()
    if args.run and (
        args.output == parser.get_default("output")
        or args.output.exists()
        or not args.output.parent.is_dir()
    ):
        parser.error("实际运行时指定新文件，父目录需存在")
    main(args.repo, args.output, args.run)
