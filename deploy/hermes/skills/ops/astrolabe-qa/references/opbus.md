# opbus —— Hermes 侧唯一合法的主机执行通道

沙箱里碰不到 systemd/docker，所有"问一句主机"的动作优先经标准本地 **MCP Server**（`opbus_mcp.py`，工具名为 `opbus_<verb>` 如 `opbus_selfcheck`、`opbus_logs`，带强类型 JSON Schema），过渡兼容通道仍支持 `op.sh`。
路径：`/srv/ft-dryrun/ops/opbus_mcp.py`（MCP over `stdio` 或 UDS `/srv/ft-dryrun/opbus/mcp.sock`）与 `/srv/ft-dryrun/opbus/bin/op.sh`（ro）。L1 动词不会出现在 MCP `tools/list` 且强制拒绝。

## 先看清单，再动词

```sh
sh /srv/ft-dryrun/opbus/bin/op.sh --catalog     # 唯一正确的清单入口
```

写成 `op.sh catalog` 会被拒（未知动词 'catalog'）。清单以外一律拒 —— 已见过 `propose.change`、`research.pack` 这类凭想象编的动词。

## 常用 READ（零风险）

```sh
op.sh selfcheck                       # 10 项自检，返回 fails[] —— 这才是真正的判决
op.sh snapshot                        # 容器/磁盘/内存/timer
op.sh logs name=cycle lines=40        # name ∈ {backup,cycle,daily,kill,opbus}
op.sh report name=p5                  # name 走白名单，见下
op.sh p5 ; op.sh ledger ; op.sh gate_status ; op.sh decisions
op.sh alerts ; op.sh policy ; op.sh tests
```

`report` 白名单（超出即拒）：`audit` `breadth` `drift` `farm_gaps` `host_snapshot` `p5` `p5_watch` `prereg_conc` `stop_anatomy` `trial_ledger`。

## 参数硬约束（历史 24 次被拒，一半来自这里）

| 参数 | 约束 | 常见错法 |
|---|---|---|
| `logs name=` | 只能 `backup`/`cycle`/`daily`/`kill`/`opbus` | 写成 `ft-backup`、`ft-cycle` |
| `logs lines=` | 1–200 | 写 500 |
| `reason=` | 必填且 ≥4 字（进审计） | 只写 `ok` |
| `gate.set value=` | 整数 1–8 | 写成 `"4"` |
| 写操作 | **每小时上限 6 次** | 循环里连发 |
| L1 动词 | `ctl.kill`/`change.param`/`whitelist`/`halt.reset` 只给人工 | 尝试代劳 |

## 分工：READ 随意，WRITE 必须有理由

WRITE 类（`ctl.pause`/`ctl.resume`/`run.cycle`/`svc.restart`/`farm.collect`/`heal.farm`/`decide.log`/`daily.dry`）会真的动系统。默认只用 READ。确需 WRITE：一次一条、带 `reason`、事后 `op.sh decisions` 读回。

`decide.log` 是留痕类，triage 收尾必写：

```sh
op.sh decide.log action=wake-triage why=<字段证据> outcome=<判定+做了什么>
```

## 三个判读陷阱

1. **`candle_age_h` 按 bar 开盘时间算**。采集器只收已收盘 bar，所以健康时该值在 4–8h 摆动，6h 阈值会周期性误报 `stale_candles`。判真伪看 `logs name=cycle` 里 collect 的 `"status":"ok"`、`gaps` 和 `closed=<n>`。
2. **`selfcheck rc=1` 不等于系统坏**。先读 `fails[]` 逐条分类：行情口径类 / Hermes cron 类 / 真故障。
3. **备份 `offsite rc=1` 要看 journal 原文**。`ssh: connect ... Network is unreachable` = 网络瞬断，本地归档已生成、6 小时后自动重试；不是备份链断裂。

## 不要做

- 不要为"看一眼"调 `run.cycle` —— 那是 WRITE，会跑整轮链。
- 不要用 opbus 改东西：参数/策略/白名单永远走人工 `ops/change.py`。
- 不要并发连发：写操作每小时上限 6 次。
