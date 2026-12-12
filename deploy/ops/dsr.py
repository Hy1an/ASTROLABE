#!/usr/bin/env python3
"""dsr.py —— 纯标准库 Bailey & López de Prado (2014) 降维夏普比率（DSR）统计工具。

用于校准评估与农场多重检验防过拟合门禁：
  - 当实验累计试错 N 次时，纯粹随机策略的最大观测夏普期望 SR_0 会随 sqrt(ln N) 膨胀；
  - DSR 通过高阶矩（偏度 skew、总峰度 kurt）与多重检验零假设上界 SR_0 计算真实技能后验概率 P(SR* > 0)；
  - 默认门禁阈值 DSR >= 0.95（等价于显著性水平 alpha <= 0.05）。
"""
from __future__ import annotations

import math
from typing import Iterable

EULER_GAMMA = 0.5772156649015329


def norm_cdf(x: float) -> float:
    """标准正态累积分布函数 Phi(x)。"""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_ppf(p: float) -> float:
    """标准正态分位函数 Phi^{-1}(p)，纯二分法实现（64 步高精度）。"""
    if p <= 0.0:
        return -10.0
    if p >= 1.0:
        return 10.0
    lo, hi = -10.0, 10.0
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        if norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def expected_max_sr(n_trials: int, sr_std: float) -> float:
    """多重检验零假设下的期望最大夏普上界 E[max(SR)]。

    参数：
      n_trials: 累计评估试验次数 N（<=1 时不做多重惩罚，返回 0.0）
      sr_std:   与待测 SR 同一观测尺度下的试验夏普截面标准差
    """
    if n_trials <= 1 or sr_std <= 1e-12:
        return 0.0
    p1 = 1.0 - 1.0 / float(n_trials)
    p2 = 1.0 - 1.0 / (float(n_trials) * math.e)
    z1 = norm_ppf(max(1e-9, min(1.0 - 1e-9, p1)))
    z2 = norm_ppf(max(1e-9, min(1.0 - 1e-9, p2)))
    return float(sr_std) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)


def sample_moments(xs: Iterable[float]) -> dict:
    """计算单笔收益序列的高阶样本矩与未年化单笔夏普。"""
    vals = [float(x) for x in xs]
    n = len(vals)
    if n == 0:
        return {"n": 0, "mean": 0.0, "std": 0.0, "sr": 0.0, "skew": 0.0, "kurt": 3.0}
    mean = sum(vals) / n
    if n < 2:
        return {"n": n, "mean": mean, "std": 0.0, "sr": 0.0, "skew": 0.0, "kurt": 3.0}
    diffs = [x - mean for x in vals]
    var = sum(d * d for d in diffs) / (n - 1)
    std = math.sqrt(max(0.0, var))
    if std <= 1e-12:
        return {"n": n, "mean": mean, "std": 0.0, "sr": 0.0, "skew": 0.0, "kurt": 3.0}
    m3 = sum(d ** 3 for d in diffs) / n
    m4 = sum(d ** 4 for d in diffs) / n
    pop_std = math.sqrt(max(1e-24, sum(d * d for d in diffs) / n))
    skew = m3 / (pop_std ** 3)
    kurt = m4 / (pop_std ** 4)
    return {
        "n": n,
        "mean": mean,
        "std": std,
        "sr": mean / std,
        "skew": skew,
        "kurt": kurt,
    }


def deflated_sharpe_dsr(
    sr: float,
    n_obs: int,
    n_trials: int = 1,
    sr_std: float = 0.0,
    skew: float = 0.0,
    kurt: float = 3.0,
) -> tuple[float, float]:
    """计算 Deflated Sharpe Ratio 概率值，返回 (dsr, sr_0)。"""
    sr_0 = expected_max_sr(n_trials, sr_std)
    if n_obs <= 1:
        return 0.0, sr_0
    denom_var = 1.0 - float(skew) * float(sr) + ((float(kurt) - 1.0) / 4.0) * (float(sr) ** 2)
    denom_var = max(1e-9, denom_var)
    z = (float(sr) - sr_0) * math.sqrt(float(n_obs - 1)) / math.sqrt(denom_var)
    return round(norm_cdf(z), 6), round(sr_0, 6)
