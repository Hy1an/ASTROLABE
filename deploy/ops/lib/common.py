#!/usr/bin/env python3
"""ops/lib/common.py —— ops 层共享常量与告警投递（2026-11-24 P1 收敛）。

为什么需要它
------------
此前 51 个 ops 脚本各自内联 `/srv/ft-dryrun`，26 个文件各写一份 ISO 时间戳，
告警投递有 import / subprocess / shell 三套口径。改一个路径要改 51 个文件，
而漏改一处就是线上 `No such file`。本模块是这些事实的唯一来源。

约定
----
- 所有路径都从 `APP` 派生；主机上仍默认 `/srv/ft-dryrun`，可用环境变量
  `FT_ROOT`（测试/演练）覆盖，与 `contract_check.py` 的 `FT_REPORTS` 同思路。
- 本模块只做「读常量 + 发告警」，不做业务判断；导入它不应产生副作用。
"""
from __future__ import annotations

import os
import subprocess

APP = os.environ.get("FT_ROOT", "/srv/ft-dryrun").rstrip("/")
OPS = os.path.join(APP, "ops")
REPORTS = os.path.join(APP, "reports")
FARM = os.path.join(APP, "farm")
ENV_PATH = os.path.join(APP, ".env")
CONFIG_PATH = os.path.join(APP, "user_data", "config.json")
RISK_STATE_PATH = os.path.join(APP, "user_data", "reports", "risk_state.json")

# /srv 是主机级路径（不是 APP 的子目录）
SRV = os.environ.get("FT_SRV", "/srv")
INCOMING = os.path.join(SRV, "incoming")

# 宿主解释器：systemd unit 与链脚本都用 /usr/bin/python3
PY = os.environ.get("FT_PY", "/usr/bin/python3")
ALERT_SCRIPT = os.path.join(OPS, "alert.py")


def read_env(path: str | None = None) -> dict:
    """解析 .env 为 dict（不加载到 os.environ，避免污染子进程）。缺失时返回空 dict。"""
    out: dict[str, str] = {}
    try:
        with open(path or ENV_PATH, "r", encoding="utf-8", errors="ignore") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def send_alert(tag: str, msg: str, level: str = "info", timeout: int = 60) -> bool:
    """经 alert.py 投递一条告警。返回是否成功调用（不重试，重试由 alert.py 负责）。"""
    try:
        subprocess.run([PY, ALERT_SCRIPT, tag, msg, "--level", level],
                       check=False, timeout=timeout)
        return True
    except Exception as exc:  # 告警失败不改变调用方退出码
        print("alert delivery failed: %s" % exc)
        return False


def require(path: str, why: str = "") -> str:
    """断言运行期产物存在；缺失时抛出带人话说明的 FileNotFoundError。

    用于「不要把缺失当成健康」：调用方应让它失败并告警，而不是兜底成 PASS。
    """
    if not os.path.exists(path):
        raise FileNotFoundError("缺少 %s（%s）" % (path, why or "运行期产物"))
    return path


def is_single_node() -> bool:
    """判断是否为单机运行模式（显式 FT_SINGLE_NODE=1 或 .env 中声明）。"""
    env_val = os.environ.get("FT_SINGLE_NODE")
    if env_val is not None:
        return env_val.strip().lower() in ("1", "true", "yes", "on")
    cfg_val = read_env().get("FT_SINGLE_NODE", "")
    return cfg_val.strip().lower() in ("1", "true", "yes", "on")
