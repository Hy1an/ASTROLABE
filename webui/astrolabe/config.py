"""运行配置与冻结常量：端口、默认模式、CORS、25 对冻结标的、引擎只读白名单。"""
import os

DEFAULT_PORT = 8765
FT_API = os.environ.get("FT_API", "http://127.0.0.1:8899")
DEFAULT_MODE = os.environ.get("WEBUI_DEFAULT_MODE", "auto").strip().lower()
if DEFAULT_MODE not in ("live", "mock", "auto"):
    DEFAULT_MODE = "auto"
CORS_ORIGIN = os.environ.get("WEBUI_CORS_ORIGIN", "").strip()

FROZEN_PAIRS = [
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "DOGE/USDT",
    "LINK/USDT", "UNI/USDT", "NEAR/USDT", "ADA/USDT", "ARB/USDT",
    "BCH/USDT", "BNB/USDT", "ENA/USDT", "FIL/USDT", "GRAM/USDT",
    "HYPE/USDT", "OKB/USDT", "ONDO/USDT", "PEPE/USDT", "STX/USDT",
    "SUI/USDT", "TRUMP/USDT", "TRX/USDT", "WLD/USDT", "ZEC/USDT",
]

ALLOWED_FT_ENDPOINTS = (
    "/api/v1/ping",
    "/api/v1/show_config",
    "/api/v1/balance",
    "/api/v1/profit",
    "/api/v1/status",
    "/api/v1/count",
    "/api/v1/performance",
    "/api/v1/pair_candles",
)
