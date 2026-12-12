"""ops.farm —— 回测农场提案、派发、评分、缺口发现与统计验证领域。"""
from __future__ import annotations

COMMANDS = {
    "propose": ("farm_propose", "校验 staging/*.json 并原子转入回测队列"),
    "collect": ("farm_collect", "回收农场结果与汇总"),
    "worker": ("farm_worker", "在 Worker 容器执行回测农场队列"),
    "score": ("farm_score", "对农场回测结果按预注册判据打分"),
    "gap": ("farm_gap", "生成农场缺口候选 farm_gaps.json"),
    "heal": ("farm_heal", "重置连败农场任务重试"),
    "dsr": ("dsr", "计算 Deflated Sharpe Ratio"),
    "calib": ("calib_blend", "运行预注册参数/混合校准检验"),
    "research": ("research_loop", "生成研究闭环周报数据包"),
    "strategy-gate": ("strategy_gate", "策略变体 AST 静态安全闸门"),
}
