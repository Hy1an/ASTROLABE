#!/usr/bin/env python3
"""autonomy_candidate.py —— AUTONOMY-8：AI 自主决策的提交入口（判据由主机侧硬校验）。

背景
----
用户在 2026-11-22 把系统哲学改为「系统测量，AI 做决策」，并在 2026-11-14 已批准
「全自动 dry-run」档（autoapply.py）。此前缺的是：Hermes 没有入口把它的判断送进那条通道。

本脚本只做一件事：把 Hermes 写在 staging 的候选**送进 autoapply 的硬判据**，
判据完全复用 autoapply.validate_candidate（不在这里重写、不允许候选自带标准）：

  1. kind 必须是 autoapply_candidate；
  2. 证据必须是 calib_blend / param_eval，verdict=="skill"，dsr>=0.95，wfv_pass 不为 False；
  3. 证据 generated_at 不早于 8 天；
  4. signal_ledger.independent_global.signals >= 100（组合级独立窗口口径）；
  5. changes 全部落在 change.py BOUNDS，且与证据 target_params 完全一致（不许跨参数越权）。

另加两道本层护栏：
  - 24 小时内最多接受 1 条候选（防止日内反复试参数）；
  - 若 reports/autoapply_candidate.json 已存在且未被归档，拒绝覆盖（不打断在途应用）。

通过后原子写入 reports/autoapply_candidate.json，由 ft-daily 的 autoapply 步骤应用
（change.py 备份/编译/重启/selfcheck 验活，失败自动回滚并 critical 告警）。

用法：
    autonomy_candidate.py <staging 文件名> <reason>
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

OPS = "/srv/ft-dryrun/ops"
ROOT = "/srv/ft-dryrun"
STAGING = os.path.join(ROOT, "farm", "staging")
REPORTS = os.path.join(ROOT, "reports")
CANDIDATE = os.path.join(REPORTS, "autoapply_candidate.json")
LEDGER = os.path.join(REPORTS, "signal_ledger.json")
AUDIT = os.path.join(REPORTS, "autonomy_candidates.jsonl")
ALERT = os.path.join(OPS, "alert.py")
MIN_GAP_S = 24 * 3600

sys.path.insert(0, OPS)
import autoapply  # noqa: E402  复用硬判据，绝不在此重写

def iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def audit(rec):
    os.makedirs(REPORTS, exist_ok=True)
    rec = dict(rec, at=iso(), actor="hermes-opbus")
    with open(AUDIT, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

def notify(tag, msg):
    try:
        import subprocess
        subprocess.run([sys.executable, ALERT, tag, msg], timeout=45,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

def last_accept_ts():
    try:
        with open(AUDIT, encoding="utf-8") as fh:
            for line in reversed(fh.read().splitlines()):
                rec = json.loads(line)
                if rec.get("result") == "accepted":
                    return float(rec.get("epoch") or 0)
    except Exception:
        pass
    return 0.0

def main():
    args = sys.argv[1:]
    if args and args[0] == "--":
        args = args[1:]
    if len(args) != 2:
        print("用法: autonomy_candidate.py <staging 文件名> <reason>")
        return 2
    name, reason = args[0].strip(), args[1].strip()
    if len(reason) < 4:
        audit({"result": "rejected", "why": "reason 太短", "name": name})
        print("拒绝：reason 至少 4 字")
        return 2
    path = os.path.join(STAGING, name)
    if os.path.dirname(path) != STAGING or not os.path.isfile(path):
        audit({"result": "rejected", "why": "staging 文件不存在", "name": name})
        print("拒绝：staging 下没有 %s" % name)
        return 2
    try:
        with open(path, encoding="utf-8") as fh:
            cand = json.load(fh)
    except Exception as exc:
        audit({"result": "rejected", "why": "候选不是合法 JSON: %s" % exc, "name": name})
        print("拒绝：候选 JSON 解析失败：%s" % exc)
        return 2
    if not isinstance(cand, dict):
        audit({"result": "rejected", "why": "候选不是对象", "name": name})
        print("拒绝：候选必须是 JSON 对象")
        return 2
    cand.setdefault("proposer", "hermes")
    cand["submitted_via"] = "autonomy_candidate/opbus"
    ev_raw = str(cand.get("evidence") or "")
    real_rep = os.path.realpath(REPORTS)
    real_ev = os.path.realpath(ev_raw)
    try:
        ev_inside = os.path.commonpath([real_rep, real_ev]) == real_rep and real_ev != real_rep
    except ValueError:
        ev_inside = False
    if os.path.islink(ev_raw) or not ev_inside:
        audit({"result": "rejected", "why": "evidence 路径非法: %r" % ev_raw, "name": name})
        print("拒绝：evidence 必须是 reports/ 下的真实常规文件")
        return 2
    ev_path = real_ev
    try:
        with open(ev_path, encoding="utf-8") as fh:
            ev = json.load(fh)
    except Exception as exc:
        audit({"result": "rejected", "why": "evidence 读取失败: %s" % exc, "name": name})
        print("拒绝：读不到证据 %s（%s）" % (ev_raw, exc))
        return 2
    try:
        with open(LEDGER, encoding="utf-8") as fh:
            ledger = json.load(fh)
    except Exception as exc:
        audit({"result": "rejected", "why": "ledger 读取失败: %s" % exc, "name": name})
        print("拒绝：读不到台账（%s）" % exc)
        return 2

    # 安全护栏：这条自主通道只在 dry-run 下有效。一旦 freeze.json 的 dry_run 不是 true
    # （系统切换到真实资金），立刻拒绝，避免 AI 决策直接作用于真钱。
    try:
        with open(os.path.join(ROOT, "freeze.json"), encoding="utf-8") as fh:
            fz = json.load(fh)
    except Exception as exc:
        audit({"result": "rejected", "why": "freeze 读取失败: %s" % exc, "name": name})
        print("拒绝：读不到 freeze.json（%s）" % exc)
        return 1
    if fz.get("dry_run") is not True:
        audit({"result": "rejected", "why": "dry_run 非 true，自主通道关闭", "name": name})
        print("拒绝：freeze.json 的 dry_run 不是 true —— 真实资金模式下 AI 不得自动改参数")
        return 1

    ok, why = autoapply.validate_candidate(cand, ev, ledger)
    if not ok:
        audit({"result": "rejected", "why": why, "name": name, "reason": reason[:200],
               "changes": cand.get("changes"), "evidence": ev_path})
        print("拒绝（autoapply 硬判据）：%s" % why)
        return 1

    gap = time.time() - last_accept_ts()
    if gap < MIN_GAP_S:
        audit({"result": "rejected", "why": "rate_limited", "name": name,
               "since_last_s": int(gap)})
        print("拒绝：距上次接受仅 %.1f 小时（下限 24 小时）" % (gap / 3600.0))
        return 1

    if os.path.isfile(CANDIDATE):
        audit({"result": "rejected", "why": "pending_candidate_exists", "name": name})
        print("拒绝：已有一条在途候选未归档，先等 ft-daily 处理完")
        return 1

    os.makedirs(REPORTS, exist_ok=True)
    tmp = CANDIDATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cand, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, CANDIDATE)
    audit({"result": "accepted", "name": name, "reason": reason[:200],
           "changes": cand.get("changes"), "evidence": ev_path, "epoch": time.time()})
    # （2026-11-22 教训：端到端自检误发过一条 critical 告警）。
    if os.environ.get("AUTONOMY_TEST") != "1":
        notify("autonomy-candidate",
               "AI 自主提交参数候选（dry-run）：%s；证据 %s；理由 %s。ft-daily 将按硬判据应用，失败自动回滚。"
               % (json.dumps(cand.get("changes"), ensure_ascii=False),
                  os.path.basename(ev_path), reason[:120]))
    print(json.dumps({"accepted": True, "changes": cand.get("changes"),
                      "evidence": ev_path, "apply_at": "next ft-daily autoapply step"},
                     ensure_ascii=False))
    return 0

if __name__ == "__main__":
    sys.exit(main())
