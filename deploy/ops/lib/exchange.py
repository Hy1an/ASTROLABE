"""多交易所配置解析、交易对命名映射与数据目录定位（纯标准库）。

向后兼容默认行为：未配置环境变量且 config.json 未声明 exchange.name 时回退为 "okx"。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

SUPPORTED_EXCHANGES = ("okx", "binance", "bybit", "bitget")
DEFAULT_EXCHANGE = "okx"
_EXCHANGE_RE = re.compile(r"^[a-z0-9]{2,16}$")

# 各交易所默认 25 对参考白名单（可通过 config.json / freeze.json 覆盖）
_BASE_24_PAIRS = (
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "DOGE/USDT",
    "LINK/USDT", "UNI/USDT", "NEAR/USDT", "ADA/USDT", "ARB/USDT",
    "BCH/USDT", "BNB/USDT", "ENA/USDT", "FIL/USDT", "GRAM/USDT",
    "HYPE/USDT", "ONDO/USDT", "PEPE/USDT", "STX/USDT", "SUI/USDT",
    "TRUMP/USDT", "TRX/USDT", "WLD/USDT", "ZEC/USDT",
)
DEFAULT_PAIRS_BY_EXCHANGE: dict[str, tuple[str, ...]] = {
    "okx": _BASE_24_PAIRS[:16] + ("OKB/USDT",) + _BASE_24_PAIRS[16:],
    "binance": ("AVAX/USDT",) + _BASE_24_PAIRS,
    "bybit": ("AVAX/USDT",) + _BASE_24_PAIRS,
    "bitget": ("AVAX/USDT",) + _BASE_24_PAIRS,
}


def normalize_exchange(name: Any, default: str = DEFAULT_EXCHANGE) -> str:
    """规范化交易所标识；非法值回退 default（若 default 也非法则抛出 ValueError）。"""
    raw = str(name or "").strip().lower()
    if not raw:
        raw = str(default or DEFAULT_EXCHANGE).strip().lower()
    if not _EXCHANGE_RE.match(raw):
        raise ValueError(f"非法交易所标识: {name!r}")
    return raw


def load_config_safe(config_path: str | None) -> dict[str, Any]:
    """安全读取 config.json；缺失或解析失败返回空字典。"""
    if not config_path or not os.path.isfile(config_path):
        return {}
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def resolve_exchange_name(
    cfg: dict[str, Any] | None = None,
    config_path: str | None = None,
    explicit: str | None = None,
    default: str = DEFAULT_EXCHANGE,
) -> str:
    """按优先级解析交易所：显式参数 > 环境变量 > config.json > default。"""
    if explicit and str(explicit).strip():
        return normalize_exchange(explicit, default=default)
    for env_key in ("ASTROLABE_EXCHANGE", "FT_EXCHANGE", "FREQTRADE__EXCHANGE__NAME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return normalize_exchange(val, default=default)
    doc = cfg if isinstance(cfg, dict) else load_config_safe(config_path)
    ex_cfg = doc.get("exchange")
    if isinstance(ex_cfg, dict) and ex_cfg.get("name"):
        return normalize_exchange(ex_cfg.get("name"), default=default)
    return normalize_exchange(default, default=DEFAULT_EXCHANGE)


def split_pair(raw: str, default_quote: str = "USDT") -> tuple[str, str]:
    """把 BTC/USDT、BTC-USDT、BTC_USDT 或 BTC 解析为 (BASE, QUOTE)。"""
    s = str(raw or "").strip().upper()
    if not s:
        raise ValueError("空交易对")
    for sep in ("/", "-", "_"):
        if sep in s:
            base, quote = s.split(sep, 1)
            base, quote = base.strip(), quote.strip()
            if not base or not quote:
                raise ValueError(f"非法交易对格式: {raw!r}")
            return base, quote
    # 处理紧凑格式如 BTCUSDT（仅在常见计价币结尾且长度充足时拆分）
    for q in ("USDT", "USDC", "FDUSD", "BUSD", "BTC", "ETH"):
        if len(s) > len(q) and s.endswith(q):
            return s[: -len(q)], q
    return s, default_quote.upper()


def to_ccxt_pair(raw: str, default_quote: str = "USDT") -> str:
    """转换为 CCXT / Freqtrade 标准斜杠交易对（如 BTC/USDT）。"""
    base, quote = split_pair(raw, default_quote=default_quote)
    return f"{base}/{quote}"


def format_inst_id(raw: str, exchange: str = DEFAULT_EXCHANGE, default_quote: str = "USDT") -> str:
    """按交易所 REST API 约定格式化交易对 ID（OKX 用 BTC-USDT，Binance/Bybit/Bitget 用 BTCUSDT）。"""
    ex = normalize_exchange(exchange)
    base, quote = split_pair(raw, default_quote=default_quote)
    if ex == "okx":
        return f"{base}-{quote}"
    return f"{base}{quote}"


def csv_stem(raw: str, default_quote: str = "USDT") -> str:
    """统一本地 CSV 命名基名：<BASE>-<QUOTE>（与交易所无关，保证 data_sync 统一读取）。"""
    base, quote = split_pair(raw, default_quote=default_quote)
    return f"{base}-{quote}"


def feather_filename(raw: str, timeframe: str = "4h", default_quote: str = "USDT") -> str:
    """统一 Freqtrade feather 文件名：<BASE>_<QUOTE>-<tf>.feather。"""
    base, quote = split_pair(raw, default_quote=default_quote)
    return f"{base}_{quote}-{str(timeframe).lower()}.feather"


def exchange_data_dir(
    user_data_dir: str,
    exchange: str | None = None,
    cfg: dict[str, Any] | None = None,
    config_path: str | None = None,
) -> str:
    """返回指定交易所的 Freqtrade feather 目录：<user_data_dir>/data/<exchange>。"""
    ex = resolve_exchange_name(cfg=cfg, config_path=config_path, explicit=exchange)
    return os.path.join(user_data_dir, "data", ex)


def default_pairs_for_exchange(exchange: str = DEFAULT_EXCHANGE) -> tuple[str, ...]:
    """返回指定交易所的默认参考白名单。"""
    ex = normalize_exchange(exchange)
    return DEFAULT_PAIRS_BY_EXCHANGE.get(ex, DEFAULT_PAIRS_BY_EXCHANGE["binance"])


def detect_data_dirs(user_data_dir: str, cfg: dict[str, Any] | None = None) -> list[str]:
    """返回候选 feather 数据目录（优先配置交易所，其次已有 data/* 子目录）。"""
    out: list[str] = []
    primary = exchange_data_dir(user_data_dir, cfg=cfg)
    out.append(primary)
    data_root = os.path.join(user_data_dir, "data")
    if os.path.isdir(data_root):
        for name in sorted(os.listdir(data_root)):
            cand = os.path.join(data_root, name)
            if os.path.isdir(cand) and cand not in out:
                out.append(cand)
    return out
