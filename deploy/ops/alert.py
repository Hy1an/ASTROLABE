#!/usr/bin/env python3
"""告警通道 v7：先落盘，分级投递，合并汇总，指纹去重。

设计原则（顺序不能反）：
  1. 事实先落盘：reports/alerts.jsonl 是唯一事实来源，投递只是尽力而为；
  2. 投递按通道分别记账：Telegram 成功、webhook 失败要能分别看出来；
  3. 失败可重试：--drain 重试未投递，最多 6 次；
  4. 指纹去重（6 小时）：去重键是 tag + 归一化正文（时间戳/数字归一），
     所以"对账副本 31 小时未更新"和"对账副本 32 小时未更新"算同一条；
  5. 分级：critical 立即发；high 攒到每小时 --drain 合并成一条汇总；
     info 只落盘不推送；
  6. 凭证只读 /etc/ft-alert.env（600 root），不落仓库、不进日志。

用法：
  alert.py <tag> <message> [--level critical|high|info] [--force]
  alert.py --test                  发一条自检消息（绕过去重与分级）
  alert.py --drain                 每小时：合并 high 汇总 + 重试失败投递 + 清理过期记录
  alert.py --status                打印计数与通道状态
  alert.py --policy                打印告警分级策略（critical/high/info）
  alert.py --seal [reason]         把历史未投递记录标记为不再补发
环境变量：ALERT_LEVEL（级别默认值）、ALERT_DETAIL（补充说明）、ALERT_FORCE=1（绕过去重）
退出码：0 至少一个通道送达或已落盘；1 有通道失败；2 用法错误
"""
import json
import os
import platform
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

ROOT = "/srv/ft-dryrun"
ALERTS = os.path.join(ROOT, "reports", "alerts.jsonl")
STATE = os.path.join(ROOT, "reports", "alerts_state.json")
LOGF = os.path.join(ROOT, "user_data", "logs", "alert.log")
ENVF = "/etc/ft-alert.env"
HOST = platform.node() or "unknown"
MAX_TRIES = 6
DEDUPE_SECONDS = 6 * 3600
TG_LIMIT = 4000
RETENTION_DAYS = 14
BUNDLE_TAG = "汇总"
BUNDLE_MAX_LINES = 10
# 只有落在最近这个窗口内的 high 才值得合并补发；更旧的直接标 stale 交给 _prune，
# 否则上线后第一次 drain 会把过去几天的积压一次性倒进手机。
BUNDLE_WINDOW_H = 24

_RE_TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?")
_RE_CLOCK = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_RE_NUM = re.compile(r"\d+(?:\.\d+)?")


def _now():
    return datetime.now(timezone.utc)


def _iso(t=None):
    return (t or _now()).isoformat()


def _short(text, limit):
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "."


def fingerprint(msg):
    """归一化正文，供去重使用：时间戳、时刻、数字一律抹平。

    这是 v7 的核心修复：旧版按完整 msg 去重，而调用方会把小时数/水位/时间戳写进
    正文，导致 6 小时窗口形同虚设（replica-stale 曾每小时一条、24 条/天）。
    """
    s = _RE_TS.sub("<ts>", msg or "")
    s = _RE_CLOCK.sub("<t>", s)
    s = _RE_NUM.sub("#", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def load_env(path=None):
    """解析 key=value；不 source，避免特殊字符被 shell 解释。"""
    p = path or ENVF
    out = {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip().strip('"').strip("'")
                out[k.strip()] = v
    except OSError:
        pass
    return out


def channels(env=None, env_path=None):
    """返回已配置的通道列表 [(name, dict)]。"""
    env = env if env is not None else load_env(env_path)
    ch = []
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = env.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat:
        ch.append(("telegram", {
            "token": token, "chat_id": chat,
            "host": env.get("TELEGRAM_API_HOST", "api.telegram.org").strip() or "api.telegram.org",
        }))
    url = env.get("WEBHOOK_URL", "").strip()
    if url:
        ch.append(("webhook", {"url": url}))
    return ch


def _tg_send(cfg, text, timeout=15):
    api = "https://%s/bot%s/sendMessage" % (cfg["host"], cfg["token"])
    body = json.dumps({
        "chat_id": cfg["chat_id"],
        "text": text[:TG_LIMIT],
        "disable_web_page_preview": True,
    }).encode()
    req = urllib.request.Request(api, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read().decode() or "{}")
    if not payload.get("ok"):
        raise RuntimeError("telegram: %s" % payload.get("description", "unknown"))
    return r.status


def _wh_send(cfg, text, timeout=10):
    body = json.dumps({"text": text}, ensure_ascii=False).encode()
    req = urllib.request.Request(cfg["url"], data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


SENDERS = {"telegram": _tg_send, "webhook": _wh_send}


def _state(path=None):
    p = path or STATE
    try:
        with open(p, "r", encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    if "records" not in s:  # 迁移 v3.13 的扁平结构
        recs = {}
        for k, v in s.items():
            recs[k] = {"ts": v.get("at") or _iso(), "tag": None, "msg": None,
                       "channels": {"webhook": dict(v)}}
        return {"v": 3, "records": recs}
    s.setdefault("v", 3)
    return s


def _save_state(s, path=None):
    p = path or STATE
    tmp = p + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def _dup_key(tag, text):
    return "%s|%s" % (tag, fingerprint(text))


def _recent_dupe(state, tag, msg, window=DEDUPE_SECONDS):
    """指纹去重：同 tag + 同归一化正文，6 小时内且已送达过一次即视为重复。"""
    cutoff = _now().timestamp() - window
    key = _dup_key(tag, msg)
    for rid, rec in state["records"].items():
        if rec.get("tag") != tag:
            continue
        stored = rec.get("fp")
        if stored != key and rec.get("msg") != msg:
            continue
        try:
            ts = datetime.fromisoformat(rec.get("ts", "")).timestamp()
        except (ValueError, TypeError):
            continue
        if ts < cutoff:
            continue
        if any(c.get("delivered") for c in (rec.get("channels") or {}).values()):
            return rid
    return None


def _record(tag, msg, level="critical", raw=None, alerts_path=None):
    p = alerts_path or ALERTS
    os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
    # 时间戳精度到微秒，但同一进程连续两条告警仍可能落在同一微秒 → rid 撞车会让
    # state 里后一条覆盖前一条（jsonl 有两条、投递状态只留一条）。加 6 位随机后缀杜绝。
    rid = "%s-%d-%s" % (_now().strftime("%Y%m%dT%H%M%S%f"), os.getpid(), uuid.uuid4().hex[:6])
    rec = {"id": rid, "ts": _iso(), "tag": tag, "host": HOST, "msg": msg, "level": level}
    if raw:
        rec["raw"] = _short(raw, 900)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def _strip_prefix(msg):
    """把 '[ft-dryrun] tag | host | 正文' 还原成正文（历史记录兼容）。"""
    m = msg or ""
    if m.startswith("[ft-dryrun] ") and " | " in m:
        parts = m.split(" | ", 2)
        if len(parts) == 3:
            return parts[2]
    return m


def _deliver(tag, text, force=False, state=None, rec_id=None, env_path=None, state_path=None, ch_override=None):
    st = state if state is not None else _state(state_path)
    ch = ch_override if ch_override is not None else channels(env_path=env_path)
    if not ch:
        return {"delivered": False, "reason": "no channel configured", "channels": {}}
    if not force:
        dupe = _recent_dupe(st, tag, text)
        if dupe:
            entry = st["records"].get(rec_id) if rec_id else None
            if entry is not None:
                entry.setdefault("channels", {})["_suppressed"] = {
                    "suppressed": True,
                    "reason": "duplicate",
                    "duplicate_of": dupe,
                }
                _save_state(st, state_path)
            return {"delivered": True, "duplicate_of": dupe, "channels": {}}
    results = {}
    for name, cfg in ch:
        try:
            code = SENDERS[name](cfg, text)
            results[name] = {"delivered": True, "http": code, "at": _iso(), "attempts": 1}
        except Exception as exc:  # noqa: BLE001
            results[name] = {"delivered": False, "reason": str(exc)[:200], "attempts": 1}
    entry = st["records"].get(rec_id) if rec_id else None
    if entry is None:
        entry = {"ts": _iso(), "tag": tag, "msg": text, "channels": {}}
        st["records"]["adhoc-%s" % int(_now().timestamp() * 1000)] = entry
    entry.setdefault("channels", {}).update(results)
    _save_state(st, state_path)
    return {"delivered": any(r.get("delivered") for r in results.values()), "channels": results}


LEVELS = ("critical", "high", "info")


def normalize_level(level=None):
    """级别语义：critical 立即推送；high 交给每小时 drain 汇总；info 只落盘不推送。"""
    lv = (level or os.environ.get("ALERT_LEVEL") or "critical").strip().lower()
    return lv if lv in LEVELS else "critical"


def send(tag, msg, force=False, level=None, state_path=None, alerts_path=None, log_path=None,
         env_path=None, ch_override=None):
    text = "[ft-dryrun] %s | %s | %s" % (tag, HOST, msg)
    detail = os.environ.get("ALERT_DETAIL", "").strip()
    if detail:
        text += " | " + detail
    if force:
        lv = "critical"
    else:
        # 2026-11-20 QUIET-1：路由改由 notify_policy 按 tag 决定（唯一事实源）。
        # 调用方显式 --level 只在 tag 未登记时作为默认值；--force 仍然强制推送。
        try:
            import notify_policy  # 同目录
            lv = notify_policy.level_for(tag, default_level=level)
        except Exception:
            lv = normalize_level(level)
    rec = _record(tag, text, level=lv, raw=msg, alerts_path=alerts_path)
    st = _state(state_path)
    st["records"][rec["id"]] = {"ts": rec["ts"], "tag": tag, "msg": text, "raw": msg,
                                "level": lv, "fp": _dup_key(tag, text), "channels": {}}
    if lv == "info":
        st["records"][rec["id"]]["channels"] = {"_suppressed": {"suppressed": True, "reason": "info"}}
        _save_state(st, state_path)
        print(json.dumps({"id": rec["id"], "level": lv, "suppressed": True,
                          "delivered": False}, ensure_ascii=False))
        return 0
    if lv == "high" and not force:
        st["records"][rec["id"]]["deferred"] = "high"
        _save_state(st, state_path)
        print(json.dumps({"id": rec["id"], "level": lv, "deferred": True,
                          "delivered": False}, ensure_ascii=False))
        return 0
    _save_state(st, state_path)
    out = _deliver(tag, text, force=force, state=st, rec_id=rec["id"],
                   env_path=env_path, state_path=state_path, ch_override=ch_override)
    ok = out.get("delivered")
    # 2026-11-20 AUTONOMY-2：critical 告警同时排进「唤醒队列」，
    # 由 ft-hermes-wake.timer 让 Hermes 醒来判读/处置（不阻塞告警投递本身）。
    if lv == "critical":
        try:
            import hermes_wake
            hermes_wake.enqueue(tag, msg, lv)
        except Exception:
            pass
    print(json.dumps({"id": rec["id"], **out}, ensure_ascii=False))
    if not ok:
        lp = log_path or LOGF
        os.makedirs(os.path.dirname(os.path.abspath(lp)), exist_ok=True)
        with open(lp, "a", encoding="utf-8") as f:
            f.write("%s %s  [投递失败 %s]\n" % (rec["ts"], text, out))
        return 1
    return 0


def _pending_for(rec, names, level=None):
    """这条记录是否还需要投递（未被任何通道送达、未封存、未合并、未抑制）。"""
    chans = rec.get("channels") or {}
    if chans.get("_suppressed"):
        return False
    lv = rec.get("level") or "critical"
    if level is not None and lv != level:
        return False
    if rec.get("bundled_at"):
        return False
    if any((chans.get(n) or {}).get("delivered") for n in names):
        return False
    if any((chans.get(n) or {}).get("sealed") for n in names):
        return False
    return True


def _bundle_highs(st, ch, names, state_path=None):
    """把本小时累积的 high 级记录合并成一条消息发出（v7：合并，而不是逐条补发）。"""
    fresh, stale = [], []
    for rid, rec in st["records"].items():
        if not _pending_for(rec, names, level="high"):
            continue
        try:
            age_h = (_now() - datetime.fromisoformat(rec.get("ts") or "")).total_seconds() / 3600.0
        except (ValueError, TypeError):
            age_h = 1e9
        (fresh if age_h <= BUNDLE_WINDOW_H else stale).append((rec.get("ts") or "", rid, rec))
    # 过窗的旧 high 不再补发：标成已了结交给 _prune，而不是把几天前的旧事塞进今天的汇总。
    dropped = 0
    for _ts, rid, rec in stale:
        rec.setdefault("channels", {})
        for name in names:
            cur = rec["channels"].setdefault(name, {})
            cur["sealed"] = True
            cur["reason"] = "stale-high-dropped"
        rec["bundled_at"] = _iso()
        dropped += 1
    cands = sorted(fresh)
    if not cands:
        _save_state(st, state_path)
        return {"bundled": 0, "dropped": dropped, "delivered": False}
    lines = []
    for _ts, _rid, rec in cands[:BUNDLE_MAX_LINES]:
        raw = rec.get("raw") or _strip_prefix(rec.get("msg") or "")
        lines.append("- %s: %s" % (rec.get("tag"), _short(raw, 160)))
    hidden = len(cands) - len(lines)
    if hidden > 0:
        lines.append("- 另有 %d 条同类，详见 reports/alerts.jsonl" % hidden)
    text = "[ft-dryrun] %s | %s | 本小时 %d 条待关注（high 合并）\n%s" % (
        BUNDLE_TAG, HOST, len(cands), "\n".join(lines))

    results = {}
    for name, cfg in ch:
        try:
            code = SENDERS[name](cfg, text)
            results[name] = {"delivered": True, "http": code, "at": _iso(), "via": "hourly-bundle"}
        except Exception as exc:  # noqa: BLE001
            results[name] = {"delivered": False, "reason": str(exc)[:200], "via": "hourly-bundle"}
    ok = any(r.get("delivered") for r in results.values())
    for _ts, rid, rec in cands:
        chans = rec.setdefault("channels", {})
        for name, res in results.items():
            if res.get("delivered"):
                chans[name] = dict(res, delivered=True)
            else:
                cur = chans.setdefault(name, {})
                cur["attempts"] = cur.get("attempts", 0) + 1
                cur["reason"] = res.get("reason")
                if cur["attempts"] >= MAX_TRIES:
                    cur["sealed"] = True
                    cur["reason"] = "bundle-retry-exhausted"
        if ok:
            rec["bundled_at"] = _iso()
        else:
            rec["bundle_attempts"] = rec.get("bundle_attempts", 0) + 1
    _save_state(st, state_path)
    return {"bundled": len(cands), "dropped": dropped, "delivered": ok, "channels": results}


def _retry_individual(st, ch, names, sleep_s=0.5):
    """非 high 记录（critical 失败重试）逐条补发；high 已由合并汇总覆盖。"""
    pending = []
    for rid, rec in st["records"].items():
        if not _pending_for(rec, names, level=None):
            continue
        if (rec.get("level") or "critical") == "high":
            continue
        for name, cfg in ch:
            cur = (rec.get("channels") or {}).get(name) or {}
            if cur.get("delivered") or cur.get("sealed"):
                continue
            if cur.get("attempts", 0) >= MAX_TRIES:
                continue
            pending.append((rid, name, cfg, rec))
    ok = fail = 0
    for rid, name, cfg, rec in pending:
        try:
            code = SENDERS[name](cfg, rec.get("msg") or "")
            rec.setdefault("channels", {})[name] = {
                "delivered": True, "http": code, "at": _iso(),
                "attempts": (rec["channels"].get(name, {}).get("attempts", 0) + 1)}
            ok += 1
        except Exception as exc:  # noqa: BLE001
            cur = rec.setdefault("channels", {}).setdefault(name, {})
            cur["attempts"] = cur.get("attempts", 0) + 1
            cur["reason"] = str(exc)[:200]
            fail += 1
        if sleep_s > 0:
            time.sleep(sleep_s)
    return {"pending": len(pending), "delivered": ok, "failed": fail}


def _prune(st):
    """清掉 14 天前已了结的记录，避免 alerts_state.json 无限增长。"""
    cutoff = _now().timestamp() - RETENTION_DAYS * 86400
    doomed = []
    for rid, rec in st["records"].items():
        chans = rec.get("channels") or {}
        settled = (any(c.get("delivered") for c in chans.values())
                   or any(c.get("sealed") for c in chans.values())
                   or bool(chans.get("_suppressed")) or bool(rec.get("bundled_at")))
        if not settled:
            continue
        try:
            ts = datetime.fromisoformat(rec.get("ts", "")).timestamp()
        except (ValueError, TypeError):
            continue
        if ts < cutoff:
            doomed.append(rid)
    for rid in doomed:
        st["records"].pop(rid, None)
    return len(doomed)


def drain(state_path=None, env_path=None, ch_override=None, sleep_s=0.5):
    st = _state(state_path)
    ch = ch_override if ch_override is not None else channels(env_path=env_path)
    if not ch:
        print(json.dumps({"skipped": "no channel configured"}, ensure_ascii=False))
        return 0
    names = [c[0] for c in ch]
    bundle = _bundle_highs(st, ch, names, state_path=state_path)
    retry = _retry_individual(st, ch, names, sleep_s=sleep_s)
    pruned = _prune(st)
    _save_state(st, state_path)
    out = {
        "bundle": {"records": bundle["bundled"], "delivered": bundle["delivered"],
                   "stale_dropped": bundle.get("dropped", 0)},
        "pending": retry["pending"],
        "delivered": retry["delivered"],
        "failed": retry["failed"],
        "pruned": pruned,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if retry["failed"] == 0 and (bundle["delivered"] or bundle["bundled"] == 0) else 1


def status(state_path=None, env_path=None, ch_override=None):
    st = _state(state_path)
    ch = ch_override if ch_override is not None else channels(env_path=env_path)
    recs = st["records"]
    und = 0
    deferred = 0
    per = {}
    by_level = {}
    names = [c[0] for c in ch]
    for rec in recs.values():
        chans = rec.get("channels") or {}
        lv = rec.get("level") or "critical"
        by_level[lv] = by_level.get(lv, 0) + 1
        if chans.get("_suppressed"):
            continue
        if rec.get("deferred") == "high" and not rec.get("bundled_at"):
            deferred += 1
        vals = list(chans.values())
        if not any(c.get("delivered") for c in vals) and not any(c.get("sealed") for c in vals):
            und += 1
        sealed = any(c.get("sealed") for c in chans.values())
        for name in names:
            cur = chans.get(name) or {}
            if not cur.get("delivered") and not sealed:
                per[name] = per.get(name, 0) + 1
    payload = {
        "records": len(recs),
        "undelivered": und,
        "deferred": deferred,
        "undelivered_by_channel": per,
        "by_level": by_level,
        "channels": names,
        "channel_ready": bool(ch),
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def seal(reason="pre-channel", state_path=None):
    """把当前所有记录标记为不再补发。
    用途：刚接通通道时，历史告警（几十条测试消息）不该一次性涌进手机。"""
    st = _state(state_path)
    n = 0
    for rec in st["records"].values():
        chans = rec.setdefault("channels", {})
        if any(c.get("delivered") for c in chans.values()):
            continue
        chans.setdefault("legacy", {})["sealed"] = True
        chans["legacy"]["reason"] = reason
        n += 1
    _save_state(st, state_path)
    print(json.dumps({"sealed": n, "reason": reason}, ensure_ascii=False))
    return 0


def _parse_opts(argv):
    level, force, rest = None, False, []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--level" and i + 1 < len(argv):
            level = argv[i + 1]
            i += 2
            continue
        if a.startswith("--level="):
            level = a.split("=", 1)[1]
            i += 1
            continue
        if a in ("--force", "-f"):
            force = True
            i += 1
            continue
        rest.append(a)
        i += 1
    return level, force, rest


def main():
    a = sys.argv[1:]
    if not a:
        print(__doc__)
        return 2
    if a[0] == "--drain":
        return drain()
    if a[0] == "--status":
        return status()
    if a[0] == "--seal":
        return seal(" ".join(a[1:]) or "pre-channel")
    if a[0] == "--policy":
        try:
            import notify_policy
            print(notify_policy.describe())
        except Exception as exc:  # noqa: BLE001
            print("读不到 notify_policy: %s" % exc)
        return 0
    if a[0] == "--test":
        return send("selftest", "这是一条自检消息；收到即代表告警通道打通。", force=True)

    level, force, rest = _parse_opts(a)
    tag = rest[0] if rest else "alert"
    msg = " ".join(rest[1:]) or tag
    # 安全网：systemd OnFailure 历史上只传实例名，正文等于 tag，毫无信息量。
    if msg == tag and tag.endswith(".service"):
        msg = "%s 单元失败（journalctl -u %s 查看原因）" % (tag, tag)
    if (os.environ.get("ALERT_FORCE") or "").strip().lower() in ("1", "true", "yes"):
        force = True
    return send(tag, msg, force=force, level=level)


if __name__ == "__main__":
    sys.exit(main())
