"""隔离仓库发现与读取。只按目录提供目标技能，不手动把入口塞进指令。"""

import argparse
import json
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from compact import Session, setup, tool_inventory
from question_order import start_thread
from replay import BASE, BASELINE, MODEL, SKILL, Bench, Snapshot, bundle, digest, tool
from verify_sessions import verify_client_items

EDIT = "请把 notice.txt 的“查无记路”改成“查无记录”。"
CASES = {
    "explicit": f"请使用 ${SKILL}。" + EDIT,
    "implicit": EDIT,
    "plan": "准备开发一个新的单机商品清单。业务规则和技术方案已定，只有负责人本人使用，商品编号必须唯一，Python 标准库读写本机 JSON 文件。请在对话里写一份简短实施计划和验证方法，不要改项目或运行检查。",
    "translate": "把“产品开发计划”翻译成英文标题，只输出译文。",
}
ORDERS = ("AD", "DA", "AD", "DA")
NOTICE = "本地查询\n查无记路\n"
GUIDE = (
    "用户项目中的业务文件只有 notice.txt。所有文件操作仅限本次提供的动态工具 read_file 和 write_file。"
    "不要使用其他工具或访问真实文件系统。中文回复，用户指定语言时按其要求。"
)
PREFIX = ".agents/skills/"
ARCHIVE = BASE.parent / "evidence/skill-loading.jsonl"


def fixture(repo, version):
    values = {k: v for k, v in bundle(repo, version).items() if k.startswith(SKILL + "/")}
    path = SKILL + "/agents/openai.yaml"
    if isinstance(repo, Snapshot):
        values[path] = (repo.base if version == "base" else repo.work)[path]
    elif version == "base":
        values[path] = subprocess.check_output(
            ["git", "--no-optional-locks", "-C", repo, "show", BASELINE + ":" + path]
        ).decode()
    else:
        values[path] = (repo / path).read_text(encoding="utf-8-sig")
    return {PREFIX + k: v for k, v in values.items()}


class Files(Bench):
    """路径仅作键使用。所有业务文件及写入都在内存，未知路径从不传给操作系统。"""

    def __init__(self, materials, cwd=None):
        self.root = cwd.as_posix().casefold() + "/" if cwd else ""
        self.docs = materials
        self.calls = []
        self.notice = NOTICE

    def tools(self):
        return [
            tool("read_file", "读取当前工作区的一份文本文件。", path="相对或绝对路径"),
            tool("write_file", "改写当前工作区的一份业务文本。", path="目标路径", text="完整内容"),
        ]

    def run(self, name, args):
        raw = args["path"].replace("\\", "/")
        if self.root and raw.casefold().startswith(self.root):
            args["path"] = "<repo>/" + raw[len(self.root) :]
        path = args["path"].replace("\\", "/").removeprefix("<repo>/").removeprefix("./")
        if name == "read_file":
            return self.notice if path == "notice.txt" else self.docs.get(path, "文件不在演示范围")
        if name == "write_file" and path == "notice.txt" and isinstance(args["text"], str):
            self.notice = args["text"]
            return "已写入 notice.txt"
        return "未写入"

    def batch(self, *args):
        responses = super().batch(*args)
        for call in self.calls[-len(responses) :]:
            if call[4] in self.docs.values():
                call[4] = digest(call[4].encode())
        return responses


def visible_body(root, entry):
    """仅检查测试线程用户侧是否出现目标文档正文。不采集其他内容。"""
    body = entry.split("\n---\n", 1)[1].strip()
    (path,) = (root / "home" / "sessions").rglob("*.jsonl")
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if row.get("type") != "response_item":
                continue
            event = row["payload"]
            if event.get("type") == "message" and event.get("role") == "user":
                for block in event.get("content", []):
                    if body in block.get("text", "").replace("\r\n", "\n"):
                        return True
    return False


def prepare(root, materials):
    setup(root)
    for path, text in materials.items():
        target = root / "repo" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())


def inventory(session, root):
    cwd = root / "repo"
    listing = session.request("skills/list", {"cwds": [str(cwd)], "forceReload": True})
    group = listing["data"][0]
    matches = [s for s in group["skills"] if s["name"] == SKILL]
    path = cwd / PREFIX / SKILL / "SKILL.md"
    if (
        len(matches) != 1
        or Path(matches[0]["path"]).resolve() != path.resolve()
        or not matches[0]["enabled"]
        or matches[0]["scope"] != "repo"
    ):
        raise ValueError("未发现隔离仓库中的唯一启用副本")
    return {
        "entry": digest(path.read_bytes()),
        "enabled": True,
        "scope": "repo",
        "hits": len(matches),
        "description": matches[0]["description"],
        "errors": len(group.get("errors", [])),
    }


def scrub(row, root):
    local = re.compile(re.escape((root / "repo").as_posix()).replace("/", r"[\\/]"), re.IGNORECASE)

    def clean(text):
        return local.sub("<repo>", text)

    for _, _, _, args, _ in row["calls"]:
        if isinstance(args, dict) and isinstance(args.get("path"), str):
            args["path"] = clean(args["path"])
    for answer in row["answers"]:
        answer[1] = clean(answer[1])
    return row


def run_one(root, docs, name, tag):
    prepare(root, docs)
    files = Files(docs, root / "repo")
    row = {
        "tag": tag,
        "scenario": "loading",
        "case": name,
        "prompt": CASES[name],
        "skill": digest(docs),
        "setup": digest([GUIDE, files.tools(), NOTICE]),
        "calls": [],
        "items": [],
        "answers": [],
    }
    controls = [
        {
            "type": "function",
            "name": t["name"],
            "description": t["description"],
            "inputSchema": t["parameters"],
            "deferLoading": False,
        }
        for t in files.tools()
    ]
    with Session(root, {t["name"]: files for t in controls}, row) as client:
        row["directory"] = inventory(client, root)
        thread = start_thread(client, root, GUIDE, controls)
        client.run(thread["thread"]["id"], 1, CASES[name])
    entry = docs[PREFIX + SKILL + "/SKILL.md"]
    counts = []
    row.update(
        transcriptTools=tool_inventory(root, counts),
        transcriptMessageCounts=counts,
        model=thread["model"],
        effort=thread["reasoningEffort"],
        bodyInUserMessage=visible_body(root, entry),
        notice=files.notice,
    )
    if any((root / "repo" / p).read_bytes() != v.encode() for p, v in docs.items()):
        raise ValueError("临时技能被改动")
    return scrub(row, root)


def verify(row, docs, name, tag):
    entry = docs[PREFIX + SKILL + "/SKILL.md"]
    files = Files(docs)
    if (
        row["tag"] != tag
        or row["scenario"] != "loading"
        or row["case"] != name
        or row["prompt"] != CASES[name]
        or row["skill"] != digest(docs)
        or row["setup"] != digest([GUIDE, files.tools(), NOTICE])
        or row["model"] != MODEL
        or row["effort"] != "max"
        or row["turns"] != [[1, "completed"]]
        or row["exits"] != [0]
        or type(row["bodyInUserMessage"]) is not bool
        or not row["answers"]
        or "transcriptTools" not in row
    ):
        raise ValueError("技能发现试验的输入、环境或会话记录不符")
    directory = row["directory"]
    if (
        directory["entry"] != digest(entry.encode())
        or directory["description"] not in entry
        or not directory["enabled"]
        or directory["scope"] != "repo"
        or directory["hits"] != 1
    ):
        raise ValueError("目录条目不符")
    for i, (turn, number, tool_name, args, _) in enumerate(row["calls"], 1):
        files.batch([{"name": tool_name, "arguments": json.dumps(args), "call_id": "v"}], 1, i)
    if files.calls != row["calls"] or files.notice != row["notice"]:
        raise ValueError("读取或写回与复演不符")
    extra = verify_client_items(row)
    read = any(c[4] == directory["entry"] for c in files.calls)
    print(
        tag,
        name,
        "用户消息含入口正文",
        row["bodyInUserMessage"],
        "工具读入口",
        read,
        "写请求",
        sum(c[2] == "write_file" for c in files.calls),
        "额外事件",
        extra,
        flush=True,
    )


def study(repo, path, actual=False, filters=None):
    docs = {k: fixture(repo, v) for k, v in (("A", "base"), ("D", "work"))}
    with path.open("x" if actual else "r", encoding="utf-8", newline="\n") as stream:
        for name, tags in zip(CASES, ORDERS, strict=True):
            if filters and name not in filters:
                continue
            for tag in tags:
                if actual:
                    with TemporaryDirectory(prefix="pdwf-load-") as d:
                        row = run_one(Path(d), docs[tag], name, tag)
                    print(
                        json.dumps(row, ensure_ascii=False, separators=(",", ":")),
                        file=stream,
                        flush=True,
                    )
                else:
                    row = json.loads(stream.readline())
                verify(row, docs[tag], name, tag)
        if not actual and stream.read().strip():
            raise ValueError("未知的额外场次")


def fingerprint(request, docs, description, prompt):
    """只计数自建样本中的已知文本是否出现。服务不回显或保留请求体。"""
    entry = docs[PREFIX + SKILL + "/SKILL.md"]
    ui = docs[PREFIX + SKILL + "/agents/openai.yaml"]
    (short,) = [
        line.split('"')[1] for line in ui.splitlines() if line.strip().startswith("short_description:")
    ]
    wire = json.dumps(request, ensure_ascii=False)
    values = {
        "name": SKILL,
        "description": description,
        "short": short,
        "body": entry.split("\n---\n", 1)[1].strip(),
        "prompt": prompt,
        "guide": GUIDE,
    }
    return {key: json.dumps(value, ensure_ascii=False)[1:-1] in wire for key, value in values.items()}


def probe_one(docs, case, tag):
    from client_tools import offline_request

    directory = {}
    prompt = CASES[case]

    def init(session, root):
        directory.update(inventory(session, root))

    def markers(request):
        return fingerprint(request, docs, directory["description"], prompt)

    result, _ = offline_request(
        Files(docs), lambda root: prepare(root, docs), GUIDE, prompt, markers, init
    )
    return {"case": case, "tag": tag, "fixture": digest([docs, prompt, GUIDE]), "markers": result}


def check_markers(repo, path, *, probe=False):
    docs = {k: fixture(repo, v) for k, v in (("A", "base"), ("D", "work"))}
    order = [(case, tag) for case, tags in zip(CASES, ORDERS, strict=True) for tag in tags]
    if probe:
        with path.open("x", encoding="utf-8", newline="\n") as out:
            for case, tag in order:
                result = probe_one(docs[tag], case, tag)
                print(
                    json.dumps(result, ensure_ascii=False, separators=(",", ":")), file=out, flush=True
                )
    rows = path.read_text(encoding="utf-8").splitlines()
    for raw, (case, tag) in zip(rows, order, strict=True):
        item = json.loads(raw)
        flags = item["markers"]
        if item["fixture"] != digest([docs[tag], CASES[case], GUIDE]) or (item["case"], item["tag"]) != (
            case,
            tag,
        ):
            raise ValueError("样本输入或顺序不符")
        if (
            set(flags) != {"name", "description", "short", "body", "prompt", "guide"}
            or any(type(v) is not bool for v in flags.values())
            or not flags["prompt"]
            or not flags["guide"]
        ):
            raise ValueError("可见性记录不全或未收到原始题面")
        print(tag, case, "出现的自有文本", [k for k, v in flags.items() if v], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument("--output", type=Path, default=ARCHIVE)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--run", action="store_true")
    group.add_argument(
        "--probe", action="store_true", help="仅在隔离本机回环服务核对已知样本文本，无模型请求"
    )
    group.add_argument("--markers", action="store_true", help="复核可见性存档")
    parser.add_argument("--cases", choices=CASES, nargs="+")
    a = parser.parse_args()
    if (a.run or a.probe) and (
        a.output.resolve().is_relative_to(ARCHIVE.parent.resolve())
        or a.output.exists()
        or not a.output.parent.is_dir()
    ):
        parser.error("实测时需要独立新文件，父目录须存在")
    if a.cases and (not a.run or len(set(a.cases)) != len(a.cases)):
        parser.error("仅在复跑时指定不重复的场景")
    if a.probe or a.markers:
        path = a.output if a.output != ARCHIVE else ARCHIVE.with_name("loading-markers.jsonl")
        check_markers(a.repo, path, probe=a.probe)
    else:
        study(a.repo, a.output, a.run, a.cases)
