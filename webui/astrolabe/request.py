"""请求级参数归一化：?days 取值与 mock/live 模式判定。"""
from . import config


def parse_days(qs):
    """?days 归一化：非法或 <=0 回 90，上限 3650。"""
    try:
        days = int(qs.get("days", ["90"])[0])
        if days <= 0:
            days = 90
        elif days > 3650:
            days = 3650
    except (ValueError, TypeError):
        days = 90
    return days


def resolve_mock(qs, live_cnt):
    """mock 判定：URL 显式参数优先，否则遵循 WEBUI_DEFAULT_MODE（live / mock / auto）。"""
    mock_arg = qs.get("mock", [None])[0]
    if mock_arg is not None:
        return mock_arg.lower() in ("1", "true", "yes")
    if config.DEFAULT_MODE == "live":
        return False
    if config.DEFAULT_MODE == "mock":
        return True
    return live_cnt == 0
