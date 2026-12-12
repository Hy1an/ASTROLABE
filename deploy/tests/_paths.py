#!/usr/bin/env python3
"""_paths.py —— 单测的统一模块搜索路径解析。

三套部署形态都要能跑同一份测试：
  1. 仓库布局：<repo>/deploy/tests → <repo>/deploy/{ops,market,runtime} + <repo>/research
  2. 容器内：/freqtrade/ftops（= PRIMARY /srv/ft-dryrun/ops 的挂载点）
  3. PRIMARY 主机：/srv/ft-dryrun/ops、/srv/okx-market、/srv/research

用法（放在 import 被测模块之前）：
    from _paths import add_paths
    add_paths()

脚本方式运行时 sys.path[0] 就是本文件所在目录，所以 `from _paths import ...` 直接可用；
若以 `python -m unittest` 从别处运行，请把 tests 目录加入 PYTHONPATH。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))

# 按优先级排列的候选目录（先仓库布局，再容器，再主机）
CANDIDATES = (
    os.path.join(REPO_ROOT, "deploy", "ops"),
    os.path.join(REPO_ROOT, "deploy", "market"),
    os.path.join(REPO_ROOT, "deploy", "runtime"),  # 2026-11-24 由 deploy/research 改名
    os.path.join(REPO_ROOT, "research"),
    "/freqtrade/ftops",
    "/srv/ft-dryrun/ops",
    "/srv/okx-market",
    "/srv/research",
)


# PRIMARY 上 ft-agent 的部署文件名是 agent.py（不在 ops/ 里），仓库镜像叫 ft_agent.py。
# 为了让同一份测试在两种形态下都能 import ft_agent，这里按需把 agent.py 注册成该模块名。
ALIASES = {"ft_agent": ("/srv/ft-agent/agent.py",)}


def _register_aliases():
    import importlib.util

    for mod_name, paths in ALIASES.items():
        if mod_name in sys.modules:
            continue
        try:
            __import__(mod_name)
            continue
        except ImportError:
            pass
        for path in paths:
            if not os.path.isfile(path):
                continue
            spec = importlib.util.spec_from_file_location(mod_name, path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
                break


def add_paths():
    """把存在的候选目录插到 sys.path 最前面；返回实际采用的目录列表。"""
    used = []
    for p in CANDIDATES:
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
            used.append(p)
    _register_aliases()
    return used


if __name__ == "__main__":
    for p in add_paths():
        print(p)
