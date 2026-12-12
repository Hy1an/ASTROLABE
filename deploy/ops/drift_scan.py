#!/usr/bin/env python3
"""漂移扫描（drift scan）—— 借鉴 calibrain-harness 的因果 Page-Hinkley 下行漂移检测。

对信号影子台账的**独立窗口**交易序列做两件事：

  1. 滚动期望（窗口 40 笔，bootstrap 95% CI）：期望 CI 上界 < 0 的时段 = 边际死亡区，
     下界 > 0 = 边际活着区。回答"边际什么时候活着、现在活没活"。
  2. 因果 Page-Hinkley 下行漂移检验（δ=0.002，λ=0.08，滞回 0.02）：仅使用历史前缀均值，
     无未来数据前视偏差，当连续收益相对历史均值明显恶化时报告变点时刻。

输入：reports/signal_ledger_trades.jsonl.gz（signal_ledger.py 产出）。
输出：reports/drift_scan.json + 一行摘要（stdout）。
纯 stdlib，host 直跑；纯测量件，不参与决策。退出码恒 0（失败才非 0）。
"""
import gzip
import json
import os
import random
import sys

FT = "/srv/ft-dryrun"
SRC = FT + "/reports/signal_ledger_trades.jsonl.gz"
OUT = FT + "/reports/drift_scan.json"
W = 40              # 滚动窗口（独立窗口笔数）
BOOT = 2000         # bootstrap 重采样
GAMMA = 0.98        # 保留兼容常量
DELTA = 0.002       # PH 容忍裕度（允许单笔微小波动不计入下行偏移）
LAMBDA = 0.08       # PH 告警阈值
HYSTERESIS = 0.02   # 滞回阈值：偏差回落到 0.02 内才重新武装，防连发碎告警
MIN_PH_TRADES = 20  # 因果前缀均值预热期最小样本数


def boot_ci(xs, rng):
    n = len(xs)
    if n < 5:
        return None, None
    means = sorted(sum(rng.choices(xs, k=n)) / n for _ in range(BOOT))
    return means[int(0.025 * BOOT)], means[int(0.975 * BOOT)]


def run_page_hinkley(xs, dates=None, delta=None, lam=None, hysteresis=None, min_trades=None):
    """因果 Page-Hinkley 下行漂移检测。

    仅使用截至 t-1 的历史前缀均值 mu_prev 作为参考基线，消除全样本前视偏差；
    统计量 m_t = sum_{k<=t} ((x_k - mu_{k-1}) + delta)，峰值 M_t = max_{k<=t} m_k，
    下行偏离 ph_t = M_t - m_t。当盈利能力低于历史均值超过 delta 时 ph_t 增大，
    超过阈值 lam 时触发变点告警；当 ph_t 回落至 hysteresis 以下时重新武装。
    """
    d = DELTA if delta is None else float(delta)
    l_thr = LAMBDA if lam is None else float(lam)
    hyst = HYSTERESIS if hysteresis is None else float(hysteresis)
    warmup = MIN_PH_TRADES if min_trades is None else int(min_trades)

    prefix_sum = 0.0
    m = 0.0
    peak_m = 0.0
    ph = 0.0
    armed = True
    alarm_indices = []
    alarms = []

    for i, raw_x in enumerate(xs):
        x = float(raw_x or 0.0)
        if i < warmup or i == 0:
            prefix_sum += x
            continue
        mu_prev = prefix_sum / i
        prefix_sum += x
        m += (x - mu_prev) + d
        if m > peak_m:
            peak_m = m
        ph = peak_m - m
        if armed and ph > l_thr:
            alarm_indices.append(i)
            alarms.append(dates[i] if dates and i < len(dates) else str(i))
            armed = False
        elif not armed and ph < hyst:
            armed = True

    return {
        "alarms": alarms,
        "alarm_indices": alarm_indices,
        "ph_last": round(ph, 6),
        "armed": armed,
    }


def scan(src_path=None, out_path=None):
    src = src_path or SRC
    dst = out_path or OUT
    opener = gzip.open if str(src).endswith(".gz") else open
    with opener(src, "rt", encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    ind = sorted((r for r in rows if r.get("independent_global", r.get("independent"))),
                 key=lambda r: r["open_date"])
    xs = [r.get("profit_ratio") or 0.0 for r in ind]
    dates = [r["open_date"][:16] for r in ind]
    n = len(xs)
    rng = random.Random(42)

    windows = []
    for i in range(0, max(0, n - W + 1), 5):
        seg = xs[i:i + W]
        lo, hi = boot_ci(seg, rng)
        windows.append({"end": dates[i + W - 1], "mean": round(sum(seg) / W, 5),
                        "ci_lo": None if lo is None else round(lo, 5),
                        "ci_hi": None if hi is None else round(hi, 5)})
    dead = [w for w in windows if w["ci_hi"] is not None and w["ci_hi"] < 0]
    alive = [w for w in windows if w["ci_lo"] is not None and w["ci_lo"] > 0]

    ph_res = run_page_hinkley(xs, dates=dates)
    merged = ph_res["alarms"]

    last = windows[-1] if windows else None
    if last is None:
        status = "not-enough-data"
    elif last["ci_hi"] is not None and last["ci_hi"] < 0:
        status = "dead"
    elif last["ci_lo"] is not None and last["ci_lo"] > 0:
        status = "alive"
    else:
        status = "undecided"

    payload = {
        "kind": "drift_scan",
        "as_of": ind[-1]["close_date"][:16] if ind else None,
        "n_independent": n,
        "window": W,
        "status_now": status,
        "last_window": last,
        "dead_segments": [w["end"] for w in dead],
        "alive_segments": [w["end"] for w in alive],
        "ph_alarms": merged,
        "ph_alarm_indices": ph_res["alarm_indices"],
        "ph_last": ph_res["ph_last"],
        "convention": ("独立窗口口径；profit_ratio 为单笔比例收益（100U 本金 / 4U 单笔）；"
                       "bootstrap 2000 次固定种子 42；因果 PH δ=0.002 λ=0.08 滞回=0.02"),
    }
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, dst)
    try:
        os.chmod(dst, 0o644)
    except OSError:
        pass
    print("drift: n=%d status=%s last_mean=%s alarms=%d dead=%d alive=%d"
          % (n, status, last["mean"] if last else "-", len(merged), len(dead), len(alive)))
    return payload


def main():
    scan()


if __name__ == "__main__":
    main()
