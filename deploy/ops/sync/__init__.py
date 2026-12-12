"""ops.sync —— 行情数据同步、清单核验、异地对账与恢复演练领域。"""
from __future__ import annotations

COMMANDS = {
    "data": ("data_sync", "将 OKX CSV 增量转为 Freqtrade feather"),
    "manifest": ("manifest_check", "校验 canonical 文件哈希一致性"),
    "replica": ("audit_replica", "触发或核验独立对账副本"),
    "restore-drill": ("restore_drill", "执行异地备份加密归档恢复演练"),
    "serve-backup": ("serve_backup", "受限 SSH 只读备份与农场拉取入口"),
}
