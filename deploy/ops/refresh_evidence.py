#!/usr/bin/env python3
"""refresh_evidence.py —— 刷新测量证据（让自主决策链有新鲜依据）。

现状（2026-11-22 发现）：reports/calib_blend.json 是 11-14 生成的，7 天后过期，
autoapply 的 MAX_EVIDENCE_AGE_S（8 天）与 autonomy_readiness 都要求证据新鲜，
所以「AI 做决策」根本没有可用输入。这个脚本把它变成每日自动刷新。

做什么
------
1. 在 ft-dryrun 容器里跑 ops/calib_blend.py（容器内有 pandas；宿主没有）；
2. 解析其 JSON 输出，原子写入 /srv/ft-dryrun/reports/calib_blend.json（含 generated_at）；
3. 打印一行摘要（verdict/dsr/样本量）。

注意：这只刷新**测量结果**，不改变任何交易参数；verdict 由 calib_blend 的预注册判据决定，
它是 undecided 就是 undecided，脚本不会美化。

用法：refresh_evidence.py [--quiet]
退出码：0 成功（无论 verdict 是什么）；非 0 表示容器不可用或输出不可解析（链路继续跑）。
"""
import json
import os
import subprocess
import sys
import time

APP = "/srv/ft-dryrun"
OUT = os.path.join(APP, "reports", "calib_blend.json")
CONTAINER = "ft-dryrun"
SITE = "/home/ftuser/.local/lib/python3.14/site-packages"

def iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def run_calib():
    argv = ["docker", "exec", "-u", "0", "-e", "PYTHONPATH=" + SITE,
            CONTAINER, "python3", "/freqtrade/ftops/calib_blend.py"]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError("calib_blend rc=%d: %s" % (p.returncode, (p.stderr or "")[-300:]))
    return json.loads(p.stdout)

def main():
    quiet = "--quiet" in sys.argv[1:]
    try:
        doc = run_calib()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "at": iso_now(), "error": str(exc)[:300]},
                         ensure_ascii=False))
        return 1
    doc.setdefault("generated_at", iso_now())
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    try:
        os.chmod(OUT, 0o644)
    except OSError:
        pass
    summary = {"ok": True, "at": doc.get("generated_at"), "verdict": doc.get("verdict"),
               "dsr": doc.get("dsr"), "n_samples": (doc.get("all") or {}).get("n"),
               "n_trials": doc.get("n_trials"), "written": OUT}
    if not quiet:
        print(json.dumps(summary, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    sys.exit(main())
