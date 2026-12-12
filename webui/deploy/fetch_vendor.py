#!/usr/bin/env python3
"""把看板依赖的外部 CDN 资源抓到本地 /srv/webui/vendor，实现离线可用。"""
import os
import re
import sys
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
OUT = "/srv/webui/vendor"
FONTS = os.path.join(OUT, "fonts")


def get(url, binary=True):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=40) as r:
        data = r.read()
    return data if binary else data.decode("utf-8")


def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(data, bytes) else "w"
    with open(path, mode) as f:
        f.write(data)


# 1) 图表引擎
for name, url in [
    ("chart.umd.min.js", "https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"),
    ("chartjs-adapter-date-fns.bundle.min.js",
     "https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3.0.0/dist/chartjs-adapter-date-fns.bundle.min.js"),
]:
    data = get(url)
    save(os.path.join(OUT, name), data)
    print("%-45s %8d bytes" % (name, len(data)))

# 2) Material Symbols 图标：优先读取 deploy/icons.txt，否则使用内置全量清单（68 个图标）
#    完整可变字体 4.0MB，按需子集后约 65KB
DEFAULT_ICONS = [
    "account_balance", "article", "autorenew", "balance", "bar_chart", "biotech",
    "bolt", "calendar_month", "calendar_today", "check", "chevron_left",
    "chevron_right", "close", "cloud_done", "cloud_off", "cloud_sync",
    "content_copy", "dashboard", "date_range", "dns", "donut_large", "download",
    "error", "expand_more", "fact_check", "fullscreen", "fullscreen_exit",
    "grid_view", "history", "info", "insights", "keyboard", "leaderboard",
    "lock_clock", "military_tech", "neurology", "newspaper",
    "notifications_active", "pause", "pause_circle", "payments", "pie_chart",
    "play_arrow", "psychology", "receipt", "receipt_long", "refresh", "schedule",
    "science", "search", "security", "sensors", "shield", "show_chart",
    "ssid_chart", "stacked_line_chart", "swap_horiz", "table_chart", "task_alt",
    "track_changes", "trending_down", "trending_up", "trophy", "verified_user",
    "visibility", "visibility_off", "warning", "wifi_off",
]
_icons_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons.txt")
if os.path.isfile(_icons_file):
    _raw = open(_icons_file, encoding="utf-8").read().strip()
    ICONS = ",".join(sorted({x.strip() for x in _raw.split(",") if x.strip()}))
else:
    ICONS = ",".join(sorted(set(DEFAULT_ICONS)))
css = get("https://fonts.googleapis.com/css2?family=Material+Symbols+Outlined:"
          "opsz,wght,FILL,GRAD@20..48,100..700,0..1,-50..200&icon_names=" + ICONS,
          binary=False)
m = re.search(r"url\((https://[^)]+)\)", css)
if not m:
    sys.exit("material symbols woff2 not found")
font = get(m.group(1))
save(os.path.join(FONTS, "material-symbols-outlined.woff2"), font)
save(os.path.join(OUT, "material-symbols.css"), """@font-face{font-family:'Material Symbols Outlined';font-style:normal;font-weight:100 700;font-display:block;src:url(/vendor/fonts/material-symbols-outlined.woff2?v=2) format('woff2');}
.material-symbols-outlined{font-family:'Material Symbols Outlined';font-weight:normal;font-style:normal;font-size:24px;line-height:1;letter-spacing:normal;text-transform:none;display:inline-block;white-space:nowrap;word-wrap:normal;direction:ltr;-webkit-font-feature-settings:'liga';font-feature-settings:'liga';-webkit-font-smoothing:antialiased;font-variation-settings:'FILL' 0,'wght' 400,'GRAD' 0,'opsz' 24;}
""")
print("%-45s %8d bytes" % ("material-symbols-outlined.woff2", len(font)))

# 3) 正文/等宽字体：只取 latin / latin-ext 子集
css = get("https://fonts.googleapis.com/css2?family=Google+Sans:wght@400;500;700"
          "&family=Google+Sans+Text:wght@400;500;600"
          "&family=Roboto+Mono:wght@400;500;600&display=swap", binary=False)
keep = []
total = 0
for block in re.split(r"(?=/\* )", css):
    if not block.strip():
        continue
    tag = block.split("*/")[0].replace("/*", "").strip()
    if tag not in ("latin", "latin-ext"):
        continue
    m = re.search(r"url\((https://[^)]+\.woff2)\)", block)
    if not m:
        continue
    fam = re.search(r"font-family:\s*'([^']+)'", block).group(1)
    wt = re.search(r"font-weight:\s*(\d+)", block).group(1)
    fn = "%s-%s-%s.woff2" % (fam.replace(" ", ""), wt, tag)
    data = get(m.group(1))
    save(os.path.join(FONTS, fn), data)
    total += len(data)
    keep.append(block.replace(m.group(1), "/vendor/fonts/" + fn))
save(os.path.join(OUT, "fonts.css"), "".join(keep))
print("font subsets kept: %d, total %d bytes" % (len(keep), total))
print("vendor dir:", sum(os.path.getsize(os.path.join(dp, f))
                        for dp, _, fs in os.walk(OUT) for f in fs), "bytes")
