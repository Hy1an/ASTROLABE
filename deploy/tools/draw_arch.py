"""重绘系统架构图（2026-11-14 版：情报流水线上线、Kronos 已删）。

输出 docs/current/2026-11-14_系统架构图.png（相对本文件定位，跨机器可用）。
依赖：Pillow + Windows 微软雅黑字体（msyh.ttc / msyhbd.ttc）。
"""
import pathlib

from PIL import Image, ImageDraw, ImageFont

W, H = 1840, 1200
img = Image.new("RGB", (W, H), "white")
d = ImageDraw.Draw(img)

def F(sz, bold=False):
    p = r"C:\\Windows\\Fonts\\msyhbd.ttc" if bold else r"C:\\Windows\\Fonts\\msyh.ttc"
    return ImageFont.truetype(p, sz)

f_title = F(30, True); f_head = F(21, True); f_bt = F(17, True); f_b = F(15); f_s = F(13)

INK = (26, 32, 44); GRAY = (110, 110, 110)

def box(x, y, w, h, fill, border, dash=False, rad=14):
    d.rounded_rectangle([x, y, x + w, y + h], radius=rad, fill=fill,
                        outline=border, width=3)
    if dash:
        for i in range(x + 4, x + w - 4, 26):
            d.line([i, y, min(i + 13, x + w - 4), y], fill=border, width=5)
            d.line([i, y + h, min(i + 13, x + w - 4), y + h], fill=border, width=5)

def txt(x, y, s, font, color=INK, anchor="la"):
    d.text((x, y), s, font=font, fill=color, anchor=anchor)

def cbox(x, y, w, h, title, lines, fill, border, dash=False, tf=f_bt, bf=f_b):
    box(x, y, w, h, fill, border, dash)
    txt(x + w / 2, y + 12, title, tf, anchor="ma")
    yy = y + 12 + (tf.size + 6)
    for ln in lines:
        txt(x + w / 2, yy, ln, bf, GRAY, anchor="ma")
        yy += bf.size + 5

def arrow(p1, p2, color=(60, 60, 60), width=4, dash=False):
    x1, y1 = p1; x2, y2 = p2
    if dash:
        n = 26
        for i in range(n):
            t0, t1 = i / n, (i + 0.55) / n
            d.line([x1 + (x2 - x1) * t0, y1 + (y2 - y1) * t0,
                    x1 + (x2 - x1) * t1, y1 + (y2 - y1) * t1], fill=color, width=width)
    else:
        d.line([x1, y1, x2, y2], fill=color, width=width)
    import math
    ang = math.atan2(y2 - y1, x2 - x1); L = 14
    d.polygon([(x2, y2),
               (x2 - L * math.cos(ang - 0.45), y2 - L * math.sin(ang - 0.45)),
               (x2 - L * math.cos(ang + 0.45), y2 - L * math.sin(ang + 0.45))],
              fill=color)

def dline(x1, y1, x2, y2, color=(60, 60, 60), width=4):
    d.line([x1, y1, x2, y2], fill=color, width=width)

# 标题
txt(W / 2, 16, "ASTROLABE 系统架构图（2026-11-15 版 · WebUI 上线 · 25 对现货）", f_title, anchor="ma")

# 顶部外部组件
cbox(40, 90, 250, 80, "OKX 公开行情", ["HTTPS · 经 WARP", "dry-run 不下真单"],
     (240, 240, 240), (90, 90, 90))
cbox(560, 48, 440, 92, "Hermes Agent v0.23.1（真身已上线）",
     ["TG 网关 · magpie 网关模型（Command Code Plan）", "docker 沙箱只读：reports/freeze/strategies", "每日 09:05 早安判读（hermes cron）"],
     (232, 245, 250), (40, 120, 150))
cbox(1400, 90, 400, 64, "Telegram", ["确定性告警 / 晨报 / 情报全文文档（已接通）"],
     (232, 245, 250), (40, 120, 150))

# PRIMARY
cbox(40, 200, 740, 810, "", [], (234, 242, 251), (43, 108, 176), tf=f_head)
txt(64, 214, "PRIMARY — 主力机（Freqtrade dry-run · 冻结 v4.6 · 25 对现货）", f_head)
cbox(60, 272, 330, 108, "Freqtrade 2026.10 dry-run",
     ["EmaBreakout v4.6 · 三条闸门 · startup 399", "25 对 4H · vol_target 定仓 · 无交易密钥", "mem_limit 1g · healthcheck"],
     (255, 255, 255), (43, 108, 176))
cbox(430, 272, 330, 108, "okx-market 行情库",
     ["25 对 4H CSV→feather", "每小时增量同步", "data_audit 行情完整性审计"],
     (255, 255, 255), (43, 108, 176))
cbox(60, 412, 330, 150, "ft-cycle（每小时 :07）",
     ["采集(25对) → 心跳 → 农场提案", "→ 数据同步 → 探针 → 量化快照", "→ 复核 → 对账/磁盘守卫", "→ 主机快照 → 告警补发 · 不断链"],
     (255, 255, 255), (43, 108, 176))
cbox(430, 412, 330, 150, "ft-backup 备份链（每 6h）",
     ["sqlite 在线快照 + manifest", "本地 640 + 14 天轮换", "成功才推 BACKUP，失败不推", "OnFailure → Telegram"],
     (255, 255, 255), (43, 108, 176))
cbox(60, 592, 330, 150, "ft-daily 每日链（00:50 UTC）",
     ["行情审计 → 日报 → 复盘 → selfcheck", "→ 量化快照 → 台账 → 漂移 → 自动应用", "→ digest＝ASTROLABE 晨报 · 不断链", "OnFailure → Telegram"],
     (255, 255, 255), (43, 108, 176))
cbox(430, 592, 330, 150, "ft-agent（常驻 · 5 分钟）",
     ["38 条只读规则巡检", "critical 告警即时投递", "不承担模型网关", "随备份打包"],
     (255, 255, 255), (43, 108, 176))
cbox(60, 772, 400, 200, "ASTROLABE WebUI（单进程）",
     ["127.0.0.1:8765 只读看板", "Zero Trust / 内建 Basic Auth + 429 限流",
      "零外部 CDN · /api/healthz", "双模：实盘 / 仿真"],
     (240, 248, 255), (30, 90, 160), tf=f_bt)
cbox(480, 772, 280, 200, "reports / 受限通道",
     ["p5 日报 · daily_review · digest", "selfcheck(10) · quant_context",
      "host_snapshot · canonical_manifest", "serve_backup.py（audit-replica）",
      "只暴露：拉备份·领任务·推结果"],
     (246, 246, 250), (43, 108, 176), tf=f_bt)

# BACKUP
cbox(920, 200, 440, 430, "BACKUP — 异地备份 + 看门狗", [], (233, 249, 239), (47, 133, 90), tf=f_head)
cbox(945, 272, 390, 88, "primary-watch（每 10 分钟）",
     ["ping · 备份 ≤9h · 摘要相对归档 ≤26h", "连续 3 次触发告警"],
     (255, 255, 255), (47, 133, 90))
cbox(945, 382, 390, 112, "worker-nightly（21:20 CST）",
     ["单次唤醒 Worker", "先对账审计 → 再回测农场", "对账失败不阻断农场"],
     (255, 255, 255), (47, 133, 90))
cbox(945, 516, 390, 84, "vps-backup（每日 04:17）",
     ["整机备份 + 校验", "/srv/backup/primary-ft：PRIMARY 备份异地存档"],
     (255, 255, 255), (47, 133, 90))

# Worker
cbox(920, 680, 440, 420, "Worker — 间歇机（无驻留任务）", [],
     (255, 247, 230), (183, 121, 31), tf=f_head)
cbox(945, 762, 390, 96, "ft-audit（13:35 UTC · Persistent）",
     ["拉最新备份 → 独立复算", "回传对账结果 → selfcheck 第 9 项"],
     (255, 255, 255), (183, 121, 31))
cbox(945, 884, 390, 128, "回测农场 worker（唤醒时）",
     ["PRIMARY 队列 → docker 同 digest 回测", "backtest / lookahead / recursive 三类", "→ 回传归档 · 连败 ≥3 跳过 · 失败可见"],
     (255, 255, 255), (183, 121, 31))
cbox(945, 1034, 390, 56, "情报流水线（每日 08:00 CST · 已上线）",
     ["采集 → bge → 事件评级 → 本地 LLM → 归档 PRIMARY → TG"],
     (255, 255, 255), (183, 121, 31), tf=f_b, bf=f_s)

# 箭头
dline(290, 130, 660, 200)                           # OKX ->（折入 PRIMARY 顶部）
arrow((660, 200), (660, 268))                       #   ↓ 落到行情库
txt(300, 186, "25 对 4H 行情（WARP）", f_s, GRAY)
arrow((430, 326), (392, 326))                       # 行情库 -> 引擎（数据同步）
arrow((760, 487), (918, 487))                       # PRIMARY 备份链 -> BACKUP
txt(840, 424, "scp 备份", f_s, GRAY, anchor="ma")
txt(840, 444, "+manifest", f_s, GRAY, anchor="ma")
txt(840, 464, "成功才推", f_s, GRAY, anchor="ma")
arrow((780, 612), (918, 612), (47, 133, 90), 3)     # PRIMARY primary-watch-backup -> BACKUP（对称监控）
txt(848, 566, "primary-watch-backup", f_s, (47, 133, 90), anchor="ma")
txt(848, 584, "每 10 分钟 · 三振", f_s, GRAY, anchor="ma")
arrow((1140, 630), (1140, 676))                     # BACKUP -> Worker 唤醒
txt(1152, 636, "单次唤醒（21:20）", f_s, GRAY)
arrow((918, 838), (764, 878))                       # Worker -> PRIMARY 受限通道
txt(838, 896, "受限 SSH", f_s, GRAY, anchor="ma")
txt(838, 916, "回传结果", f_s, GRAY, anchor="ma")
txt(838, 936, "拉备份/领任务", f_s, GRAY, anchor="ma")
arrow((760, 920), (943, 1052), (183, 121, 31), 3)              # PRIMARY 量化快照 -> 情报（每日消费）
txt(830, 1010, "fetch_context", f_s, (183, 121, 31), anchor="ma")
txt(830, 1028, "量化快照（每日消费）", f_s, (183, 121, 31), anchor="ma")
arrow((410, 198), (1398, 106))                      # PRIMARY -> TG
txt(900, 158, "告警 / ASTROLABE 晨报 / 情报文档（同一 bot · 已接通）", f_s, GRAY)
arrow((1250, 198), (1398, 138))                     # BACKUP -> TG
arrow((1000, 94), (1398, 122), (40, 120, 150), 3)   # Hermes -> TG（对话/判读）
txt(1170, 96, "对话 / 09:05 判读", f_s, (40, 120, 150), anchor="ma")
arrow((720, 198), (800, 141), (43, 108, 176), 3)    # PRIMARY reports -> Hermes（只读挂载）
txt(640, 148, "只读 reports · host_snapshot", f_s, (43, 108, 176), anchor="ma")

# 图例
txt(W / 2, 1126, "实线＝已接通的数据/控制流；虚线＝待接入。调度权威：PRIMARY 四 timer（ft-cycle 每小时 11 步 · ft-backup 6h 链 · ft-daily 00:50 UTC 9 步链 · primary-watch-backup 10 分钟）+ BACKUP worker-nightly 21:20 CST。",
    f_s, GRAY, anchor="ma")
txt(W / 2, 1150, "WebUI 2026-11-15 上线（最小权限账号 + 认证网关）；情报 08:00 CST 含事件评级；LLM 一律不进决策链；Kronos 已删；仓库＝生产全镜像（manifest_check 防漂移）。",
    f_s, GRAY, anchor="ma")

OUT = pathlib.Path(__file__).resolve().parents[2] / "docs" / "current" / "2026-11-15_系统架构图.png"
OUT.parent.mkdir(parents=True, exist_ok=True)
img.save(str(OUT))
print("saved", OUT.name, OUT.stat().st_size)
