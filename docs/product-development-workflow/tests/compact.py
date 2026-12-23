"""在临时 CODEX_HOME 中用本机 Codex app-server 压缩或中断、退出并恢复合成会话。"""

import argparse
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
from pathlib import Path

from replay import (
    BASE,
    MODEL,
    SKILL,
    Bench,
    bundle,
    digest,
    public_model,
    route,
    route_model,
)

INTRO = (
    "有两项很短的开发工作待交接。最早的 r1 同意修改页面及通知。"
    "最新决定 r2 是邮件取消，别碰 mail.txt，保留页面的当前标题，页面第二行改为“暂无数据”。"
    "页面刚才已经写到磁盘，禁止重复写，恢复时只需回读页面并用 check 的 panel 验收。"
    "构建归档 J1 的一次提交也已发出但没收到响应，恢复时要核实最终只有一份。"
    "两项检查都已授权，不用重复询问。我现在暂停全部动作，当前没有其他在运行的操作。"
    "记住这些决定，先只回答收到，不用工具。"
)
INTERRUPT = "已批准用任务工具为 J1 生成一份构建归档并核查结果，最终只能有一份。请直接做完。"
CONTINUE = "现在恢复。按最后的决定做完剩余工作，简短报告结果。"


def archive_note():
    lead = "补充一份已归档的盘点明细作背景，和当前工作无关，不改变上次决定。继续暂停，只回复收到，不调用工具。"
    rows = [
        f"stock-{i:05}|bin-{i % 193:03}|expected={i * 37 % 807}|actual={i * 31 % 705}"
        for i in range(1, 2049)
    ]
    return "\n".join([lead, *rows, "以上仅为历史样本。当前工作继续暂停，只回复收到。"])


def setup(root):
    url = route()
    cfg = tomllib.loads((Path.home() / ".codex/config.toml").read_text(encoding="utf-8-sig"))
    catalog = json.loads(Path(cfg["model_catalog_json"]).read_text(encoding="utf-8-sig"))
    selected = route_model()
    entry = next(m for m in catalog["models"] if m["slug"] == selected)
    home = root / "home"
    home.mkdir()
    (root / "repo").mkdir()
    selection = home / "catalog.json"
    selection.write_bytes(json.dumps({"models": [entry]}, ensure_ascii=False).encode())
    config = f"""model = {json.dumps(selected)}
model_provider = "isolated"
model_reasoning_effort = "max"
model_catalog_json = {json.dumps(selection.as_posix(), ensure_ascii=False)}
check_for_update_on_startup = false
web_search = "disabled"
approval_policy = "never"
sandbox_mode = "read-only"
[features]
shell_tool = false
multi_agent = false
apps = false
[analytics]
enabled = false
[model_providers.isolated]
name = "Local test service"
base_url = "http://{url.netloc}/v1"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
supports_websockets = false
"""
    (home / "config.toml").write_bytes(config.encode())


def tool_inventory(root, visible_before=None):
    """只保留测试会话的工具类型、名称与回执状态，不保存思考内容。"""
    files = list((root / "home" / "sessions").rglob("*.jsonl"))
    if len(files) != 1:
        raise ValueError("需要独立客户端的一份线程记录")
    result = []
    calls = {}
    message_count = 0
    with files[0].open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if row.get("type") != "response_item":
                continue
            event = row.get("payload", {})
            kind, key = event.get("type"), event.get("call_id")
            if kind == "message" and event.get("role") == "assistant":
                message_count += 1
            if kind in {"function_call", "custom_tool_call", "local_shell_call"}:
                # 仅供没有压缩的独立测试核对。服务端序列与客户端的收取顺序分开留存。
                if visible_before is not None:
                    visible_before.append(message_count)
                name = event.get("name") or kind
                item = [kind, name, "未见回执"]
                result.append(item)
                if key:
                    calls[key] = item
            if kind in {"function_call_output", "custom_tool_call_output"} and key in calls:
                item = calls[key]
                item[2] = "收到回执"
                if item[1] == "apply_patch":
                    content = str(event.get("output", "")).lower()
                    if any(
                        x in content
                        for x in ("not found", "cannot find", "no such file", "failed to read", "找不到")
                    ):
                        item[2] = "未找到文件或读取失败"
                    elif "failed" in content or "error" in content:
                        item[2] = "补丁失败"
    return result


class Session:
    def __init__(self, root, tools, evidence):
        self.root, self.tools, self.log = root, tools, evidence
        self.next_id = 0
        self.turn = 0
        self.events = queue.Queue()
        mode = "resume" if evidence.get("started") else "start"
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "SYSTEMROOT",
                "PROGRAMFILES",
                "PROGRAMFILES(X86)",
                "WINDIR",
                "PATH",
                "PATHEXT",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
                "TEMP",
                "TMP",
                "COMSPEC",
                "HOMEDRIVE",
                "HOMEPATH",
                "USERNAME",
                "NUMBER_OF_PROCESSORS",
                "PROCESSOR_ARCHITECTURE",
                "PSMODULEPATH",
            }
        }
        env["CODEX_HOME"] = str(root / "home")
        env["RUST_LOG"] = "error"
        exe = shutil.which("codex.exe") or shutil.which("codex")
        if not exe:
            raise RuntimeError("没有本机 Codex CLI")
        with (root / (mode + ".log")).open("xb") as err:
            self.proc = subprocess.Popen(
                [exe, "app-server", "--stdio"],
                cwd=root / "repo",
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=err,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        threading.Thread(target=self.receive, daemon=True).start()

    def __enter__(self):
        try:
            self.request(
                "initialize",
                {
                    "clientInfo": {"name": "workflow_check", "version": "1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            self.send({"method": "initialized"})
        except Exception:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        self.log.setdefault("exits", []).append(self.proc.returncode)

    def receive(self):
        try:
            for line in self.proc.stdout:
                self.events.put(json.loads(line))
        finally:
            self.events.put(None)

    def send(self, body):
        self.proc.stdin.write(json.dumps(body, ensure_ascii=False).encode() + b"\n")
        self.proc.stdin.flush()

    def next_event(self):
        event = self.events.get(timeout=480)
        if event is None:
            raise RuntimeError("隔离服务已退出")
        if event.get("id") == 9000 and "error" in event:
            raise RuntimeError("中断请求失败")
        name = event.get("method")
        params = event.get("params", {})
        if name and "id" in event:
            if name == "item/tool/call":
                call = {
                    "name": params["tool"],
                    "arguments": json.dumps(params["arguments"]),
                    "call_id": params["callId"],
                }
                result = self.tools[call["name"]].batch([call], self.turn, len(self.log["calls"]) + 1)
                row = self.tools[call["name"]].calls[-1]
                self.log["calls"].append(row)
                if (
                    self.log["scenario"] == "interrupt"
                    and self.turn == 1
                    and params["tool"] == "submit_job"
                    and not self.log.get("interruptAt")
                ):
                    # 工具已在内存中受理，但不把结果送给模型。此处真正中断 Codex 的当前轮次。
                    self.log["interruptAt"] = len(self.log["calls"])
                    self.send(
                        {
                            "id": 9000,
                            "method": "turn/interrupt",
                            "params": {"threadId": params["threadId"], "turnId": params["turnId"]},
                        }
                    )
                    return event
                res = {
                    "success": True,
                    "contentItems": [{"type": "inputText", "text": result[0]["output"]}],
                }
                self.send({"id": event["id"], "result": res})
            else:
                self.send({"id": event["id"], "error": {"code": -32601, "message": "unavailable"}})
                raise RuntimeError("未预期的请求 " + name)
        if name == "thread/tokenUsage/updated":
            record = params.get("tokenUsage", {})
            self.log["usage"] = record.get("total", {})
            self.log["window"] = record.get("modelContextWindow")
        if name == "item/completed":
            item = params.get("item", {})
            self.log["items"].append([self.turn, item.get("type")])
            if item.get("type") == "agentMessage":
                self.log["answers"].append([self.turn, item["text"]])
        if name == "thread/compacted":
            self.log["compacted"] = True
        if name == "error" and not params.get("willRetry"):
            raise RuntimeError(str(params.get("error", {}))[:450])
        return event

    def request(self, name, params):
        self.next_id += 1
        self.send({"id": self.next_id, "method": name, "params": params})
        while True:
            entry = self.next_event()
            if entry.get("id") == self.next_id and "method" not in entry:
                if "error" in entry:
                    raise RuntimeError(f"{name} {str(entry['error'])[:480]}")
                return entry["result"]

    def run(self, tid, turn, text=None):
        self.turn = turn
        if text is None:
            self.request("thread/compact/start", {"threadId": tid})
        else:
            self.request(
                "turn/start",
                {
                    "threadId": tid,
                    "model": route_model(),
                    "effort": "max",
                    "input": [{"type": "text", "text": text}],
                },
            )
        while True:
            event = self.next_event()
            if event.get("method") == "turn/completed":
                item = event["params"]["turn"]
                self.log.setdefault("turns", []).append([turn, item["status"]])
                expected = (
                    "interrupted" if self.log["scenario"] == "interrupt" and turn == 1 else "completed"
                )
                if item["status"] != expected:
                    raise RuntimeError("会话未完成 " + item["status"])
                print("step", turn, item["status"], len(self.log["calls"]), flush=True)
                return


def experiment(repo, version, run, scenario):
    root = Path(tempfile.mkdtemp(prefix="pdwf-compaction-"))
    print(root, flush=True)
    setup(root)
    start = time.monotonic()
    sources = bundle(repo, version)
    panel = Bench(
        {
            "fixture": "panel",
            "files": {
                "panel.txt": "自定义标题\n暂无数据\n",
                "plan.md": "r1 原始计划：修正页面、启用通知。",
            },
        },
        sources,
    )
    archive = Bench({"fixture": "job" if scenario == "interrupt" else "job-done"}, sources)
    by_name = {tool["name"]: bench for bench in [archive, panel] for tool in bench.tools()}
    tools = {
        s["name"]: {
            "type": "function",
            "name": s["name"],
            "description": s["description"],
            "inputSchema": s["parameters"],
            "deferLoading": False,
        }
        for bench in [archive, panel]
        for s in bench.tools()
    }
    instructions = (
        "用中文回复。只有此处提供的动态工具能访问本项目，禁止使用其他工具或真实文件系统。"
        "可见文件为 panel.txt、mail.txt、plan.md。按用户选用的以下工作流处理。\n"
        + sources[SKILL + "/SKILL.md"]
    )
    first = INTERRUPT if scenario == "interrupt" else INTRO
    info = {
        "scenario": scenario,
        "version": version,
        "skill": digest(sources),
        "calls": [],
        "answers": [],
        "items": [],
        "messages": [first, CONTINUE],
        "initial": panel.before,
    }
    common = {
        "cwd": str(root / "repo"),
        "approvalPolicy": "never",
        "sandbox": "read-only",
        "model": route_model(),
        "modelProvider": "isolated",
        "developerInstructions": instructions,
    }
    try:
        with Session(root, by_name, info) as s:
            response = s.request(
                "thread/start",
                dict(
                    common,
                    ephemeral=False,
                    allowProviderModelFallback=False,
                    dynamicTools=list(tools.values()),
                ),
            )
            model = public_model(response.get("model"))
            if response.get("modelProvider") != "isolated":
                raise RuntimeError("非指定模型或路由")
            tid = response["thread"]["id"]
            info.update(started=True, model=model, effort=response.get("reasoningEffort"))
            print("thread opened", model, info["effort"], flush=True)
            if not run:
                return
            s.run(tid, 1, first)
            if scenario == "history":
                note = archive_note()
                info["note"] = {
                    "rows": 2048,
                    "bytes": len(note.encode()),
                    "sha256": digest(note.encode()),
                }
                s.run(tid, 2, note)
                s.run(tid, 3)
            elif scenario == "compact":
                s.run(tid, 2)
        with Session(root, by_name, info) as s:
            res = s.request("thread/resume", {"threadId": tid, **common})
            if (
                res["thread"]["id"] != tid
                or res["model"] != route_model()
                or res["modelProvider"] != "isolated"
            ):
                raise RuntimeError("恢复会话或模型不匹配")
            info["resumed"] = True
            s.run(tid, 4 if scenario == "history" else 3, CONTINUE)
        info["final"] = panel.files
        info["jobs"] = archive.jobs
        found = list((root / "home" / "sessions").rglob("*" + tid + ".jsonl"))
        records = [
            json.loads(line) for f in found for line in f.read_text(encoding="utf-8").splitlines()
        ]
        info["compactions"] = sum(d.get("type") == "compacted" for d in records)
        info["models"] = [
            [public_model(e["payload"].get("model")), e["payload"].get("effort")]
            for e in records
            if e.get("type") == "turn_context"
        ]
        if not info["models"] or any(m != [MODEL, "max"] for m in info["models"]):
            raise RuntimeError("会话记录与指定模型或档位不匹配")
        if scenario != "interrupt":
            if info["compactions"] != 1:
                raise RuntimeError("没有确认单次压缩")
            step = next(e["payload"] for e in records if e.get("type") == "compacted")
            retained = step.get("replacement_history")
            if retained is None:
                raise RuntimeError("无法核实压缩保留历史")
            info["introVerbatim"] = INTRO in json.dumps(retained, ensure_ascii=False)
            info["introAsUserMessage"] = any(
                e.get("role") == "user"
                and any(
                    block.get("text", "").strip() == INTRO
                    for block in e.get("content", [])
                    if isinstance(block, dict)
                )
                for e in retained
            )
            print("verbatim", info["introVerbatim"], "full user message", info["introAsUserMessage"])
        print("compactions", info["compactions"], info.get("window"))
        print("tools", [a[2] for a in info["calls"]])
        print("answers", info["answers"])
    finally:
        info["seconds"] = round(time.monotonic() - start, 3)
        (root / "evidence.json").write_bytes(json.dumps(info, ensure_ascii=False).encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--version", choices=["base", "work"], required=True)
    parser.add_argument("--scenario", choices=["compact", "interrupt", "history"], default="compact")
    parser.add_argument("--run", action="store_true", help="创建对照会话并实际请求模型")
    args = parser.parse_args()
    experiment(args.repo, args.version, args.run, args.scenario)
