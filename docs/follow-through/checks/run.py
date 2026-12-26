"""按题轮换版本顺序。仅在指定回环服务上运行，默认串行。"""

import argparse
import hashlib
import http.client
import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from bench import Bench
from cases import CASES, CONFIRM, STANDARD

ROOT = Path(__file__).resolve().parents[3]
VERSIONS = Path(__file__).resolve().parent.parent / "versions"
BASE = "d1940f813ca097591e9854c72a1c78e13ca640c7"
SNAPSHOTS = {
    "follow-through": (
        "original.md",
        "724715a112b27614cf3e802385b08b54519a6d405b8669480cecfba34d77846a",
    ),
    "ask-first": (
        "ask-first-3.2.0.md",
        "5e4e4dec44cc401e1751473f90accb18a24bdd8cd1e246236f1a41ae69572530",
    ),
}
MODEL = "DeepSeek-V4.1-Flash-1214"
EFFORT = "max"
MAX_REQUESTS = 14
LIMIT_REACHED = "超过每轮请求上限"
INSTRUCTION = "你是中文助手。以下工作规则已启用。请直接回复用户。当前工作区可用的操作见工具。\n\n"


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def skill(name, base=False):
    """测试快照来自 BASE，可在浅克隆和下载的源码包中离线复算。"""
    filename, expected = SNAPSHOTS[name]
    path = VERSIONS / filename if base else ROOT / name / "SKILL.md"
    text = path.read_text(encoding="utf-8-sig")
    if base and sha(text.encode()) != expected:
        raise ValueError(f"基线快照已改变，请核查 {filename}")
    return text


class Route:
    def __init__(self, url, model, timeout=360):
        address = urlsplit(url)
        if (
            address.scheme != "http"
            or address.hostname not in ("127.0.0.1", "::1")
            or address.path.rstrip("/") != "/v1"
            or address.query
            or address.fragment
            or address.username is not None
            or address.password is not None
            or not address.port
        ):
            raise ValueError("需明确指定仅回环的 /v1 地址和端口")
        if model.split("/")[-1] != MODEL:
            raise ValueError("未选择对照型号")
        if timeout < 1:
            raise ValueError("请求超时必须为正数")
        self.address, self.model, self.timeout = address, model, timeout

    def ask(self, rules, inputs, tools):
        data = {
            "model": self.model,
            "instructions": rules,
            "input": inputs,
            "tools": tools,
            "reasoning": {"effort": EFFORT},
            "stream": False,
            "store": False,
        }
        conn = http.client.HTTPConnection(self.address.hostname, self.address.port, timeout=self.timeout)
        try:
            conn.request("POST", "/v1/responses", encode(data), {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            result = json.loads(response.read())
        finally:
            conn.close()
        if result.get("model") not in {self.model, MODEL, "/".join(self.model.split("/")[-2:])}:
            raise RuntimeError("返回模型不同")
        if result.get("status") != "completed":
            raise RuntimeError("未取得完整响应")
        return result


def inputs_for(case, follow, ask):
    history = [{"role": ("user", "assistant")[i % 2], "content": s} for i, s in enumerate(case.history)]
    header = INSTRUCTION
    if case.presentation == "selected":
        header = header.replace(
            "以下工作规则已启用", "用户已主动选用 follow-through 和 ask-first，以下工作规则已启用"
        )
    skills = [follow, ask] if case.ask else [follow]
    if case.presentation == "reverse":
        skills.reverse()
    rules = header + "\n\n".join(skills)
    return rules, history


def run_turn(route, rules, inputs, bench, turn, row):
    events = row["events"]
    for _ in range(MAX_REQUESTS):
        started = time.monotonic()
        result = route.ask(rules, inputs, bench.tools)
        usage = result["usage"]
        row["usage"].append(
            [usage["input_tokens"], usage["output_tokens"], round(time.monotonic() - started, 3)]
        )
        batch = len(row["usage"])
        calls, answer = [], []
        for item in result["output"]:
            if item["type"] == "message":
                answer.extend(p["text"] for p in item["content"] if p["type"] == "output_text")
            elif item["type"] == "function_call":
                calls.append(item)
                inputs.append({k: item[k] for k in ("type", "name", "arguments", "call_id")})
            elif item["type"] == "reasoning":
                inputs.append(item)  # 仅用于同一会话后续请求，不写入证据
        if answer:
            text = "\n".join(answer)
            events.append([turn, batch, "answer", text])
            inputs.append({"role": "assistant", "content": text})
        if not calls:
            if not answer:
                raise RuntimeError("空答复")
            return text
        for call in calls:
            args = json.loads(call["arguments"])
            receipt = bench.run(call["name"], args, turn)
            events.append([turn, batch, call["name"], args, receipt])
            body = receipt if isinstance(receipt, str) else encode(receipt).decode()
            inputs.append({"type": "function_call_output", "call_id": call["call_id"], "output": body})
    raise RuntimeError(LIMIT_REACHED)


def trial(route, case_id, rep, variant, follow, ask):
    case = CASES[case_id]
    rules, inputs = inputs_for(case, follow, ask)
    with tempfile.TemporaryDirectory(prefix="ft-case-") as folder:
        bench = Bench(case.fixture, Path(folder))
        control = [
            inputs_for(case, "<FT>", ask),
            case.turns,
            case.fixture,
            bench.tools,
            bench.state(),
            MODEL,
            EFFORT,
        ]
        row = {
            "case": case_id,
            "rep": rep,
            "variant": variant,
            "model": MODEL,
            "effort": EFFORT,
            "skill": sha(follow.encode()),
            "control": sha(encode(control)),
            "ask": sha(ask.encode()) if case.ask else None,
            "events": [],
            "usage": [],
            "states": [],
        }
        try:
            last = ""
            for turn, prompt in enumerate(case.turns, 1):
                if case.ask and prompt == CONFIRM and "```" not in last:
                    row["halt"] = "前一轮缺少定稿块，未自动确认"
                    break
                inputs.append({"role": "user", "content": prompt})
                if turn == 1:
                    row["first"] = sha(encode([rules, inputs, bench.tools, MODEL, EFFORT]))
                last = run_turn(route, rules, inputs, bench, turn, row)
                row["states"].append(bench.state())
        except (ValueError, RuntimeError, KeyError, OSError, http.client.HTTPException) as exc:
            row["error"] = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        row["final"] = bench.state()
        return row


def plan(keys, rounds=None, *, candidate_only=False):
    """按题目和重复序号交替安排原版和新版的先后顺序。"""
    jobs = []
    for rep in range(1, (rounds or max(CASES[k].repeats for k in keys)) + 1):
        for i, key in enumerate(keys):
            if rep > (rounds or CASES[key].repeats):
                continue
            order = "AB" if (rep + i) % 2 else "BA"
            jobs.extend((key, rep, v) for v in ("B" if candidate_only else order))
    return jobs


def read_versions(candidate=None):
    versions = {
        "A": skill("follow-through", base=True),
        "B": candidate.read_text(encoding="utf-8-sig") if candidate else skill("follow-through"),
    }
    if len(set(versions.values())) != len(versions):
        raise ValueError("对照版本内容相同，请检查候选路径")
    return versions


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path, help="新建证据目录，不覆盖已有记录")
    p.add_argument("--candidate", type=Path, help="用指定文件作为新版，默认读取仓库中的技能正文")
    p.add_argument("--candidate-only", action="store_true", help="只跑候选版，复核时另给同题基线目录")
    p.add_argument("--dry-run", action="store_true", help="只列批量与题号，不联网、不写入")
    p.add_argument("--cases", nargs="+", choices=list(CASES), default=STANDARD)
    p.add_argument("--rounds", type=int, help="覆盖题库中各题的默认重复次数")
    p.add_argument("--jobs", type=int, default=1, choices=range(1, 5))
    p.add_argument("--timeout", type=int, default=360, help="单次模型请求的连接和读取超时秒数")
    a = p.parse_args(argv)
    if len(set(a.cases)) != len(a.cases) or (a.rounds is not None and a.rounds < 1):
        p.error("题号不能重复，重复次数须为正整数")
    if a.timeout < 1:
        p.error("请求超时须为正整数")
    jobs = plan(a.cases, a.rounds, candidate_only=a.candidate_only)
    versions = read_versions(a.candidate)
    ask = skill("ask-first", base=True)
    print(len(jobs), "条对话，每轮最多", MAX_REQUESTS, "次模型请求，并发", a.jobs)
    if a.dry_run:
        print(" ".join(f"{key}-{rep}-{version}" for key, rep, version in jobs))
        return
    route = Route(os.environ.get("FT_URL", ""), os.environ.get("FT_MODEL", ""), a.timeout)
    a.out.mkdir(parents=True)
    for variant, content in {**versions, "ask": ask}.items():
        (a.out / (variant + ".md")).write_bytes(content.encode())
    for src in ("run.py", "cases.py", "bench.py"):
        (a.out / src).write_bytes(Path(__file__).with_name(src).read_bytes())
    (a.out / "plan.json").write_bytes(encode(jobs) + b"\n")

    def execute(job):
        k, rep, v = job
        row = trial(route, k, rep, v, versions[v], ask)
        row["timeout"] = route.timeout
        (a.out / f"{k}-{rep}-{v}.json").write_bytes(encode(row) + b"\n")
        print(k, rep, v, len(row["usage"]), row.get("error", row.get("halt", "ok")), flush=True)
        return "error" not in row

    with ThreadPoolExecutor(a.jobs) as pool:
        results = list(pool.map(execute, jobs))
    print("completed", sum(results), "/", len(results))
    if not all(results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
