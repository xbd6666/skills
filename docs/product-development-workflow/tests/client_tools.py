"""仅更换隔离目录中补丁工具的登记。默认只重放记录，--probe 用假服务，--run 才请求模型。"""

import argparse
import json
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

import packing
import question_order
import tool_scope
from compact import Session, setup
from replay import BASE, MODEL, Bench, bundle, digest, public_model, route_model

ARCHIVE = BASE.parent / "evidence"
KEY = "apply_patch_tool_type"
DEFAULTS = ("catalog", "null", "omit")
SCENARIOS = [entry[0] for entry in tool_scope.PAIRS]
TRIAL = "L"


def prepare(root, mode="null"):
    # setup 创建本次独占的 home 和单条目录，绝不写回用户的主目录。
    setup(root)
    path = root / "home/catalog.json"
    data = json.loads(path.read_bytes())
    (entry,) = data["models"]
    if entry["slug"] != route_model() or entry.get(KEY) != "freeform":
        raise ValueError("本机目标目录条目有变化，不能沿用本组对照")
    if mode == "null":
        entry[KEY] = None
    elif mode == "omit":
        del entry[KEY]
    elif mode != "catalog":
        raise ValueError("未知对照条件")
    path.write_bytes(json.dumps(data, ensure_ascii=False).encode())
    return digest({k: v for k, v in entry.items() if k != KEY})


def summary(request):
    tools = request["tools"]
    return {
        "model": public_model(request["model"]),
        "effort": request.get("reasoning", {}).get("effort"),
        "tools": [[s["type"], s.get("name")] for s in tools],
        "others": digest([s for s in tools if s.get("name") != "apply_patch"]),
    }


def probe(sources, mode):
    """在回环服务端核实实际提供的工具。没有推理、工具执行或业务请求。"""
    desk = Bench(question_order.QUESTION, sources)
    result, common = offline_request(
        desk, lambda root: prepare(root, mode), "请勿调用任何工具。", "离线检查", summary
    )
    return dict(result, mode=mode, entryWithoutPatch=common)


def offline_request(desk, initialize, guide, prompt, summarize, before_turn=None):
    offered = [
        {
            "type": "function",
            "name": t["name"],
            "description": t["description"],
            "inputSchema": t["parameters"],
            "deferLoading": False,
        }
        for t in desk.tools()
    ]
    log = {"scenario": "metadata", "calls": [], "items": [], "answers": []}
    observed = []

    class Local(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/v1/responses" or size not in range(1, 4_194_305):
                return self.send_error(400)
            observed.append(summarize(json.loads(self.rfile.read(size))))
            self.send_error(400, "offline-test-end")

    with (
        TemporaryDirectory(prefix="pdwf-meta-") as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), Local) as server,
    ):
        root = Path(tmp)
        url = urlsplit(f"http://127.0.0.1:{server.server_port}/v1")
        with patch("compact.route", return_value=url):
            common = initialize(root)
        cfg = tomllib.loads((root / "home/config.toml").read_text(encoding="utf-8"))
        if cfg["model_providers"]["isolated"]["base_url"] != url.geturl():
            raise RuntimeError("测试路由未正确隔离")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with Session(root, {}, log) as session:
                if before_turn:
                    before_turn(session, root)
                result = question_order.start_thread(session, root, guide, offered)
                try:
                    session.run(result["thread"]["id"], 1, prompt)
                except RuntimeError:
                    if not observed:
                        raise
                else:
                    raise RuntimeError("收到意外回复")
        finally:
            server.shutdown()
            thread.join(timeout=5)
        (row,) = observed
        if log["calls"] or log["answers"] or log.get("exits") != [0]:
            raise RuntimeError("离线检查产生了其他动作或客户端未正常退出")
        return row, common


def compare_tools(records):
    if [row["mode"] for row in records] != list(DEFAULTS):
        raise ValueError("工具清单顺序或数量异常")
    first = records[0]
    filtered = [v for v in first["tools"] if v[1] != "apply_patch"]
    patch_tool = ["custom", "apply_patch"]
    if first["tools"].count(patch_tool) != 1 or len(filtered) != len(first["tools"]) - 1:
        raise ValueError("目录原值的原生补丁工具不符合记录")
    if not {"read_reference", "read_file", "write_file", "check"} <= {name for _, name in filtered}:
        raise ValueError("缺少指定的动态工具")
    for row in records:
        if (row["model"], row["effort"]) != (MODEL, "max") or row["entryWithoutPatch"] != first[
            "entryWithoutPatch"
        ]:
            raise ValueError("模型参数发生其他变化")
        if row["others"] != first["others"] or (row is not first and row["tools"] != filtered):
            raise ValueError("其他工具的声明或顺序也有变化")
    print("目录原值有原生补丁。设为 null 和省略均无此项。其余工具数", len(filtered))


def run_one(sources, number):
    branch = SCENARIOS[number - 1]
    fingerprints = []

    def configure(root):
        fingerprints.append(prepare(root))

    with TemporaryDirectory(
        prefix="pdwf-" + ("question" if branch == "question" else "packing") + "-"
    ) as d:
        if branch == "question":
            row = question_order.run_one(Path(d), sources, TRIAL, configure=configure)
        else:
            row = packing.run_one(Path(d), sources, branch, TRIAL, configure=configure)
    (common,) = fingerprints
    return dict(row, pair=number, mode="null", entryWithoutPatch=common)


def inspect(record, sources, number, common):
    if record["pair"] != number or record["mode"] != "null" or record["entryWithoutPatch"] != common:
        raise ValueError("对照条件或顺序不符")
    return tool_scope.inspect(record, SCENARIOS[number - 1], TRIAL, sources)


def verify(repo, tools_file, log_file):
    tools = json.loads(tools_file.read_bytes())
    compare_tools(tools)
    sources = bundle(repo, "work")
    records = log_file.read_text(encoding="utf-8").splitlines()
    if len(records) != len(SCENARIOS):
        raise ValueError("缺少对照或有额外数据")
    for i, line in enumerate(records, 1):
        inspect(json.loads(line), sources, i, tools[0]["entryWithoutPatch"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--tools", type=Path, default=ARCHIVE / "offered-tools.json")
    parser.add_argument("--output", type=Path, default=ARCHIVE / "client-tools.jsonl")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true")
    mode.add_argument("--run", action="store_true")
    parser.add_argument("--pairs", type=int, nargs="+", choices=range(1, 5))
    args = parser.parse_args()
    if args.pairs and (not args.run or len(set(args.pairs)) != len(args.pairs)):
        parser.error("只在 --run 时选取不重复的编号")
    if args.probe or args.run:
        dest = args.tools if args.probe else args.output
        if dest.exists() or not dest.parent.is_dir() or dest.resolve().is_relative_to(ARCHIVE.resolve()):
            parser.error("需选择存档以外的新文件，父目录须存在")
        sources = bundle(args.repo, "work")
        with dest.open("x", encoding="utf-8", newline="\n") as handle:
            if args.probe:
                tools = [probe(sources, choice) for choice in DEFAULTS]
                print(json.dumps(tools, ensure_ascii=False, indent=2), file=handle, flush=True)
                compare_tools(tools)
            else:
                tools = json.loads(args.tools.read_bytes())
                compare_tools(tools)
                for i in args.pairs or range(1, 5):
                    row = run_one(sources, i)
                    print(
                        json.dumps(row, ensure_ascii=False, separators=(",", ":")),
                        file=handle,
                        flush=True,
                    )
                    inspect(row, sources, i, tools[0]["entryWithoutPatch"])
    else:
        verify(args.repo, args.tools, args.output)
