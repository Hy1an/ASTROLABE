#!/usr/bin/env python3
"""校准混合权重评估（calibration blend）—— 集成 DSR 多重检验防过拟合门禁。

对信号影子台账的独立窗口样本评估一个候选否决过滤器，示范用例 = A1 波动率否决重测
（入场 ATR14% 前三分位的高波动档否决）：

  - 决策口径：均值/期望、类 Calmar 与 Bailey & López de Prado DSR（降维夏普比率）；
  - 技能判定：w* 为混合权重 MLE；bootstrap 2000 次（种子 42）给出期望差 95% CI；
  - 预注册判据（写死）：CI 下界 > 0 且 类 Calmar 改善 且 DSR >= 0.95 -> skill；
    前两者满足但 DSR < 0.95 -> multiple_testing_suspect。
"""
import gzip
import json
import math
import os
import random
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import dsr as dsr_mod  # noqa: E402

def _resolve_feather_dir():
    env_dir = os.environ.get("FT_FEATHER_DIR", "").strip()
    if env_dir:
        return env_dir
    for cfg_p in ("/freqtrade/user_data/config.json", "/srv/ft-dryrun/user_data/config.json"):
        if os.path.isfile(cfg_p):
            try:
                with open(cfg_p, "r", encoding="utf-8") as fh:
                    ex = str((json.load(fh).get("exchange") or {}).get("name") or "").strip().lower()
                if ex:
                    return "/freqtrade/user_data/data/" + ex
            except Exception:
                pass
    return "/freqtrade/user_data/data/okx"


TF_MS = 4 * 3600 * 1000
DATA = _resolve_feather_dir()
SRC_CANDIDATES = (
    os.environ.get("FT_SIGNAL_LEDGER", ""),
    "/freqtrade/user_data/reports/signal_ledger_trades.jsonl.gz",
    "/srv/ft-dryrun/reports/signal_ledger_trades.jsonl.gz",
)
SRC = next((p for p in SRC_CANDIDATES if p and os.path.isfile(p)), SRC_CANDIDATES[1])
BOOT = 2000
SEED = 42
MIN_DSR = 0.95


def load_trial_ledger():
    candidates = [
        os.environ.get("FT_TRIAL_LEDGER", ""),
        "/srv/ft-dryrun/reports/farm/trial_ledger.json",
        "/freqtrade/user_data/reports/trial_ledger.json",
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {"n_trials": 1, "sharpe_std": 0.0}


def evaluate_dsr_and_verdict(n_all, ci_lo, ci_hi, calmar_all, calmar_kept, kept_ratios, n_trials=1, ledger_sr_std=0.0):
    """结合 bootstrap CI、类 Calmar 改善与 DSR 计算最终 verdict（纯函数，无 IO）。"""
    moments = dsr_mod.sample_moments(kept_ratios)
    if n_trials >= 2 and moments["n"] >= 2:
        # 把试验总账年化夏普离散度折算至单笔收益夏普尺度，与抽样标准差先验取最大实现量纲一致
        sr_std_scaled = max(1.0 / math.sqrt(moments["n"] - 1), float(ledger_sr_std) / math.sqrt(365.0))
    else:
        sr_std_scaled = 0.0
    dsr_val, sr_0 = dsr_mod.deflated_sharpe_dsr(
        moments["sr"],
        moments["n"],
        n_trials=int(n_trials),
        sr_std=sr_std_scaled,
        skew=moments["skew"],
        kurt=moments["kurt"],
    )
    if n_all < 30:
        verdict = "not enough data"
    elif ci_lo > 0 and (calmar_kept or 0) > (calmar_all or 0):
        verdict = "skill" if dsr_val >= MIN_DSR else "multiple_testing_suspect"
    elif ci_hi < 0:
        verdict = "no skill"
    else:
        verdict = "undecided"
    return {
        "verdict": verdict,
        "dsr": dsr_val,
        "n_trials": int(n_trials),
        "sr_obs": round(moments["sr"], 6),
        "sr_0": sr_0,
        "skew": round(moments["skew"], 4),
        "kurt": round(moments["kurt"], 4),
    }


def atr_pct_series(pair):
    """该对 feather 的 ATR14%/close 序列（SMA 近似；决策时点可知）。"""
    import pandas as pd

    fn = os.path.join(DATA, pair.replace("/", "_") + "-4h.feather")
    df = pd.read_feather(fn)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - df["close"].shift(1)).abs(),
        (df["low"] - df["close"].shift(1)).abs(),
    ], axis=1).max(axis=1)
    atr = tr.rolling(14).mean()
    return pd.Series((atr / df["close"] * 100).values, index=df["date"].values)


def main():
    import pandas as pd

    rows = [json.loads(l) for l in gzip.open(SRC, "rt", encoding="utf-8")]
    ind = sorted((r for r in rows if r.get("independent_global", r.get("independent"))), key=lambda r: r["open_date"])
    cache = {}
    xs = []
    for r in ind:
        pair = r["pair"]
        if pair not in cache:
            cache[pair] = atr_pct_series(pair)
        s = cache[pair]
        ts = pd.Timestamp(r["open_date"]) - pd.Timedelta(milliseconds=TF_MS)
        v = s[s.index == ts.to_datetime64()]
        xs.append(float(v.iloc[0]) if len(v) else None)

    paired = [(r, v) for r, v in zip(ind, xs) if v is not None]
    vals = sorted(v for _, v in paired)
    q1, q2 = vals[len(vals) // 3], vals[2 * len(vals) // 3]

    def bucket(v):
        return "low" if v < q1 else ("mid" if v < q2 else "high")

    def stats(sub):
        rs = [r.get("profit_ratio") or 0.0 for r in sub]
        n = len(rs)
        eq, peak, maxdd = 0.0, 0.0, 0.0
        for x in rs:
            eq += x
            peak = max(peak, eq)
            maxdd = max(maxdd, peak - eq)
        wins = sum(1 for r in sub if (r.get("profit_ratio") or 0) > 0)
        return {
            "n": n,
            "winrate": round(wins / n, 4) if n else None,
            "expectancy": round(sum(rs) / n, 5) if n else None,
            "profit_abs_sum": round(sum(r.get("profit_abs") or 0 for r in sub), 2),
            "total_ratio": round(eq, 4),
            "max_dd": round(maxdd, 4),
            "calmar_like": round(eq / maxdd, 3) if maxdd > 1e-9 else None,
        }

    lowmid = [r for r, v in paired if bucket(v) != "high"]
    high = [r for r, v in paired if bucket(v) == "high"]
    st_all, st_kept, st_high = stats([r for r, _ in paired]), stats(lowmid), stats(high)

    p_base = st_all["winrate"]
    p_high = st_high["winrate"]
    if p_high is not None and p_base and p_high > p_base and st_high["n"]:
        labels = [1 if (r.get("profit_ratio") or 0) > 0 else 0 for r in high]
        best_w, best_ll = 0.0, -1e18
        w = 0.0
        while w <= 1.0001:
            ll = 0.0
            for y in labels:
                p = min(0.999, max(0.001, w * p_high + (1 - w) * p_base))
                ll += math.log(p if y else 1 - p)
            if ll > best_ll:
                best_ll, best_w = ll, w
            w += 0.01
        w_star = round(best_w, 2)
    else:
        w_star = 0.0

    rng = random.Random(SEED)
    all_r = [r.get("profit_ratio") or 0.0 for r, _ in paired]
    kept_r = [r.get("profit_ratio") or 0.0 for r in lowmid]
    deltas = []
    for _ in range(BOOT):
        a = sum(rng.choice(all_r) for _ in all_r) / len(all_r)
        k = sum(rng.choice(kept_r) for _ in kept_r) / len(kept_r)
        deltas.append(k - a)
    deltas.sort()
    ci = [round(deltas[int(0.025 * BOOT)], 5), round(deltas[int(0.975 * BOOT)], 5)]

    ledger = load_trial_ledger()
    eval_res = evaluate_dsr_and_verdict(
        st_all["n"], ci[0], ci[1],
        st_all["calmar_like"], st_kept["calmar_like"],
        kept_r,
        n_trials=ledger.get("n_trials", 1),
        ledger_sr_std=ledger.get("sharpe_std", 0.0),
    )

    payload = {
        "kind": "calib_blend",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "candidate": "A1 波动率否决重测：入场 ATR14% 前三分位（high）否决",
        "note": ("评估工具非启用开关；CI 下界>0 且类 Calmar 改善且 DSR>=0.95 才判 skill"),
        "thresholds": {"q1": round(q1, 3), "q2": round(q2, 3)},
        "w_star": w_star,
        "ci_expectancy_delta": {"kept_minus_all": ci},
        "dsr": eval_res["dsr"],
        "n_trials": eval_res["n_trials"],
        "sr_obs": eval_res["sr_obs"],
        "sr_0": eval_res["sr_0"],
        "skew": eval_res["skew"],
        "kurt": eval_res["kurt"],
        "all": st_all,
        "kept_lowmid": st_kept,
        "removed_high": st_high,
        "verdict": eval_res["verdict"],
        "verdict_rule": "CI 下界>0 且类 Calmar 改善且 DSR>=0.95 -> skill；DSR 不足 -> multiple_testing_suspect",
    }
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main()
