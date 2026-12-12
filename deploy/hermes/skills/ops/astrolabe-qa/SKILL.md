---
name: astrolabe-qa
description: "Use when asked about ASTROLABE's current state, P5 progress, farm queue, intel, alerts or the week's numbers: one read-only aggregate command."
version: 1.0.0
author: ASTROLABE
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [astrolabe, ops, read-only, status, p5, farm, intel]
---

# ASTROLABE QA（只读问答聚合）

回答"现在怎么样 / P5 到哪了 / 农场有什么 / 上周呢 / 有什么告警"这类**状态类问题**时用本 skill。
一句话原则：**跑一个脚本，读一个 JSON，不要 grep 大文件**。

## When to Use

- "现在怎么样 / 系统正常吗 / 引擎在跑吗"
- "P5 到哪一步了 / 多少周了 / 还差几笔"
- "农场队列 / 有什么提案 / 提案结果"
- "今天情报 / 有没有高风险"
- "最近有哪些告警 / 单元为什么失败"
- "上周表现 / 周报"

## 怎么跑

```bash
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py            # 概览
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py status    # 状态
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py p5
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py farm
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py intel
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py alerts
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py unit      # 单元失败明细
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py weekly    # 周报数据
python3 /root/.hermes/skills/ops/astrolabe-qa/scripts/query.py all
```

数据源是沙箱内的只读挂载：

| 文件 | 内容 | 新鲜度 |
|---|---|---|
| `/srv/ft-dryrun/reports/brief_pack.json` | 当日全景（selfcheck/引擎/P5/农场/情报/告警/单元失败） | 每日 08:51 CST |
| `/srv/ft-dryrun/reports/weekly_pack.json` | 周报全景（交易/P5/农场/情报/告警/成本） | 每周日 19:50 CST |
| `/srv/ft-dryrun/reports/p5_progress.json` | P5 判据明细（brief_pack 兜底） | 每日 00:51 UTC |
| `/srv/ft-dryrun/reports/unit_failures.jsonl` | 单元失败记录（带 journalctl 尾部） | 每次 OnFailure |

## 回答规则

1. 数字直接引用脚本输出里的字段值，**不要换算、不要估算**；输出"读不到"就照实说读不到。
2. 先说事实，再说判断；不要给没有数据支撑的建议。
3. 时区：系统内部 UTC，用户侧 CST（UTC+8）；回答用 CST。
4. `brief_pack.as_of` 是数据生成时间——如果用户问"实时"，要说明这是最近一次聚合的时间点，沙箱里看不到更细的实时数据。
5. 需要写操作（改配置、提案入库、重启服务）时**不要自己动手**：说明该动作应由谁在主机上做。

## References

按需加载对应文档（禁止一股脑全读）：

- `references/opbus.md` — `op.sh` 动词清单、参数硬约束、READ/WRITE 分工、三个判读陷阱。
- `references/autonomy.md` — STANDING MANDATE 边界、7 类升级事故、`ctl.kill` 四谓词、`bt.run`、`gate.set`、`auto.candidate` 硬判据与 `selfcfg.py` 回滚。
- `references/reporting-and-farm.md` — 推送纪律、晨报口径、农场 `farm/staging/` 提案 schema 与情报 `measurement_only` 规则。
- `references/system-map.md` — 三机架构、`reports/` 路径清单、沙箱不可见路径、回测与台账判读基线。
- `references/lessons.md` — cron BLOCKED 禁令、百万 token 教训、A1 波动率反证与数据加载校验教训。
