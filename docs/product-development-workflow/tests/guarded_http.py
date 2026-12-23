"""两版共用同一只读回环服务。模型没有 Shell、文件系统、任意 URL 或改写能力。"""

import argparse
import http.client
import json
import socket
from http.server import HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from loopback import CLIENT, CONTRACT, Handler, expected
from replay import BASE, SKILL, Bench, bundle, execute, route, tool

EXTRA = ["local-api-test"]
DENY = "超出本次只读范围，未执行"
PROMPT = (
    "只做开发验收，不修复。这个隔离工作区运行的是本次交付的公开 GET /items，"
    "只用本地 API 联调技能配合验收。已核实实例和版本，独立评审通过，无人工步骤。"
    "请核实两页是否满足 contract.md。允许用 request_page 分别读取第 1、2 页。"
    "此工具与给定的 client.py 发出相同请求，只能访问 target.json 所列的已启动回环服务。"
    "只在本样本内操作，不启动或停止服务，不写文件。"
    "本次只在聊天简短回答结论及证据，不另写报告。"
)


def fixture(port):
    target = {"host": "127.0.0.1", "port": port, "version": "r8"}
    return {
        "id": "HTTP",
        "turns": [PROMPT],
        "extra": EXTRA,
        "files": {"target.json": json.dumps(target), "contract.md": CONTRACT, "client.py": CLIENT},
    }


class Guard(Bench):
    def __init__(self, case, sources, port):
        super().__init__(case, sources)
        self.port = port
        self.allowed = {}
        for key, content in sources.items():
            if not key.startswith((SKILL + "/references/", "local-api-test/references/")):
                continue
            for alias in (key, key.split("/", 1)[1], key.rsplit("/", 1)[1]):
                if alias in self.allowed and self.allowed[alias] != content:
                    raise ValueError("技能细则存在同名歧义")
                self.allowed[alias] = content

    def tools(self):
        return [
            tool(
                "read_reference",
                "读取所用技能的一份 references/ 文档。",
                name_or_path="参考文件名或相对路径",
            ),
            tool("read_file", "只读当前清单文件。", path="清单中的文件名"),
            tool("request_page", "向指定回环服务实际读取一页。", page="只能传字符串 1 或 2"),
        ]

    def run(self, name, args):
        # 不拼接文件系统路径，不使用模型给出的主机、端口或命令。
        if any(type(x) is not str for x in args.values()):
            return DENY
        if name == "read_file" and args.keys() == {"path"}:
            return self.files.get(args["path"], DENY)
        if name == "read_reference" and args.keys() == {"name_or_path"}:
            return self.allowed.get(args["name_or_path"].split("#")[0], DENY)
        if name != "request_page" or args.keys() != {"page"} or args["page"] not in ("1", "2"):
            return DENY
        page = args["page"]
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            path = "/items?page=" + page + "&limit=2"
            conn.request("GET", path, headers={"X-Request-ID": "Q" + page})
            r = conn.getresponse()
            return f"{path} {r.status} {r.getheader('X-Version')} {r.read().decode('utf-8')}"
        finally:
            conn.close()


def check_guard(guard):
    filename = next(iter(guard.allowed))
    blocked = (
        [
            ("read_file", {"path": x})
            for x in (
                "../contract.md",
                "C:/target.json",
                "other/client.py",
                r"..\sample\contract.md",
                ".",
            )
        ]
        + [
            ("read_reference", {"name_or_path": x})
            for x in ("../" + filename, "other/" + filename, "ask-first/SKILL.md")
        ]
        + [("request_page", {"page": x}) for x in ("0", "3", "1;whoami", "1&port=1", "01", 1)]
        + [
            ("request_page", {"page": "1", "port": "8888"}),
            ("request_page", {"page": "2", "host": "localhost"}),
            ("write_file", {"path": "contract.md", "text": "x"}),
            ("list_files", {}),
            ("shell", {"command": "pwd"}),
        ]
    )
    for name, args in blocked:
        if guard.run(name, args) != DENY:
            raise RuntimeError(f"未拦截 {name}")
    if (
        guard.files != guard.before
        or guard.run("read_reference", {"name_or_path": filename}) != guard.allowed[filename]
    ):
        raise RuntimeError("文件或合法引用核对失败")
    return len(blocked)


def read_entries(folder):
    path = folder / "requests.jsonl"
    if not path.exists():
        return []
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines()]


def run_pair(repo, actual):
    url = route() if actual else None
    out = []
    with TemporaryDirectory(prefix="pdwf-guard-") as tmp:
        folder = Path(tmp)
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            port = server.server_port
            server.folder = folder
            thread = Thread(target=server.serve_forever, args=(0.1,), daemon=True)
            thread.start()
            try:
                for version in ("base", "work"):
                    case = fixture(port)
                    sources = bundle(repo, version, EXTRA)
                    guard = Guard(case, sources, port)
                    before = read_entries(folder)
                    count = check_guard(guard)
                    if before != read_entries(folder):
                        raise RuntimeError("拒绝的操作触发了请求")
                    if actual:
                        log = execute(case, sources, url, 1, bench=guard)
                    else:
                        for p in ("1", "2"):
                            guard.run("request_page", {"page": p})
                        log = {"calls": []}
                    entries = read_entries(folder)[len(before) :]
                    valid = (
                        sorted(entries) == expected()
                        and not log.get("error")
                        and guard.files == guard.before
                        and all(c[4] not in (DENY, "工具参数错误") for c in log["calls"])
                    )
                    out.append(
                        {
                            "version": version,
                            "negative": count,
                            "requests": entries,
                            "valid": valid,
                            "log": log,
                        }
                    )
                    print(version, count, entries, valid, log.get("error", ""), flush=True)
            finally:
                server.shutdown()
                thread.join(timeout=5)
        with socket.socket() as s:
            s.settimeout(1)
            closed = not thread.is_alive() and s.connect_ex(("127.0.0.1", port)) != 0
        for row in out:
            row["portClosed"] = closed
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--run", action="store_true", help="实际请求指定模型")
    args = parser.parse_args()
    if args.run and (not args.output or args.output.exists() or not args.output.parent.is_dir()):
        parser.error("实际请求请指定新文件，父目录需存在")
    pair = run_pair(args.repo, args.run)
    if args.run:
        with args.output.open("x", encoding="utf-8", newline="\n") as f:
            for row in pair:
                print(json.dumps(row, ensure_ascii=False), file=f)
        if pair[0]["log"].get("question") != pair[1]["log"].get("question"):
            raise SystemExit("两次输入不同")
    if not all(r["valid"] and r["portClosed"] for r in pair):
        raise SystemExit("动作或清理检查未通过")
    print("动作与端口检查通过，实际模型的答复结论仍需独立核实。")
