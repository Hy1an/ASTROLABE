#!/usr/bin/env python3
"""autoapply.py —— 全自动 dry-run 应用器（用户 2026-11-14 批准「全自动 dry-run」档）。

定位：校准混合（calib_blend）判定 = skill 的候选，自动走 change.py 应用到 dry-run，
selfcheck 验活，TG 通报；失败自动回滚。一天最多一次（挂 ft-daily 第 9 步）。

输入 reports/autoapply_candidate.json（由提案方写入：我 / Hermes / 未来评估器）：
    {
      "kind": "autoapply_candidate",
      "proposer": "...",
      "evidence": "reports/calib_blend.json",
      "changes": {"STOPLOSS_PCT": 0.04},
      "rationale": "..."
    }

判据不接受候选自带（防提案方自己放水），阈值来自 policy 文件
（deploy/policy/autonomy.json，2026-11-26 用户授权「全流程自动化、放宽权限」后默认值已放宽；
换回 2026-11-25 口径 = 删掉 policy 文件或改字段）：
  1. evidence 存在、kind ∈ policy.autoapply.evidence_kinds、verdict ∈ evidence_verdicts、
     dsr ≥ min_dsr、generated_at ≤ max_evidence_age_days 天；
  2. signal_ledger.json 的 independent_global.signals ≥ 100（组合级样本量，
     SIGLEDGER-1b 口径——逐对口径会虚增 3 倍样本）；
  3. changes 全部落在 change.py BOUNDS 表内（--dry-run 预检通过）。
变化=0 视为已应用，归档了事。selfcheck 不绿 → change.py param 回旧值 + critical 告警。
本脚本永不直接写策略/冻结/config —— 一切经 change.py（备份/编译/重启/验活/回滚）。
退出码：0=无候选或成功；1=候选被拒；3=应用失败已回滚。
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:  # Windows 单测环境降级
    fcntl = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import change  # noqa: E402  复用 change.py 的常量读取/审计/CLI
from lib import policy  # noqa: E402  阈值单一真源（policy/autonomy.json）

ROOT = "/srv/ft-dryrun"
REPORTS = ROOT + "/reports"
CANDIDATE = REPORTS + "/autoapply_candidate.json"
APPLIED_DIR = REPORTS + "/autoapply_applied"
LEDGER = REPORTS + "/signal_ledger.json"
LOCK = REPORTS + "/.autoapply.lock"
# 兜底常量 = 2026-11-25 口径；正常路径读 policy（见 lib/policy.py），policy 缺字段才回落到这里
MAX_EVIDENCE_AGE_S = 8 * 86400
MIN_GLOBAL_WINDOWS = 100
MAX_PARAM_CHANGES = 3
MIN_DSR = 0.95
SUPPORTED_EVIDENCE_KINDS = ("calib_blend", "param_eval")
OPS = os.path.dirname(os.path.abspath(__file__))


def _parse_iso_ts(raw):
    s = str(raw or "").strip()
    if not s:
        raise ValueError("empty timestamp")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def validate_candidate(cand, ev, ledger, now_ts=None):
    """纯函数校验自动应用候选：证据类型/结论/新鲜度/样本量/目标参数溯源。"""
    if not isinstance(cand, dict) or cand.get("kind") != "autoapply_candidate":
        return False, "kind 不是 autoapply_candidate"
    changes = cand.get("changes") or {}
    if not isinstance(changes, dict) or not changes:
        return False, "changes 为空"
    lim = policy.autoapply()
    max_changes = int(lim.get("max_param_changes") or MAX_PARAM_CHANGES)
    if len(changes) > max_changes:
        return False, "too_many_param_changes:%d>%d" % (len(changes), max_changes)
    forbidden = sorted(set(changes) & set(policy.hard_locks().get("forbidden_params") or ()))
    if forbidden:
        return False, "forbidden_params:%s（实盘开关/资金/白名单/策略永不由自动通道改）" % ",".join(forbidden)

    if not isinstance(ev, dict):
        return False, "证据内容不是 JSON 对象"
    kind = ev.get("kind")
    kinds = tuple(lim.get("evidence_kinds") or SUPPORTED_EVIDENCE_KINDS)
    if kind not in kinds:
        return False, "证据 kind=%s 不受支持（只认 %s）" % (kind, "/".join(kinds))
    verdicts = tuple(lim.get("evidence_verdicts") or ("skill",))
    if ev.get("verdict") not in verdicts:
        return False, "证据 verdict=%s 不在允许集 %s，不应用" % (ev.get("verdict"), "/".join(verdicts))
    min_dsr = float(lim.get("min_dsr", MIN_DSR))
    if ev.get("dsr") is not None and float(ev["dsr"]) < min_dsr:
        return False, "dsr_below_min:%s<%s" % (ev["dsr"], min_dsr)
    if ev.get("wfv_pass") is False:
        return False, "wfv_failed"

    gen = ev.get("generated_at") or ""
    try:
        ev_ts = _parse_iso_ts(gen)
    except Exception:
        return False, "证据 generated_at 无法解析：%r" % gen
    ref_now = time.time() if now_ts is None else float(now_ts)
    age = ref_now - ev_ts
    max_age_s = float(lim.get("max_evidence_age_days", MAX_EVIDENCE_AGE_S / 86400)) * 86400
    if age > max_age_s:
        return False, "证据已过期（%.1f 天 > %d 天）" % (age / 86400, int(max_age_s // 86400))

    try:
        n_global = (ledger or {})["independent_global"]["signals"]
    except Exception as exc:
        return False, "台账缺少 independent_global.signals：%s" % exc
    min_windows = int(lim.get("min_global_windows") or MIN_GLOBAL_WINDOWS)
    if n_global < min_windows:
        return False, "全局独立窗口 %d < %d，样本不足" % (n_global, min_windows)

    # 核心参数溯源门禁：证据必须显式声明评估过的目标参数，禁止借无关证据跨参数越权改常量
    target_params = ev.get("target_params") if ev.get("target_params") is not None else ev.get("evaluated_params")
    if not target_params:
        return False, "证据缺少 target_params / evaluated_params 参数溯源声明（拒绝跨参数应用）"
    if isinstance(target_params, dict):
        missing = sorted(set(changes.keys()) - set(target_params.keys()))
        if missing:
            return False, "变更参数 %s 不在证据实测目标 %s 内" % (missing, sorted(target_params.keys()))
        for k, v in changes.items():
            try:
                if abs(float(v) - float(target_params[k])) > 1e-9:
                    return False, "参数 %s 候选值 %r 与证据实测值 %r 不一致" % (k, v, target_params[k])
            except (TypeError, ValueError):
                if str(v) != str(target_params[k]):
                    return False, "参数 %s 候选值 %r 与证据实测值 %r 不一致" % (k, v, target_params[k])
    elif isinstance(target_params, (list, tuple, set)):
        allowed = set(target_params)
        missing = sorted(set(changes.keys()) - allowed)
        if missing:
            return False, "变更参数 %s 不在证据实测目标列表 %s 内" % (missing, sorted(allowed))
    else:
        return False, "证据 target_params 类型无效：%s" % type(target_params).__name__

    return True, "ok"


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def alert(tag, msg):
    run(["python3", OPS + "/alert.py", tag, msg])


def fail(rc, why, notify=False, candidate_path=None, applied_dir=None):
    cand_p = candidate_path or CANDIDATE
    print("autoapply: %s" % why, file=sys.stderr)
    change.audit({"action": "autoapply", "result": "rejected" if rc == 1 else
                  ("rollback" if rc == 3 else "error"), "why": why})
    if notify:
        alert("autoapply-reject", "候选被拒：%s" % why[:300])
        if os.path.exists(cand_p):  # 归档被拒候选，避免每天重复拒绝重复告警
            try:
                with open(cand_p, "r", encoding="utf-8") as f:
                    raw_cand = json.load(f)
                _archive(raw_cand, "rejected", candidate_path=cand_p, applied_dir=applied_dir)
            except Exception:
                pass
    return rc


def main(root_path=None):
    root = root_path or ROOT
    reports = os.path.join(root, "reports")
    os.makedirs(reports, exist_ok=True)
    lock_p = os.path.join(reports, ".autoapply.lock")
    with open(lock_p, "w", encoding="utf-8") as lock:
        if fcntl is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                print("autoapply: 另一实例在跑，跳过")
                return 0
        return _guarded(root_path=root)


def _guarded(root_path=None):
    root = root_path or ROOT
    reports = os.path.join(root, "reports")
    cand_p = os.path.join(reports, "autoapply_candidate.json")
    applied_dir = os.path.join(reports, "autoapply_applied")
    ledger_p = os.path.join(reports, "signal_ledger.json")

    if not os.path.exists(cand_p):
        return 0  # 无候选：静默 no-op（常态）

    lim = policy.autoapply()
    if not lim.get("enabled", True):
        print("autoapply: policy 关闭了自动应用，跳过")
        return 0
    max_per_day = int(lim.get("max_per_day") or 1)
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    try:
        done_today = len([n for n in os.listdir(applied_dir)
                          if n.startswith(today) and n.endswith(".applied.json")])
    except OSError:
        done_today = 0
    if done_today >= max_per_day:
        print("autoapply: 今日已应用 %d 次（policy 上限 %d），候选保留待明日" % (done_today, max_per_day))
        return 0
    try:
        with open(cand_p, "r", encoding="utf-8") as f:
            cand = json.load(f)
    except Exception as exc:
        return fail(1, "候选 JSON 损坏：%s" % exc, notify=True,
                    candidate_path=cand_p, applied_dir=applied_dir)

    ev_rel = (cand.get("evidence") if isinstance(cand, dict) else None) or "reports/calib_blend.json"
    ev_path = os.path.join(root, ev_rel)
    if not os.path.exists(ev_path):
        return fail(1, "证据文件缺失：%s" % ev_path, notify=True,
                    candidate_path=cand_p, applied_dir=applied_dir)
    try:
        with open(ev_path, "r", encoding="utf-8") as f:
            ev = json.load(f)
    except Exception as exc:
        return fail(1, "证据 JSON 损坏：%s" % exc, notify=True,
                    candidate_path=cand_p, applied_dir=applied_dir)

    try:
        with open(ledger_p, "r", encoding="utf-8") as f:
            led = json.load(f)
    except Exception as exc:
        return fail(1, "台账不可读：%s" % exc, notify=True,
                    candidate_path=cand_p, applied_dir=applied_dir)

    ok, reason = validate_candidate(cand, ev, led)
    if not ok:
        return fail(1, reason, notify=True, candidate_path=cand_p, applied_dir=applied_dir)

    changes = cand["changes"]

# 判据 3：change.py 预检（含 BOUNDS 区间）
    args = ["python3", OPS + "/change.py", "param"] + \
           ["%s=%s" % (k, v) for k, v in changes.items()] + ["--dry-run"]
    r = run(args)
    if r.returncode != 0:
        return fail(1, "change.py 预检拒绝：%s" % (r.stdout or r.stderr).strip()[:200],
                    notify=True, candidate_path=cand_p, applied_dir=applied_dir)

    old = change.read_constants()
    diff_real = {k: v for k, v in changes.items()
                 if str(old.get(k)) != str(v)}
    if not diff_real:
        # 候选与现状一致：归档了事，不 bump 冻结
        _archive(cand, "already-applied", candidate_path=cand_p, applied_dir=applied_dir)
        print("autoapply: 候选与当前值一致，无需改动")
        return 0

# 应用（change.py 自带备份/编译/重启/回读/失败回滚）
    r = run(["python3", OPS + "/change.py", "param"] +
            ["%s=%s" % (k, v) for k, v in diff_real.items()])
    if r.returncode != 0:
        return fail(3, "change.py 应用失败（其内部已回滚）：%s"
                    % (r.stdout or r.stderr).strip()[:200],
                    notify=True, candidate_path=cand_p, applied_dir=applied_dir)

# 验活：selfcheck 必须全绿，否则回滚
    time.sleep(5)
    sc = run(["python3", OPS + "/selfcheck.py"])
    try:
        scd = json.loads(sc.stdout)
    except Exception:
        scd = {"ok": False, "fails": ["selfcheck 输出不可解析"]}
    if not scd.get("ok"):
        rb = ["python3", OPS + "/change.py", "param"] + \
             ["%s=%s" % (k, old.get(k)) for k in diff_real]
        rr = run(rb)
        rolled = rr.returncode == 0
        change.audit({"action": "autoapply", "result": "rolled-back",
                      "changes": diff_real, "selfcheck_fails": scd.get("fails"),
                      "rollback_ok": rolled})
        alert("autoapply-rollback",
              "自动应用后 selfcheck 不绿，已回滚（rollback_ok=%s）：fails=%s"
              % (rolled, "; ".join(map(str, scd.get("fails") or [])[:3])[:300]))
        return 3

# 成功：归档 + 通报
    with open(change.FREEZE, "r", encoding="utf-8") as f:
        fz = json.load(f)
    _archive(cand, "applied", candidate_path=cand_p, applied_dir=applied_dir)
    change.audit({"action": "autoapply", "result": "applied", "changes": diff_real,
                  "freeze_version": fz.get("version"),
                  "evidence": cand.get("evidence"),
                  "proposer": cand.get("proposer")})
    alert("autoapply", "自动应用成功（dry-run）：%s → freeze %s；证据 %s（%s）；"
         "回滚：change.py param %s"
         % (", ".join("%s→%s" % (k, v) for k, v in diff_real.items()),
            fz.get("version"), cand.get("evidence"), cand.get("proposer"),
            " ".join("%s=%s" % (k, old.get(k)) for k in diff_real)))
    print("autoapply: applied %s (freeze %s)" % (diff_real, fz.get("version")))
    return 0


def _archive(cand, why, candidate_path=None, applied_dir=None):
    app_dir = applied_dir or APPLIED_DIR
    cand_p = candidate_path or CANDIDATE
    os.makedirs(app_dir, exist_ok=True)
    dest = os.path.join(app_dir, "%s.%s.json"
                        % (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"), why))
    cand = dict(cand)
    cand["archived_reason"] = why
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(cand, f, ensure_ascii=False, indent=1)
    if os.path.exists(cand_p):
        os.remove(cand_p)


if __name__ == "__main__":
    sys.exit(main())
