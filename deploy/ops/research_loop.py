#!/usr/bin/env python3
"""research_loop.py —— 每周研究复盘包：把「上周发生了什么 + 试过什么」整理成一份可读清单，
供 Hermes 自主决定「下周测什么」。

只读 + 写一个 pack 文件（reports/research_pack.json），不产生任务、不改任何东西。

打包内容：
1. 试验账：trial_ledger（N、夏普分布、最近试验列表）
2. 台账演出：signal_ledger 的 headline（independent）+ 最近 4 周逐月/逐对摘要
3. 漂移：drift_scan 的最近状态与死亡区
4. 农场：队列/在测/最近归档结果（含判据达成情况）
5. 情报：本周高影响事件条数与评级分布
6. **红线清单**（写死的三条否决模式）：右尾交换类（A1/trailing/ATRCAP 三次反证）、
   参数微调类（LEVER-1 已到边界）、多重检验（每 +1 试验抬 DSR 门槛 0.1~0.2）
7. 建议输入：给它算好「当前 DSR 门槛 vs 最高夏普」，让它在提案里直面成本
"""
import glob
import json
import os
import time

APP = "/srv/ft-dryrun"
REP = os.path.join(APP, "reports")
OUT = os.path.join(REP, "research_pack.json")


def jload(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def jl(path, limit=200):
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    out.append(json.loads(line))
    except Exception:
        return []
    return out[-limit:]


def dsr_hurdle(n, std):
    import sys
    sys.path.insert(0, os.path.join(APP, "ops"))
    try:
        from dsr import expected_max_sr
        return round(expected_max_sr(n, std), 4)
    except Exception:
        return None


def main():
    tl = jload(os.path.join(REP, "farm/trial_ledger.json"), {}) or {}
    led = jload(os.path.join(REP, "signal_ledger.json"), {}) or {}
    drift = jload(os.path.join(REP, "drift_scan.json"), {}) or {}
    gaps = jload(os.path.join(REP, "farm_gaps.json"), {}) or {}
    p5 = jload(os.path.join(REP, "p5_progress.json"), {}) or {}

    n = int(tl.get("n_trials") or 1)
    std = float(tl.get("sharpe_std") or 0)
    best = tl.get("sharpe_max")

    farm_recent = []
    for p in sorted(glob.glob(os.path.join(REP, "farm/*.json")), key=os.path.getmtime)[-8:]:
        d = jload(p, {}) or {}
        if d.get("kind") == "trial_ledger":
            continue
        farm_recent.append({
            "task": d.get("task") or os.path.basename(p)[:-5],
            "kind": d.get("kind"),
            "trades": d.get("total_trades"),
            "pf": round(d.get("profit_factor"), 3) if isinstance(d.get("profit_factor"), (int, float)) else None,
            "profit": round(d.get("profit_total_abs"), 3) if isinstance(d.get("profit_total_abs"), (int, float)) else None,
            "dd": round(d.get("max_drawdown_abs"), 3) if isinstance(d.get("max_drawdown_abs"), (int, float)) else None,
        })

    intel_scores = []
    for p in sorted(glob.glob(os.path.join(REP, "intel/scores-*.jsonl")))[-7:]:
        rows = jl(p, 500)
        hi = sum(1 for r in rows if (r.get("impact") or "").lower() in ("high", "critical"))
        intel_scores.append({"file": os.path.basename(p), "total": len(rows), "high": hi})

    pack = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "trial_ledger": {
            "n_trials": n,
            "sharpe_std": round(std, 4),
            "sharpe_max": best,
            "dsr_hurdle": dsr_hurdle(n, std),
            "gap_to_hurdle": (round(best - dsr_hurdle(n, std), 4)
                              if isinstance(best, (int, float)) and dsr_hurdle(n, std) is not None else None),
            "recent_trials": (tl.get("trials") or [])[-6:],
        },
        "ledger_headline": (led.get("headline") or {}),
        "ledger_global": (led.get("independent_global") or {}),
        "drift": {"status": drift.get("status"), "dead_segments": (drift.get("dead_segments") or [])[-3:]},
        "p5": {k: p5.get(k) for k in ("weeks_running", "closed_trades", "pending", "milestones_seen")},
        "farm_queue": [os.path.basename(p) for p in glob.glob(os.path.join(APP, "farm/queue/*.json"))],
        "farm_staging": [os.path.basename(p) for p in glob.glob(os.path.join(APP, "farm/staging/*.json"))],
        "farm_recent": farm_recent,
        "farm_gaps": {"candidates": len(gaps.get("candidates") or []),
                      "skipped": len(gaps.get("skipped") or [])},
        "intel_week": intel_scores[-7:],
        "red_lines": [
            "① 右尾交换类：任何「在高波动/大涨时减少参与」的过滤器已被反证三次（A1 高波动过滤、trailing 止盈、ATR 上限）。"
            "提这类实验必须在提案里回答「是否牺牲右尾」，并用均值/Calmar 判决，不得只看胜率或 PF。",
            "② 参数微调类：LEVER-1 已证明价格基准/持有期/移动止盈三个方向到达边界（7d→10d/14d 利润 13.29%→4.47%/6.97%）。"
            "重复微调同一参数不算新假设。",
            "③ 多重检验：每增加 1 个搜索类试验，DSR 门槛抬升约 0.1~0.2。当前 N 与门槛见上，"
            "若 gap_to_hurdle 仍为负，优先做「验证类」而非「搜索类」。",
        ],
        "how_to_use": (
            "读本文件后，自主决定下周 1-2 个实验（写入 farm/staging 或 staging_strategies），"
            "每条必须写清：改变哪个决策、预期判据、证据来源、是否触碰红线①。"
            "若无值得做的，明确说「本周不新增实验」并给出理由。"
        ),
    }
    os.makedirs(REP, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(pack, fh, ensure_ascii=False, indent=1)
    os.chmod(OUT, 0o644)
    print(json.dumps({"ok": True, "path": OUT,
                      "n_trials": n, "dsr_hurdle": pack["trial_ledger"]["dsr_hurdle"],
                      "gap_to_hurdle": pack["trial_ledger"]["gap_to_hurdle"],
                      "farm_recent": len(farm_recent)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
