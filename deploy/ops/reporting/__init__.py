"""ops.reporting —— 晨报/周报聚合、自检、契约校验、复盘与主机快照领域。"""
from __future__ import annotations

COMMANDS = {
    "brief": ("brief_pack", "生成晨报唯一数据源 reports/brief_pack.json"),
    "brief-guard": ("brief_guard", "复核当日晨报是否发出，异常时触发兜底"),
    "weekly": ("weekly_pack", "生成周报数据包 reports/weekly_pack.json"),
    "digest": ("digest", "生成/发送每日结构化摘要"),
    "daily-review": ("daily_review", "生成每日策略与风控复盘报告"),
    "trade-review": ("trade_review", "确定性 SQLite 成交与止损核对"),
    "quant": ("quant_context", "生成量化上下文快照 quant_context.json"),
    "live": ("live_status", "采集引擎 REST 只读快照 live_status.json"),
    "contract": ("contract_check", "校验 brief_pack/weekly_pack 数据契约"),
    "selfcheck": ("selfcheck", "执行系统全量自检"),
    "p5": ("p5_watch", "刷新 P5 晋级进度与静默天数"),
    "host": ("host_snapshot", "采集容器/磁盘/内存/timer 主机快照"),
    "readiness": ("autonomy_readiness", "生成自主提交准备度体检报告"),
    "refresh-evidence": ("refresh_evidence", "刷新每日校准证据"),
    "notify-policy": ("notify_policy", "查看告警分级与路由策略"),
    "tg-probe": ("tg_probe", "探测 Telegram 通道连通性"),
    "unit-fail": ("unit_fail", "采集 systemd OnFailure 日志摘要"),
}
