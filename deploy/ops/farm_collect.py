#!/usr/bin/env python3
"""归档回测农场结果并重建试验总账 trial_ledger.json（幂等，重复跑无副作用）。

- /srv/incoming/farm_result_<id>.json -> /srv/ft-dryrun/reports/farm/<id>.json
- 对应任务 /srv/ft-dryrun/farm/queue/<id>.json -> farm/done/
- 归档后删除 incoming 里的中转文件，并全量扫描 reports/farm/*.json 重建 trial_ledger.json。
"""
import glob
import json
import math
import os
import shutil
import sys
from datetime import datetime, timezone

INCOMING = "/srv/incoming"
QUEUE = "/srv/ft-dryrun/farm/queue"
DONE = "/srv/ft-dryrun/farm/done"
REPO = "/srv/ft-dryrun/reports/farm"
USER_REPORTS = "/srv/ft-dryrun/user_data/reports"


def rebuild_trial_ledger(report_dir=None, extra_mirror_dir=None):
    """扫描已归档的农场实验报告，统计多重检验次数 N 与夏普分布，写入 trial_ledger.json。"""
    rdir = report_dir or REPO
    os.makedirs(rdir, exist_ok=True)
    total_files = 0
    trials = []
    for path in sorted(glob.glob(os.path.join(rdir, "*.json"))):
        name = os.path.basename(path)
        if name in ("worker_sha.json", "trial_ledger.json"):
            continue
        total_files += 1
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind") or "backtest"
        if kind in ("lookahead", "recursive"):
            continue
        sr = doc.get("sharpe")
        trades = doc.get("total_trades")
        if not isinstance(sr, (int, float)) or not math.isfinite(sr):
            continue
        # 过滤极端冒烟哨兵（如 bt-20261110-smoke 仅 1 笔亏单 sharpe=-100）
        if not isinstance(trades, (int, float)) or trades < 5 or abs(sr) >= 20.0:
            continue
        trials.append({
            "task": doc.get("task") or name[:-5],
            "kind": kind,
            "trades": int(trades),
            "sharpe": round(float(sr), 6),
            "profit_total": doc.get("profit_total"),
            "calmar": doc.get("calmar"),
            "timerange": doc.get("timerange"),
            "backtest_at": doc.get("backtest_at"),
        })

    sharpes = [t["sharpe"] for t in trials]
    n = len(sharpes)
    if n >= 1:
        mean_sr = sum(sharpes) / n
        max_sr = max(sharpes)
    else:
        mean_sr, max_sr = 0.0, 0.0
    if n >= 2:
        var_sr = sum((s - mean_sr) ** 2 for s in sharpes) / (n - 1)
        std_sr = math.sqrt(max(0.0, var_sr))
    else:
        std_sr = 0.35  # 样本不足时的保守先验标准差

    ledger = {
        "kind": "trial_ledger",
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_files": total_files,
        "n_trials": max(1, n),
        "valid_trials": n,
        "sharpe_mean": round(mean_sr, 6),
        "sharpe_std": round(std_sr, 6),
        "sharpe_max": round(max_sr, 6),
        "trials": trials,
    }
    for target_dir in [rdir] + ([extra_mirror_dir] if extra_mirror_dir and os.path.isdir(extra_mirror_dir) else []):
        out_path = os.path.join(target_dir, "trial_ledger.json")
        tmp = out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ledger, f, ensure_ascii=False, indent=1)
        os.replace(tmp, out_path)
        try:
            os.chmod(out_path, 0o644)
        except OSError:
            pass
    return ledger


def check_worker_sha(archived):
    """比较结果里报告的 worker_sha 与本地正本；不一致则告警并落盘。"""
    import hashlib
    import subprocess
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "farm_worker.py")
    try:
        with open(local, "rb") as f:
            want = hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        return {"error": "本地 farm_worker.py 读不到"}
    drift = []
    for tid in archived:
        path = os.path.join(REPO, tid + ".json")
        try:
            with open(path, encoding="utf-8") as f:
                got = (json.load(f) or {}).get("worker_sha")
        except Exception:
            continue
        if got and got != want:
            drift.append({"task": tid, "worker": got, "repo": want})
    out = {"repo_sha": want, "drift": drift}
    with open(os.path.join(REPO, "worker_sha.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    if drift:
        msg = "Worker worker 与仓库正本不一致：%s（仓库 %s）" % (
            ",".join("%s=%s" % (d["task"], d["worker"]) for d in drift), want)
        try:
            subprocess.run([sys.executable, "/srv/ft-dryrun/ops/alert.py",
                            "worker-drift", msg], capture_output=True, timeout=60)
        except Exception:
            pass
    return out


def main():
    os.makedirs(REPO, exist_ok=True)
    archived, moved = [], []
    for src in sorted(glob.glob(os.path.join(INCOMING, "farm_result_*.json"))):
        tid = os.path.basename(src)[len("farm_result_"):-len(".json")]
        dst = os.path.join(REPO, tid + ".json")
        try:
            json.load(open(src))
        except Exception:
            print("skip %s: unreadable" % tid)
            continue
        if os.path.exists(dst):
            os.remove(src)
        else:
            shutil.copyfile(src, dst)
            os.remove(src)
        archived.append(tid)
        q = os.path.join(QUEUE, tid + ".json")
        if os.path.exists(q):
            shutil.move(q, os.path.join(DONE, tid + ".json"))
            moved.append(tid)
    drift = check_worker_sha(archived)
    ledger = rebuild_trial_ledger(REPO, extra_mirror_dir=USER_REPORTS)
    print(json.dumps({
        "archived": archived,
        "tasks_done": moved,
        "worker_drift": drift,
        "trial_ledger": {"n_trials": ledger["n_trials"], "valid_trials": ledger["valid_trials"], "sharpe_max": ledger["sharpe_max"]},
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
