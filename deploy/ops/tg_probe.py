#!/usr/bin/env python3
"""Telegram 可达性哨兵（P0 AI-2.4，2026-11-19）。

2026-11-17 23:10–23:24 出现过三连超时（149.154.166.110 failed×116），当时系统毫无感知：
告警发不出去就等于没有告警。本脚本每小时随 heartbeat 跑一次 getMe（只读，不发消息），
把"通道本身可不可用"变成可观测状态：

- 状态写 reports/tg_probe.json（ok / latency / streak / error）；
- 连续 3 次失败 → 发一条 high（若此刻 TG 已不可用，这条会留在 alerts_state.json 里，
  等 drain 在恢复后补发，正好是"事后回执"）；
- 恢复时若曾告警过，再发一条 recovery。

只读：只调用 getMe，不发送任何业务消息；凭证从 /etc/ft-alert.env(600) 读取，不外泄。
"""
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

ENV_FILE = "/etc/ft-alert.env"
OUT = "/srv/ft-dryrun/reports/tg_probe.json"
TIMEOUT = 8
ALERT_AFTER = 3


def token():
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("TELEGRAM_BOT_TOKEN="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        return None
    return None


def probe():
    tok = token()
    started = time.time()
    if not tok:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN 不可读", "latency_ms": None}
    url = "https://api.telegram.org/bot%s/getMe" % tok
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "astrolabe-probe"}),
                                    timeout=TIMEOUT) as resp:
            body = json.loads(resp.read().decode() or "{}")
        return {"ok": bool(body.get("ok")), "latency_ms": int((time.time() - started) * 1000),
                "bot": (body.get("result") or {}).get("username"),
                "error": None if body.get("ok") else str(body.get("description"))[:120]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "latency_ms": int((time.time() - started) * 1000),
                "error": "%s: %s" % (type(exc).__name__, str(exc)[:120])}


def _load():
    try:
        with open(OUT, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    prev = _load()
    streak = int(prev.get("streak") or 0)
    alerted = bool(prev.get("alerted"))
    res = probe()
    reported = False
    if res.get("ok"):
        if alerted:
            _send("Telegram API 已恢复（此前连续 %d 次不可达）" % streak)
            reported = True
        streak = 0
        alerted = False
    else:
        streak += 1
        if streak >= ALERT_AFTER and not alerted:
            _send("Telegram API 连续 %d 次不可达（%s）——此刻的告警可能发不出去，恢复后会自动补发"
                  % (streak, res.get("error")))
            alerted = True
            reported = True
    doc = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ok": res.get("ok"),
           "latency_ms": res.get("latency_ms"), "bot": res.get("bot"), "error": res.get("error"),
           "streak": streak, "alerted": alerted}
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, OUT)
    if "--json" in args:
        print(json.dumps(doc, ensure_ascii=False))
    else:
        print("tg_probe: ok=%s latency=%sms streak=%s reported=%s" % (
            doc["ok"], doc["latency_ms"], streak, reported))
    return 0


def _send(msg):
    try:
        import alert  # noqa: WPS433
        alert.send("tg-probe", msg, level="high")
    except Exception as exc:  # noqa: BLE001
        print("tg_probe: 告警记录失败 %s" % str(exc)[:100])


if __name__ == "__main__":
    sys.exit(main())
