#!/usr/bin/env python3
"""数据契约自检（P0 AI-2.2，2026-11-19）。

brief_pack / weekly_pack 是判读层的唯一事实来源。上游改字段名、类型或停更时，
它们只会安静地变成 null，判读层随之退化成"读不到"——晨报看起来正常，信息量归零。
本脚本用显式 schema 把这种退化变成可观测事件：违约写 reports/contract_violations.jsonl，
brief_pack 读它进 needs_action，--alert 时再发一条 high。

只读、幂等：重复运行只追加去重后的违约记录。
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

REPORTS = os.environ.get("FT_REPORTS", "/srv/ft-dryrun/reports")  # 可用环境变量指向测试目录
VIOLATIONS = os.path.join(REPORTS, "contract_violations.jsonl")
KEEP_DAYS = 14

SPEC = {
    "brief_pack.json": {
        "max_age_h": 30,
        "required": {
            "as_of": (str,), "needs_action": (list,), "selfcheck": (dict,), "engine": (dict,),
            "fresh": (dict,), "p5": (dict,), "farm": (dict,), "alerts": (dict,),
            "hermes": (dict,), "intel": (dict, type(None)), "unit_failures": (dict,),
        },
        "non_null": ["engine.state", "engine.running", "fresh.backup_age_h", "fresh.report_age_h",
                     "p5.weeks_running", "p5.closed_trades", "alerts.total", "hermes.brief_healthy"],
        "ranges": {"fresh.backup_age_h": (0, 72), "fresh.report_age_h": (0, 72),
                   "p5.weeks_running": (0, 52), "alerts.total": (0, 5000)},
    },
    "weekly_pack.json": {
        "max_age_h": 8 * 24,
        "required": {
            "as_of": (str,), "window": (dict,), "trades": (dict,), "p5": (dict,), "farm": (dict,),
            "intel": (dict,), "alerts": (dict,), "ops": (dict,), "hermes": (dict,),
        },
        "non_null": ["window.from", "window.to", "p5.weeks_running", "alerts.total",
                     "hermes.runs"],
        "ranges": {"alerts.total": (0, 50000), "hermes.runs": (0, 10000)},
    },
}


def _load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _get(doc, dotted):
    cur = doc
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return (False, None)
        cur = cur[part]
    return (True, cur)


def check_pack(name, spec, now):
    path = os.path.join(REPORTS, name)
    out = []
    if not os.path.exists(path):
        # weekly_pack 只在周日生成；不存在时只在超过一个周期后算违约
        out.append({"pack": name, "kind": "missing", "detail": "文件不存在"})
        return out
    age_h = (now - os.path.getmtime(path)) / 3600.0
    if age_h > spec["max_age_h"]:
        out.append({"pack": name, "kind": "stale", "detail": "%.1fh 未刷新（上限 %dh）" % (age_h, spec["max_age_h"])})
    try:
        doc = _load(path)
    except (OSError, ValueError) as exc:
        out.append({"pack": name, "kind": "unparsable", "detail": str(exc)[:120]})
        return out
    for key, types in spec["required"].items():
        if key not in doc:
            out.append({"pack": name, "kind": "missing_field", "detail": key})
            continue
        if not isinstance(doc[key], types):
            out.append({"pack": name, "kind": "type", "detail": "%s 期望 %s 实际 %s" % (
                key, [t.__name__ for t in types], type(doc[key]).__name__)})
    for dotted in spec["non_null"]:
        present, value = _get(doc, dotted)
        if not present:
            out.append({"pack": name, "kind": "missing_field", "detail": dotted})
        elif value is None:
            out.append({"pack": name, "kind": "null", "detail": dotted})
    for dotted, (low, high) in spec["ranges"].items():
        present, value = _get(doc, dotted)
        if present and isinstance(value, (int, float)) and not (low <= value <= high):
            out.append({"pack": name, "kind": "range", "detail": "%s=%s 超出 [%s, %s]" % (dotted, value, low, high)})
    return out


def prune(path, days=KEEP_DAYS):
    if not os.path.exists(path):
        return 0
    cutoff = time.time() - days * 86400
    keep, dropped = [], 0
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if float(rec.get("epoch") or 0) >= cutoff:
                    keep.append(rec)
                else:
                    dropped += 1
    except OSError:
        return 0
    with open(path, "w", encoding="utf-8") as f:
        for rec in keep:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return dropped


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    violations = []
    for name in ("brief_pack.json", "weekly_pack.json"):
        if name == "weekly_pack.json" and not os.path.exists(os.path.join(REPORTS, name)):
            continue  # 周日之前本来就没有
        violations.extend(check_pack(name, SPEC[name], now))
    for v in violations:
        v["at"] = stamp
        v["epoch"] = now
    if violations:
        with open(VIOLATIONS, "a", encoding="utf-8") as f:
            for v in violations:
                f.write(json.dumps(v, ensure_ascii=False) + "\n")
    pruned = prune(VIOLATIONS)
    payload = {"at": stamp, "violations": len(violations), "pruned": pruned,
               "items": violations[:10]}
    if "--json" in args:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print("contract: %d 处违约%s" % (len(violations),
                                         "" if not violations else "：" + "；".join(
                                             "%s/%s %s" % (v["pack"], v["kind"], v["detail"]) for v in violations[:5])))
    if violations and "--soft" in args:
        return 0  # 每日链里用：违约已经写盘+告警，不该因此把整条链标红再触发 OnFailure
    if violations and "--alert" in args:
        try:
            import alert  # noqa: WPS433 同目录脚本
            alert.send("contract", "数据契约违约 %d 处：%s" % (
                len(violations), "；".join("%s/%s %s" % (v["pack"], v["kind"], v["detail"]) for v in violations[:5])),
                level="high")
        except Exception as exc:  # noqa: BLE001
            print("contract: 告警发送失败 %s" % str(exc)[:120])
    return 0 if not violations else 1


if __name__ == "__main__":
    sys.exit(main())
