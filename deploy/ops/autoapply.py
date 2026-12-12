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
import math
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


def validate_candidate(cand, ev, ledger, now_ts=None, current=None):
    """纯函数校验自动应用候选：证据类型/结论/新鲜度/样本量/目标参数溯源。"""
    if not isinstance(cand, dict) or cand.get("kind") != "autoapply_candidate":
        return False, "kind 不是 autoapply_candidate"
    changes = cand.get("changes") or {}
    if not isinstance(changes, dict) or not changes:
        return False, "changes 为空"
    lim = policy.autoapply()
    max_changes = int(MAX_PARAM_CHANGES if lim.get("max_param_changes") is None else lim["max_param_changes"])
    if max_changes <= 0 or len(changes) > max_changes:
        return False, "too_many_param_changes:%d>%d" % (len(changes), max_changes)
    forbidden = sorted(set(changes) & set(policy.hard_locks().get("forbidden_params") or ()))
    if forbidden:
        return False, "forbidden_params:%s（实盘开关/资金/白名单/策略永不由自动通道改）" % ",".join(forbidden)

    if not isinstance(ev, dict):
        return False, "证据内容不是 JSON 对象"
    kind = ev.get("kind")
    kinds = tuple(SUPPORTED_EVIDENCE_KINDS if lim.get("evidence_kinds") is None else lim["evidence_kinds"])
    if kind not in kinds:
        return False, "证据 kind=%s 不受支持（只认 %s）" % (kind, "/".join(kinds))
    verdicts = tuple(("skill",) if lim.get("evidence_verdicts") is None else lim["evidence_verdicts"])
    if ev.get("verdict") not in verdicts:
        return False, "证据 verdict=%s 不在允许集 %s，不应用" % (ev.get("verdict"), "/".join(verdicts))
    raw_min_dsr = lim.get("min_dsr_prob")
    if raw_min_dsr is None:
        raw_min_dsr = lim.get("min_dsr", MIN_DSR)
    min_dsr = float(raw_min_dsr)
    if not math.isfinite(min_dsr) or not (0.0 <= min_dsr <= 1.0):
        return False, "min_dsr_prob_invalid:%s" % min_dsr
    raw_dsr = ev.get("dsr")
    if raw_dsr is None or isinstance(raw_dsr, bool):
        return False, "dsr_missing"
    try:
        dsr_val = float(raw_dsr)
    except (TypeError, ValueError):
        return False, "dsr_not_numeric:%r" % raw_dsr
    if not math.isfinite(dsr_val) or not (0.0 <= dsr_val <= 1.0):
        return False, "dsr_out_of_prob_range:%s（DSR 必须为 [0,1] 有限概率）" % dsr_val
    if dsr_val < min_dsr:
        return False, "dsr_below_min:%s<%s" % (dsr_val, min_dsr)
    if (ev.get("sr_obs") is not None) != (ev.get("sr_0") is not None):
        return False, "sr_fields_incomplete"
    if ev.get("sr_obs") is not None and ev.get("sr_0") is not None:
        try:
            sr_obs = float(ev["sr_obs"])
            sr_0 = float(ev["sr_0"])
        except (TypeError, ValueError):
            return False, "sr_fields_not_numeric"
        if not (math.isfinite(sr_obs) and math.isfinite(sr_0)) or sr_obs <= sr_0:
            return False, "sr_obs_not_above_sr0:%s<=%s" % (ev.get("sr_obs"), ev.get("sr_0"))
    if ev.get("wfv_pass") is False:
        return False, "wfv_failed"

    # 以 change.BOUNDS 白名单作为最终参数区间与类型/可选收紧方向护栏（不依赖黑名单枚举）
    bounds_ok, bounds_problems = change.check_bounds(
        changes,
        current=current,
        enforce_no_widen=bool(lim.get("no_widen", False) and current is not None),
    )
    if not bounds_ok:
        return False, "bounds_rejected:%s" % "；".join(bounds_problems)

    gen = ev.get("generated_at") or ""
    try:
        ev_ts = _parse_iso_ts(gen)
    except Exception:
        return False, "证据 generated_at 无法解析：%r" % gen
    ref_now = time.time() if now_ts is None else float(now_ts)
    age = ref_now - ev_ts
    if age < -300:
        return False, "证据 generated_at 为未来时间（超前 %.0f 秒）" % (-age)
    max_age_days = MAX_EVIDENCE_AGE_S / 86400 if lim.get("max_evidence_age_days") is None else lim["max_evidence_age_days"]
    max_age_s = float(max_age_days) * 86400
    if age > max_age_s:
        return False, "证据已过期（%.1f 天 > %d 天）" % (age / 86400, int(max_age_s // 86400))

    try:
        n_global = (ledger or {})["independent_global"]["signals"]
    except Exception as exc:
        return False, "台账缺少 independent_global.signals：%s" % exc
    if isinstance(n_global, bool) or not isinstance(n_global, int) or n_global < 0:
        return False, "台账 independent_global.signals 非有效非负整数：%r" % (n_global,)
    min_windows = int(MIN_GLOBAL_WINDOWS if lim.get("min_global_windows") is None else lim["min_global_windows"])
    if n_global < min_windows:
        return False, "全局独立窗口 %d < %d，样本不足" % (n_global, min_windows)

    # 核心参数溯源门禁：证据必须显式声明评估过的目标参数 dict 及其有限数值，禁止借无关证据跨参数越权
    target_params = ev.get("target_params") if ev.get("target_params") is not None else ev.get("evaluated_params")
    if not target_params:
        return False, "证据缺少 target_params / evaluated_params 参数溯源声明（拒绝跨参数应用）"
    if not isinstance(target_params, dict):
        return False, "证据 target_params 必须是参数->数值映射对象：%s" % type(target_params).__name__
    missing = sorted(set(changes.keys()) - set(target_params.keys()))
    if missing:
        return False, "变更参数 %s 不在证据实测目标 %s 内" % (missing, sorted(target_params.keys()))
    for k, v in changes.items():
        tp_raw = target_params[k]
        if isinstance(tp_raw, bool) or isinstance(v, bool):
            return False, "参数 %s 不接受布尔值" % k
        try:
            vf = float(v)
            tpf = float(tp_raw)
        except (TypeError, ValueError):
            return False, "参数 %s 候选值 %r 或证据值 %r 非数字" % (k, v, tp_raw)
        if not (math.isfinite(vf) and math.isfinite(tpf)) or abs(vf - tpf) > 1e-9:
            return False, "参数 %s 候选值 %r 与证据实测值 %r 不一致" % (k, v, tp_raw)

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


def _resolve_evidence_path(reports_dir, root_dir, raw_ev):
    """严格解析证据路径：仅允许落在 reports_dir 下的常规文件，拒绝 '..'/绝对越界/symlink。"""
    ev_rel = raw_ev if isinstance(raw_ev, str) and raw_ev.strip() else "reports/calib_blend.json"
    ev_rel = ev_rel.strip()
    cand_p = ev_rel if os.path.isabs(ev_rel) else os.path.join(root_dir, ev_rel)
    if os.path.islink(cand_p):
        return None, "证据路径禁止符号链接：%s" % ev_rel
    real_reports = os.path.realpath(reports_dir)
    real_ev = os.path.realpath(cand_p)
    try:
        inside = os.path.commonpath([real_reports, real_ev]) == real_reports and real_ev != real_reports
    except ValueError:
        inside = False
    if not inside:
        return None, "证据路径越界（必须位于 reports/ 内）：%s" % ev_rel
    return real_ev, None


def _guarded(root_path=None):
    root = root_path or ROOT
    reports = os.path.join(root, "reports")
    cand_p = os.path.join(reports, "autoapply_candidate.json")
    applied_dir = os.path.join(reports, "autoapply_applied")
    ledger_p = os.path.join(reports, "signal_ledger.json")

    if not os.path.exists(cand_p):
        return 0  # 无候选：静默 no-op（常态）

    lim = policy.autoapply()
    if not lim.get("enabled", False) or lim.get("mode") == "proposal_only":
        print("autoapply: policy 当前处于关闭或 proposal_only 模式，跳过")
        return 0
    # 物理四锁：autonomy.json、user_data/config.json、.env(若覆写dry_run)、freeze.json 必须全为 dry_run=true
    if policy.hard_locks().get("dry_run") is not True:
        return fail(1, "policy hard_locks.dry_run 非 true，拒绝自动应用", notify=True,
                    candidate_path=cand_p, applied_dir=applied_dir)
    try:
        with open(os.path.join(root, "user_data", "config.json"), "r", encoding="utf-8") as cf:
            eng_cfg = json.load(cf)
        if eng_cfg.get("dry_run") is not True:
            return fail(1, "config.json dry_run 非 true（非模拟盘模式永不自动改参）", notify=True,
                        candidate_path=cand_p, applied_dir=applied_dir)
    except Exception as exc:  # noqa: BLE001
        return fail(1, "无法读取 user_data/config.json 校验 dry_run 状态（%s），拒绝应用" % exc, notify=True,
                    candidate_path=cand_p, applied_dir=applied_dir)
    env_p = os.path.join(root, ".env")
    if os.path.exists(env_p):
        try:
            for ln in open(env_p, encoding="utf-8"):
                s = ln.strip()
                if s.startswith("FREQTRADE__DRY_RUN=") and s.split("=", 1)[1].strip().strip("'\"").lower() != "true":
                    return fail(1, ".env 覆写了 FREQTRADE__DRY_RUN=%s，拒绝自动应用" % s.split("=", 1)[1],
                                notify=True, candidate_path=cand_p, applied_dir=applied_dir)
        except OSError as exc:
            return fail(1, ".env 不可读（%s），拒绝应用" % exc, notify=True,
                        candidate_path=cand_p, applied_dir=applied_dir)
    freeze_p = os.path.join(root, "freeze.json")
    try:
        with open(freeze_p, "r", encoding="utf-8") as ff:
            fz_cfg = json.load(ff)
        if not isinstance(fz_cfg, dict) or fz_cfg.get("dry_run") is not True:
            return fail(1, "freeze.json dry_run 非 true，拒绝自动应用", notify=True,
                        candidate_path=cand_p, applied_dir=applied_dir)
    except Exception as exc:  # noqa: BLE001
        return fail(1, "freeze.json 缺失或不可读（%s），拒绝自动应用" % exc, notify=True,
                    candidate_path=cand_p, applied_dir=applied_dir)
    max_per_day = int(1 if lim.get("max_per_day") is None else lim["max_per_day"])
    if max_per_day <= 0:
        print("autoapply: max_per_day=%d，已关闭自动应用" % max_per_day)
        return 0
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    if not os.path.exists(applied_dir):
        done_today = 0
    else:
        try:
            done_today = len([
                n for n in os.listdir(applied_dir)
                if n.startswith(today) and (
                    n.endswith(".applied.json")
                    or n.endswith(".rolled-back.json")
                    or n.endswith(".rollback-failed.json")
                )
            ])
        except OSError as exc:
            return fail(1, "归档目录 %s 不可读（%s），拒绝消费每日额度" % (applied_dir, exc), notify=True,
                        candidate_path=cand_p, applied_dir=applied_dir)
    if done_today >= max_per_day:
        print("autoapply: 今日已触发 %d 次（policy 上限 %d），候选保留待明日" % (done_today, max_per_day))
        return 0
    try:
        with open(cand_p, "r", encoding="utf-8") as f:
            cand = json.load(f)
    except Exception as exc:
        return fail(1, "候选 JSON 损坏：%s" % exc, notify=True,
                    candidate_path=cand_p, applied_dir=applied_dir)

    ev_path, ev_err = _resolve_evidence_path(
        reports, root, cand.get("evidence") if isinstance(cand, dict) else None
    )
    if ev_err:
        return fail(1, ev_err, notify=True, candidate_path=cand_p, applied_dir=applied_dir)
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

    current_consts = change.read_constants()
    ok, reason = validate_candidate(cand, ev, led, current=current_consts)
    if not ok:
        return fail(1, reason, notify=True, candidate_path=cand_p, applied_dir=applied_dir)

    changes = cand["changes"]

# 判据 3：change.py 预检（含 BOUNDS 区间/类型/可选只收不放）
    args = ["python3", OPS + "/change.py", "param"] + \
           ["%s=%s" % (k, v) for k, v in changes.items()] + ["--dry-run"]
    if policy.autoapply().get("no_widen"):
        args.append("--tighten-only")
    r = run(args)
    if r.returncode != 0:
        return fail(1, "change.py 预检拒绝：%s" % (r.stdout or r.stderr).strip()[:200],
                    notify=True, candidate_path=cand_p, applied_dir=applied_dir)

    old = current_consts
    diff_real = {
        k: v for k, v in changes.items()
        if not change._values_equal(old.get(k), change._coerce_param(k, v), change.PARAM_SPECS[k]["type"])
    }
    if not diff_real:
        # 候选与现状一致：归档了事，不 bump 冻结
        _archive(cand, "already-applied", candidate_path=cand_p, applied_dir=applied_dir)
        print("autoapply: 候选与当前值一致，无需改动")
        return 0

# 应用（change.py 自带加锁/二次基线校验/备份/编译/重启/回读/失败回滚）
    commit_args = ["python3", OPS + "/change.py", "param"] + \
                  ["%s=%s" % (k, v) for k, v in diff_real.items()]
    if policy.autoapply().get("no_widen"):
        commit_args.append("--tighten-only")
    r = run(commit_args)
    if r.returncode != 0:
        return fail(3, "change.py 应用失败（其内部已回滚）：%s"
                    % (r.stdout or r.stderr).strip()[:200],
                    notify=True, candidate_path=cand_p, applied_dir=applied_dir)

# 验活：selfcheck 必须退出码 0 且 ok=True，否则回滚并真实记录回滚成败
    time.sleep(5)
    sc = run(["python3", OPS + "/selfcheck.py"])
    try:
        scd = json.loads(sc.stdout)
        if not isinstance(scd, dict):
            scd = {"ok": False, "fails": ["selfcheck 返回非 JSON 对象"]}
    except Exception:
        scd = {"ok": False, "fails": ["selfcheck 输出不可解析"]}
    if sc.returncode != 0 or not scd.get("ok"):
        rb = ["python3", OPS + "/change.py", "param"] + \
             ["%s=%s" % (k, old.get(k)) for k in diff_real]
        rr = run(rb)
        rolled = rr.returncode == 0
        arc_tag = "rolled-back" if rolled else "rollback-failed"
        _archive(cand, arc_tag, candidate_path=cand_p, applied_dir=applied_dir)
        change.audit({"action": "autoapply", "result": arc_tag,
                      "changes": diff_real, "selfcheck_rc": sc.returncode,
                      "selfcheck_fails": scd.get("fails"), "rollback_ok": rolled})
        alert("autoapply-rollback",
              "自动应用后 selfcheck 不绿，状态=%s（rollback_ok=%s）：fails=%s"
              % (arc_tag, rolled, "; ".join(map(str, (scd.get("fails") or [])[:3]))[:300]))
        return 3

# 成功：归档 + 通报
    with open(freeze_p, "r", encoding="utf-8") as f:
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
    now_dt = datetime.now(timezone.utc)
    stamp = "%s-%03d-%d" % (now_dt.strftime("%Y%m%dT%H%M%SZ"), now_dt.microsecond // 1000, os.getpid())
    dest = os.path.join(app_dir, "%s.%s.json" % (stamp, why))
    cand = dict(cand)
    cand["archived_reason"] = why
    tmp = dest + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cand, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    if os.path.exists(cand_p):
        os.remove(cand_p)


if __name__ == "__main__":
    sys.exit(main())
