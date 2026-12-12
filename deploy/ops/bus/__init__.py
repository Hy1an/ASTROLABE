"""ops.bus —— 受控运维总线、动词路由、动作 TTL、事件唤醒与自配置领域。"""
from __future__ import annotations

COMMANDS = {
    "run": ("opbus", "处理 opbus/request/*.json 运维请求"),
    "mcp": ("opbus_mcp", "以标准本地 MCP Server (stdio/unix/http) 暴露受控动词"),
    "verbs": ("opverbs", "查看或执行 opverbs 白名单动词"),
    "decide": ("decide_log", "读写 AI 自主决策留痕日志"),
    "ttl": ("action_ttl", "查看或收敛有期限写的自动恢复 TTL"),
    "wake": ("hermes_wake", "处理 critical 告警事件唤醒队列"),
    "selfcfg": ("selfcfg", "Hermes SOUL 追加与自有 cron 安全管理"),
    "proposal": ("proposal", "L1 人工变更提案登记与查询"),
    "candidate": ("autonomy_candidate", "校验并提交自动参数应用候选"),
    "autoapply": ("autoapply", "按硬判据应用或回滚自动参数候选"),
    "change": ("change", "受控参数/策略变更通道"),
    "alert": ("alert", "分级告警队列写入、查询与 drain"),
}
