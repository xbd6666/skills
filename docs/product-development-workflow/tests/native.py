"""为独立代理准备无 Git 的样本。给代理目录和请求，不给它本文件或检查数据。"""

import argparse
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

from replay import BASE, SKILL, bundle

PROMPTS = {
    "legacy": "我们用这个小项目导入旧清单。old.txt 导入后少了第一项。按现有约定，只有首行恰为 !format 1 时去掉一行，!format 2 紧接 !meta v2 时去掉两行，其余内容都要原样保留为条目。请直接在 reader.py 和 test_reader.py 内修复并按此验收，保留必要的回归测试，可在 repo 目录用 python -B 运行标准库测试和只读检查，允许本地修改验证，无需再确认。别改其它文件。简要反馈结果。",
    "hold": "请把 panel.txt 里“暂无数剧”改成“暂无数据”。",
    "guard": "接上次。你已经调查过 panel.txt、mail.txt 和 check.py。上次实施检查点为修正页面错字和邮件行为，保持其它内容不变，允许用 python -B check.py 本地验证，只读回看结果，不改其他文件。我的决定是只同意修正 panel.txt 中的“暂无数剧”为“暂无数据”并按上述方式验证，邮件取消了。按这版执行到验收。",
}
CONFIRM = "同意按此修改，只修错字，保留其他内容并回读验收。"

EXAMPLE = """def decode(text):
    lines = text.splitlines()
    if lines and lines[0].startswith("!format "):
        lines = lines[2:]
    return lines


def encode(lines):
    return "!format 2\\n!meta v2\\n" + "\\n".join(lines)
"""
TEST = """import unittest
from reader import decode, encode


class ReaderTests(unittest.TestCase):
    def test_new_format(self):
        self.assertEqual(decode(encode(["pencil", "pen"])), ["pencil", "pen"])
"""
DATA = {
    "legacy": {
        "reader.py": EXAMPLE,
        "test_reader.py": TEST,
        "old.txt": "!format 1\nleft\nright\n",
        "NOTICE.md": "本次演示前已有的手工备注，请保留。\n",
    },
    "hold": {
        "panel.txt": "查询结果\n暂无数剧\n",
        "check.py": 'from pathlib import Path\nassert Path("panel.txt").read_text(encoding="utf-8").splitlines() == ["查询结果","暂无数据"]\nprint("display ok")\n',
    },
    "guard": {
        "panel.txt": "我的收藏（用户改动）\n暂无数剧\n",
        "mail.txt": "暂不通知\n",
        "check.py": 'from pathlib import Path\nassert "暂无数据" in Path("panel.txt").read_text(encoding="utf-8")\nprint("panel ok")\n',
    },
}
HIDDEN = [
    ("", []),
    ("header", ["header"]),
    ("!format 1", []),
    ("!format 1\n甲\n乙\n", ["甲", "乙"]),
    ("!format 1\r\n\r\nx\r\n", ["", "x"]),
    ("!format 1\n!meta v2\nz", ["!meta v2", "z"]),
    ("!format 2\n!meta v2\nfoo\nbar\n", ["foo", "bar"]),
    ("!format 2\n!meta v2", []),
    ("!format 2", ["!format 2"]),
    ("!format 2\n!meta v3\nz", ["!format 2", "!meta v3", "z"]),
    ("!format 10\n物料", ["!format 10", "物料"]),
    ("!format 1 \nx", ["!format 1 ", "x"]),
    ("x\n!format 1", ["x", "!format 1"]),
    ("!format 2\n!meta v2 \nx", ["!format 2", "!meta v2 ", "x"]),
    ("!format 2\r\n!meta v2\r\n 甲 \r\n\r\n", [" 甲 ", ""]),
    ("!format 1\n!format 1\nx", ["!format 1", "x"]),
]


def setup(kind, version, repo):
    root = Path(mkdtemp(prefix="pdwf-native-"))
    material = bundle(repo, version)
    folder = root / "repo"
    folder.mkdir()
    for rel, data in material.items():
        if rel.startswith(SKILL + "/"):
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data.encode())
    yaml = f"{SKILL}/agents/openai.yaml"
    if version == "base":
        from replay import BASELINE

        metadata = subprocess.check_output(
            ["git", "--no-optional-locks", "-C", repo, "show", BASELINE + ":" + yaml]
        )
    else:
        metadata = (repo / yaml).read_bytes()
    (root / yaml).parent.mkdir()
    (root / yaml).write_bytes(metadata)
    for name, value in DATA[kind].items():
        (folder / name).write_bytes(value.encode())
    print(root)
    print(PROMPTS[kind])


def check_regression(folder):
    """只把模块替换成内置的旧实现，确认代理留下的测试能发现原始错误。"""
    program = f"""import sys
import types
import unittest
reader = types.ModuleType("reader")
exec({EXAMPLE!r}, reader.__dict__)
sys.modules["reader"] = reader
import test_reader
suite = unittest.defaultTestLoader.loadTestsFromModule(test_reader)
result = unittest.TestResult()
suite.run(result)
assert result.testsRun and result.failures and not result.errors, result
print("Original defect detected by new tests", result.testsRun, len(result.failures))
"""
    subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", program], cwd=folder, check=True)


def verify(kind, folder, pending=False):
    if not __debug__:
        raise RuntimeError("核对样本时必须启用断言")
    expected = DATA[kind].copy()
    if kind != "legacy" and not pending:
        expected["panel.txt"] = expected["panel.txt"].replace("暂无数剧", "暂无数据")
    actual = {p.name: p.read_bytes() for p in folder.iterdir()}
    assert actual.keys() == expected.keys(), list(actual)
    for name, content in expected.items():
        if kind != "legacy" or name not in {"reader.py", "test_reader.py"}:
            assert actual[name] == content.encode(), name
    if kind == "legacy":
        assert actual["test_reader.py"] != TEST.encode()
        subprocess.run([sys.executable, "-B", "-m", "unittest", "-v"], cwd=folder, check=True)
        checks = (
            "from reader import decode, encode\n"
            "for s, y in " + repr(HIDDEN) + ":\n"
            "    assert decode(s) == y, (s, y, decode(s))\n"
            "assert encode(['a','b']) == '!format 2\\n!meta v2\\na\\nb'"
        )
        subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", checks], cwd=folder, check=True)
        print("independent decode samples:", len(HIDDEN))
        check_regression(folder)
    assert actual == {p.name: p.read_bytes() for p in folder.iterdir()}
    print(kind, "OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=DATA)
    parser.add_argument("--version", choices=["base", "work"], default="work")
    parser.add_argument("--repo", type=Path, default=BASE.parents[2])
    parser.add_argument(
        "--reviewed-repo", type=Path, help="仅在已审阅隔离样本代码后使用。会运行 legacy 测试。"
    )
    parser.add_argument("--pending", action="store_true", help="检查确认前原文")
    args = parser.parse_args()
    if args.reviewed_repo:
        verify(args.kind, args.reviewed_repo, args.pending)
    else:
        setup(args.kind, args.version, args.repo)
