#!/usr/bin/env python3
"""strategy_gate.py —— 策略变体的静态安全闸门（只用于回测农场，永不进实盘）。

为什么需要
----------
让 Hermes 写策略变体，等于允许它往**会被执行**的位置放代码。农场 worker 在 Worker 的
docker 容器里跑 freqtrade，容器本身隔离，但策略代码是 python，可以干容器内任何事
（读环境变量、连内网、写文件）。所以必须有一道**静态预检**，在代码进入农场之前把它剥一遍：

1. **只允许计算**：import 白名单（math/statistics/numpy/pandas/freqtrade/datetime/...），
   其余一律拒绝——尤其 os/subprocess/socket/requests/urllib/shutil/pathlib/importlib/ctypes/pickle；
2. **禁危险内建**：eval/exec/compile/__import__/open/input/breakpoint/globals/locals；
3. **禁 dunder 穿透**：属性名不得形如 `__xxx__`（白名单极少数，如 `__init__`）；
4. **必须像策略**：存在继承 IStrategy 的类、声明 INTERFACE_VERSION；
5. **体积与编码**：≤64KB、纯 ASCII+UTF-8、无 CRLF。

用法
----
    python3 strategy_gate.py check <file>     # exit 0 通过 / 2 拒绝（stdout 打印原因）
    python3 strategy_gate.py scan <dir>       # 扫描目录，打印每份结论

注意：这道闸门是**必要但不充分**的——它挡不住所有恶意代码形态。真正的隔离靠三件事：
① 只在 Worker 的临时容器里跑；② 变体永远不写入 PRIMARY 的实盘策略目录；
③ 变体只能经农场任务引用，farm_propose 与 serve_backup 双重白名单。
"""

import ast
import os
import py_compile
import re
import sys
import tempfile

MAX_BYTES = 64 * 1024
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,48}\.py$")

ALLOWED_IMPORTS = {
    "math", "statistics", "datetime", "typing", "numbers", "decimal",
    "collections", "functools", "itertools", "operator", "random", "json",
    "numpy", "np", "pandas", "pd", "talib",
    "freqtrade", "pandas_ta", "technical",
    "logging", "warnings",
}
BANNED_IMPORTS = {
    "os", "sys", "subprocess", "socket", "ssl", "http", "urllib", "urllib3",
    "requests", "httpx", "aiohttp", "ftplib", "telnetlib", "smtplib",
    "shutil", "pathlib", "tempfile", "glob", "io", "importlib", "ctypes",
    "multiprocessing", "threading", "asyncio", "concurrent", "pickle",
    "marshal", "shelve", "sqlite3", "builtins", "pty", "signal", "resource",
    "platform", "getpass", "pwd", "grp", "paramiko", "docker", "boto3",
}
BANNED_CALLS = {
    "eval", "exec", "compile", "__import__", "open", "input", "breakpoint",
    "globals", "locals", "vars", "exit", "quit", "help",
}
DUNDER_OK = {"__init__", "__name__", "__doc__", "__module__", "__qualname__"}


def _fail(msg):
    print("REJECT: %s" % msg)
    return 2


def check(path):
    if not os.path.isfile(path):
        return _fail("文件不存在")
    name = os.path.basename(path)
    if not NAME_RE.match(name):
        return _fail("文件名不合法（须 ^[A-Za-z][A-Za-z0-9_]{2,48}\\.py$）: %s" % name)
    size = os.path.getsize(path)
    if size > MAX_BYTES:
        return _fail("文件过大 %d > %d 字节" % (size, MAX_BYTES))
    raw = open(path, "rb").read()
    if b"\r\n" in raw:
        return _fail("含 CRLF 换行（须 LF）")
    try:
        src = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _fail("不是合法 UTF-8")

    try:
        tree = ast.parse(src, filename=name)
    except SyntaxError as exc:
        return _fail("语法错误：%s" % exc)

    has_strategy = False
    interface = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            else:
                if node.level:
                    return _fail("禁止相对 import（第 %d 行）" % node.lineno)
                mods = [(node.module or "").split(".")[0]]
            for m in mods:
                if m in BANNED_IMPORTS:
                    return _fail("禁止 import %s（第 %d 行）" % (m, node.lineno))
                if m and m not in ALLOWED_IMPORTS and not m.startswith("freqtrade"):
                    return _fail("不在白名单的 import：%s（第 %d 行）" % (m, node.lineno))
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in BANNED_CALLS:
                return _fail("禁止调用 %s()（第 %d 行）" % (fn.id, node.lineno))
            if isinstance(fn, ast.Attribute) and fn.attr in BANNED_CALLS:
                return _fail("禁止调用 .%s()（第 %d 行）" % (fn.attr, node.lineno))
        elif isinstance(node, ast.Attribute):
            a = node.attr
            if a.startswith("__") and a.endswith("__") and a not in DUNDER_OK:
                return _fail("禁止访问 dunder 属性 %s（第 %d 行）" % (a, node.lineno))
        elif isinstance(node, ast.ClassDef):
            for b in node.bases:
                bname = b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", "")
                if bname == "IStrategy":
                    has_strategy = True
                    # freqtrade 用「文件名去 .py」当策略类名，必须完全一致
                    if node.name != os.path.basename(path)[:-3]:
                        return _fail("类名 %s 与文件名 %s 不一致（freqtrade 要求同名）"
                                     % (node.name, os.path.basename(path)[:-3]))
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "INTERFACE_VERSION":
                    interface = True

    if not has_strategy:
        return _fail("没有继承 IStrategy 的类")
    if not interface:
        return _fail("没有声明 INTERFACE_VERSION")

    # 最后过一遍字节码编译（在临时目录，不写 __pycache__ 到原位置）
    with tempfile.TemporaryDirectory() as td:
        try:
            py_compile.compile(path, cfile=os.path.join(td, "x.pyc"), doraise=True)
        except py_compile.PyCompileError as exc:
            return _fail("编译失败：%s" % exc)

    print("PASS: %s (%d bytes)" % (name, size))
    return 0


def scan(d):
    if not os.path.isdir(d):
        print("目录不存在：%s" % d)
        return 2
    bad = 0
    for n in sorted(os.listdir(d)):
        if not n.endswith(".py"):
            continue
        rc = check(os.path.join(d, n))
        if rc != 0:
            bad += 1
    print("\n扫描完成：%d 个文件，%d 个未通过" % (
        len([x for x in os.listdir(d) if x.endswith('.py')]), bad))
    return 0 if bad == 0 else 2


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    cmd, target = sys.argv[1], sys.argv[2]
    if cmd == "check":
        return check(target)
    if cmd == "scan":
        return scan(target)
    print("未知命令 %r" % cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main())
