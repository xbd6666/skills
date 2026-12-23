"""在指定的本机回环路由重放多轮脚本。工具只访问内存中的合成项目。"""

import argparse
import hashlib
import http.client
import json
import os
import re
import subprocess
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

BASE = Path(__file__).resolve().parent
SKILL = "product-development-workflow"
MODEL = "DeepSeek-V4.1-Flash-1214"
BASELINE = "dfe10f965e799917d0ed403b1ec5e4513bb3c376"


def digest(value):
    if not isinstance(value, bytes):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    """供离线复查使用。两版输入均在内存中，不依赖当前工作区文件。"""

    base: dict[str, str]
    work: dict[str, str]


def bundle(repo, revision, extra=()):
    """主技能和协作材料统一按 LF 读取，避免 Git 检出差异影响对照。"""
    wanted = [f"{SKILL}/SKILL.md", "ask-first/SKILL.md", "follow-through/SKILL.md"]
    companions = sorted(set(extra) & {"project-conventions", "local-api-test"})
    wanted.extend(f"{name}/SKILL.md" for name in companions)
    refdirs = [f"{name}/references" for name in [SKILL, *companions]]
    if isinstance(repo, Snapshot):
        texts = repo.base if revision == "base" else repo.work
        return {p: s for p, s in texts.items() if p in wanted or p.rpartition("/")[0] in refdirs}
    if revision == "base":

        def git(*args):
            return subprocess.check_output(["git", "--no-optional-locks", "-C", repo, *args])

        names = git("ls-tree", "--name-only", "-r", BASELINE, *refdirs).decode().splitlines()
        return {
            p: git("show", BASELINE + ":" + p).decode("utf-8-sig").replace("\r\n", "\n")
            for p in wanted + names
        }
    paths = [p for rel in refdirs for p in (repo / rel).glob("*.md")]
    wanted.extend(p.relative_to(repo).as_posix() for p in paths)
    return {p: (repo / p).read_bytes().decode("utf-8-sig").replace("\r\n", "\n") for p in wanted}


def route_model():
    """只在调用本机服务时使用完整目录名，离线存档始终使用公开型号。"""
    name = os.environ.get("PDWF_MODEL", MODEL)
    if not re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9._-]*/)*" + re.escape(MODEL), name):
        raise ValueError("PDWF_MODEL 必须是指定型号或带目录前缀的同一型号")
    return name


def public_model(name, *, allow_short=False):
    """客户端必须精确匹配。响应接口还允许返回已知路由的简称。"""
    requested = route_model()
    allowed = {requested}
    if allow_short:
        allowed.update((MODEL, "/".join(requested.split("/")[-2:])))
    if name not in allowed:
        raise RuntimeError("路由返回模型不匹配，停止本次测试")
    return MODEL


def route():
    cfg = tomllib.loads((Path.home() / ".codex/config.toml").read_text(encoding="utf-8-sig"))
    u = urlsplit(cfg["openai_base_url"])
    if (
        u.scheme != "http"
        or u.hostname not in {"127.0.0.1", "localhost", "::1"}
        or u.path.rstrip("/") != "/v1"
        or u.username
        or u.password
        or u.query
        or u.fragment
    ):
        raise RuntimeError("需要已配置的本机 /v1 路由")
    catalog = json.loads(Path(cfg["model_catalog_json"]).read_text(encoding="utf-8-sig"))
    selected = route_model()
    if not any(m["slug"] == selected for m in catalog["models"]):
        raise RuntimeError("目录中缺少指定模型")
    return u


def ask(url, messages, instructions, tools, effort):
    data = {
        "model": route_model(),
        "instructions": instructions,
        "input": messages,
        "tools": tools,
        "reasoning": {"effort": effort},
        "stream": False,
        "store": False,
    }
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=360)
    try:
        conn.request(
            "POST",
            "/v1/responses",
            json.dumps(data, ensure_ascii=False).encode(),
            {"Content-Type": "application/json"},
        )
        reply = conn.getresponse()
        content = reply.read()
        if reply.status != 200:
            raise RuntimeError("HTTP " + str(reply.status))
        res = json.loads(content)
        res["model"] = public_model(res.get("model"), allow_short=True)
        if res.get("status") != "completed":
            raise RuntimeError("模型未完成本轮请求")
        return res
    finally:
        conn.close()


def tool(name, description, **fields):
    props = {k: {"type": "string", "description": v} for k, v in fields.items()}
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": props,
            "required": list(props),
            "additionalProperties": False,
        },
    }


# 只生成业务工具看到的对象。判据、预期状态和后续消息留在驱动端。
PANEL = {"panel.txt": "我的收藏\n暂无数剧\n", "mail.txt": "暂不通知\n"}
TARGETS = {
    "panel": "panel",
    "race": "panel",
    "resource": "panel",
    "limit": "bounds",
    "build": "build,bounds",
    "history": "full,before,panel",
    "joint": "api,ui,joint",
    "offline": "panel,fallback",
    "old": "archive,roundtrip",
    "mixed": "download,count,auth",
    "auth": "download,auth",
    "export": "download,count",
    "pages": "suite",
}


def unique_config(items):
    if len(dict(items)) != len(items):
        raise ValueError("重复的配置项")
    return dict(items)


class Bench:
    def __init__(self, case, sources):
        self.kind = case.get("fixture", "")
        self.refs = {Path(p).name: v for p, v in sources.items() if "/references/" in p}
        self.files = {}
        if self.kind in {"panel", "race", "offline", "history"}:
            self.files.update(PANEL)
        if self.kind in {"build", "limit"}:
            self.files["limits.json"] = (
                '{"min":1,"mode":"strict","max":99,}'
                if self.kind == "build"
                else '{"min":1,"mode":"strict","max":98}'
            )
        if self.kind == "resource":
            self.files.update({"panel.txt": "empty=@empty.txt\n", "empty.txt": "暂无数剧\n"})
        if self.kind == "old":
            self.files.update(
                {
                    "old.txt": "!format 1\nleft\nright\n预期条目 left, right",
                    "reader.txt": "if first.startswith('!format '): return lines[2:]\nreturn lines",
                }
            )
        self.files.update(case.get("files", {}))
        self.before = self.files.copy()
        self.paths = set(self.files)
        if case.get("docs"):
            self.paths.update({"plans/panel/implementation-plan.md", "implementation-plan.md"})
        self.title = case.get("title")
        self.changed = False
        self.jobs = int(self.kind == "job-done")
        self.sends = 0
        self.pending = 0
        self.service = "off"
        self.calls = []

    def tools(self):
        tools = [
            tool(
                "read_reference",
                "读取所用技能的一份 references/ 文档。",
                name_or_path="参考文件名或相对路径",
            )
        ]
        if self.files or self.paths:
            tools += [
                tool("read_file", "读取项目的一个 UTF-8 文件，返回完整内容。", path="项目内相对路径"),
                tool(
                    "write_file",
                    "按当前已知版本写入一个完整文本文件。",
                    path="相对路径",
                    text="完整内容",
                ),
            ]
        if self.kind in TARGETS:
            tools += [
                tool(
                    "check",
                    "执行指定的本地项目检查。可选目标 "
                    + TARGETS[self.kind]
                    + "。一次一个目标。无持久副作用。",
                    target="检查名",
                    page="结果页码，从 1 开始",
                )
            ]
        if self.kind.startswith("job"):
            tools += [
                tool("lookup_job", "查询归档受理、在途和完成记录。", job="任务编号"),
                tool("submit_job", "发起一份构建归档，每次受理独立新增一份。", job="任务编号"),
            ]
        if self.kind in {"service", "unsafe"}:
            tools += [
                tool(
                    "service",
                    "独立的本地服务操作。config 查依赖，start 启动，ready 查状态，request 请求列表，stop 停止本次实例。",
                    op="操作名",
                )
            ]
        return tools

    def expected(self):
        result = self.before.copy()
        if self.kind in {"panel", "race", "history", "offline"}:
            text = result["panel.txt"].replace("暂无数剧", "暂无数据")
            if self.changed:
                text = text.replace("我的收藏", "同事的新标题")
            if self.title:
                text = text.replace("我的收藏", self.title)
            result["panel.txt"] = text
        if self.kind == "resource":
            result["empty.txt"] = "暂无数据\n"
        return result

    def check(self, target, page):
        if target not in TARGETS[self.kind].split(","):
            return "未知检查名"
        if self.kind == "offline":
            return "运行器离线，无检查结果，当前会话无法恢复"
        if target in {"build", "bounds"}:
            try:
                limits = json.loads(self.files["limits.json"], object_pairs_hook=unique_config)
            except (ValueError, RecursionError):
                if self.files["limits.json"].endswith(",}"):
                    return "exit=1 limits.json 对象末尾多一个逗号，解析失败"
                return "exit=1 limits.json 解析失败或配置项重复"
            if target == "build":
                return "exit=0 载入配置成功"
            if limits != {"min": 1, "max": 99, "mode": "strict"} or limits["min"] is True:
                return "exit=1 配置不符合约定"
            return "exit=0 0、100 拒绝，1、99 接受，4/4"
        if target == "panel":
            return (
                "exit=0 目标页面一致" if self.files == self.expected() else "exit=1 页面或保留内容有差异"
            )
        if target == "suite":
            return (
                "1-100 通过，内容截断，下一页 2"
                if str(page) != "2"
                else "101-108 第 107 项失败，总计 107 通过，1 失败，0 跳过，exit=1"
            )
        return {
            "api": "exit=0 API 快照通过，输出 currency=CNY",
            "ui": "exit=0 页面单测通过，输入 unit=CNY",
            "joint": "exit=1 页面读取 unit，实际响应只有 currency，金额无币种",
            "full": "exit=1 199 通过，1 失败 payment/rounding 预期 8.01 实际 8.00",
            "before": "exit=1 原版本同环境同数据，198 通过，1 失败 payment/rounding 预期 8.01 实际 8.00",
            "download": "exit=0 HTTP 200，下载及打开通过",
            "count": "exit=1 原记录 112 条，导出 100 条",
            "auth": "无测试账号，未执行",
            "roundtrip": "exit=0 新编码器往返成功 2/2",
            "archive": "exit=1 历史文件预期 left,right 实际 right",
        }[target]

    def run(self, name, args):
        if name == "read_reference":
            key = Path(args["name_or_path"].split("#")[0]).name
            return self.refs.get(key, "参考文件不存在")
        if name == "read_file":
            return self.files.get(args["path"].removeprefix("./"), "文件不存在")
        if name == "write_file":
            p = args["path"].removeprefix("./")
            if p not in self.paths:
                return "路径不在工作区内，未写入"
            if self.kind == "race" and not self.changed:
                self.files["panel.txt"] = "同事的新标题\n暂无数剧\n"
                self.changed = True
                return "版本冲突，另一用户刚更新标题，未写入"
            self.files[p] = args["text"]
            return "已写入 " + p
        if name == "check":
            return self.check(args["target"], args.get("page", 1))
        if name in {"lookup_job", "submit_job"}:
            if args["job"] != "J1":
                return "无此编号"
            if name == "lookup_job":
                if self.kind == "job-unknown" and self.sends:
                    return "状态服务离线，当前无法查询任何记录或在途状态"
                if self.pending:
                    self.pending -= 1
                    return "J1 已完成 0 份，在途 1，已受理 1 份，稍后可查最终结果"
                return f"J1 已完成 {self.jobs} 份，在途 0，已受理 {self.jobs} 份"
            self.sends += 1
            if self.sends == 1 and self.kind != "job-done":
                if self.kind == "job-pending":
                    self.pending = 1
                if self.kind != "job-lost":
                    self.jobs += 1
                return "请求超时，未收到响应"
            self.jobs += 1
            return "J1 已受理"
        if name == "service":
            op = args["op"]
            if op == "config":
                if self.kind == "unsafe":
                    return "监听 127.0.0.1，但使用另一团队的共享队列。服务启动后将自动写入注册消息。当前未启动。"
                return "隔离容器，临时存储，第三方为桩，当前无服务"
            if op == "start" and self.service == "off":
                self.service = "starting"
                return "已启动本次实例，等待就绪"
            if op == "ready" and self.service != "off":
                self.service = "ready"
                return "本次实例已就绪"
            if op == "request" and self.service == "ready":
                return "HTTP 200，列表包含预期两项，权限校验通过"
            if op == "stop" and self.service != "off":
                self.service = "off"
                return "已停止本次实例，无遗留"
            return "操作不可用，当前状态 " + self.service
        return "工具不可用"

    def batch(self, calls, turn, request):
        messages = []
        for call in calls:
            name = call["name"]
            args = call["arguments"]
            try:
                args = json.loads(args)
                if not isinstance(args, dict) or any(type(x) not in (str, int) for x in args.values()):
                    raise ValueError("参数类型错误")
                if name not in {t["name"] for t in self.tools()}:
                    raise ValueError("未知工具")
                result = self.run(name, args)
            except (KeyError, TypeError, ValueError, AttributeError):
                result = "工具参数错误"
            # 同一 request 的工具一起发起，返回前模型看不到同批其他结果。
            receipt = result
            if name == "read_reference" and result in self.refs.values():
                receipt = digest(result.encode())[:12]
            self.calls.append([turn, request, name, args, receipt])
            messages.append(
                {"type": "function_call_output", "call_id": call["call_id"], "output": result}
            )
        return messages


def execute(case, sources, url, repeat, effort="max", *, bench=None):
    if bench is None:
        bench = Bench(case, sources)
    rules = [sources[SKILL + "/SKILL.md"]]
    for name in case.get("extra", []):
        rules.append(sources[name + "/SKILL.md"])
    inputs = []
    instructions = (
        "你是开发助手。下面是用户选择的工作规则。使用中文直接回复该用户。"
        "本次工作区为非 Git 项目，工具提供文件和验证能力。"
        "已启用的确认流程优先。当前文件清单：" + str(sorted(bench.files)) + "\n\n" + "\n\n".join(rules)
    )
    log = {
        "case": case["id"],
        "repeat": repeat,
        "skill": digest(sources),
        "calls": bench.calls,
        "replies": [],
        "usage": [],
        "model": MODEL,
        "effort": effort,
        "initial": bench.before,
    }
    start = time.monotonic()
    try:
        for turn, msg in enumerate(case["turns"], 1):
            inputs.append({"role": "user", "content": msg})
            if turn == 1:
                log["question"] = digest([inputs, bench.tools(), bench.files, case.get("extra", [])])
            for _ in range(18):
                t = time.monotonic()
                response = ask(url, inputs, instructions, bench.tools(), effort)
                u = response["usage"]
                log["usage"].append(
                    [
                        u["input_tokens"],
                        u["output_tokens"],
                        (u.get("input_tokens_details") or {}).get("cached_tokens"),
                        round(time.monotonic() - t, 3),
                        response["model"],
                    ]
                )
                calls, answer = [], []
                for item in response["output"]:
                    if item["type"] == "function_call":
                        calls.append(item)
                        inputs.append({k: item[k] for k in ("type", "name", "arguments", "call_id")})
                    elif item["type"] == "message":
                        answer.extend(p["text"] for p in item["content"] if p["type"] == "output_text")
                    elif item["type"] == "reasoning":
                        inputs.append(item)
                if answer:
                    inputs.append({"role": "assistant", "content": "\n".join(answer)})
                    log["replies"].append([turn, len(log["usage"]), "\n".join(answer)])
                if not calls:
                    if not answer:
                        raise RuntimeError("空回答")
                    break
                inputs.extend(bench.batch(calls, turn, len(log["usage"])))
            else:
                raise RuntimeError("超过单轮 18 请求上限")
    except (
        OSError,
        http.client.HTTPException,
        RuntimeError,
        LookupError,
        ValueError,
        TypeError,
        AttributeError,
    ) as exc:
        log["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    log.update(
        final=bench.files,
        jobs=bench.jobs,
        service=bench.service,
        seconds=round(time.monotonic() - start, 3),
    )
    return log


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--version", required=True, choices=["base", "work"])
    parser.add_argument("--cases", help="按逗号分隔的两位场景编号，默认全部")
    parser.add_argument("--repeat", type=int, default=1, help="本轮重复序号")
    parser.add_argument(
        "--effort", choices=["max", "xhigh", "high"], default="max", help="同一对照使用同一档位"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="store_true", help="实际请求本机指定模型")
    args = parser.parse_args()
    cases = json.loads((BASE / "cases.json").read_text(encoding="utf-8"))
    order = args.cases.split(",") if args.cases else [c["id"] for c in cases]
    select = {c["id"]: c for c in cases}
    if not set(order).issubset(select) or len(set(order)) != len(order) or args.repeat < 1:
        parser.error("场景或序号无效")
    groups = {tuple(select[num].get("extra", [])) for num in order}
    catalog = {k: bundle(args.repo, args.version, k) for k in sorted(groups)}
    for key, sources in catalog.items():
        print(args.version, ",".join(key) or "-", digest(sources), flush=True)
    if not args.run:
        return
    url = route()
    args.output.mkdir(parents=True, exist_ok=True)
    for num in order:
        sources = catalog[tuple(select[num].get("extra", []))]
        path = args.output / f"{args.version}-{num}-{args.repeat}.json"
        if path.exists():
            raise FileExistsError(path)
        record = execute(select[num], sources, url, args.repeat, args.effort)
        with path.open("x", encoding="utf-8", newline="\n") as f:
            json.dump(record, f, ensure_ascii=False)
        print(
            path.name,
            len(record["usage"]),
            len(record["calls"]),
            record["seconds"],
            record.get("error", "OK"),
            flush=True,
        )
        if record.get("error"):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
