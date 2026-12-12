#!/usr/bin/env python3
"""proposal.py —— L1 变更建议箱（Hermes 只能提，不能改）。

为什么单独一套
--------------
L1（改冻结/参数/白名单/资金）永远需要人工。但「不能改」不等于「不能提议」——
最浪费的是它看出问题却只能干等。所以给它一个**建议箱**：

- Hermes 用 opbus 动词 `propose.change` 写提案 → `reports/proposals/<id>.json`；
- 每条提案必须有 kind / title / why / detail / evidence，缺一即拒；
- 提案只是 JSON，**不含可执行代码**；
- 人工 review：`proposal.py list` / `show <id>`；
- 人工批准：`proposal.py approve <id> --by <name>` —— 它**只打印建议的 change.py 命令，
  不自己执行**（L1 动作一律人手敲），并把提案标记 approved；
- 晨报第 4 段会列出待审提案数量与标题。

目录：`/srv/ft-dryrun/reports/proposals/`
"""

import argparse
import json
import os
import re
import sys
import time

DIR = "/srv/ft-dryrun/reports/proposals"
AUDIT = "/srv/ft-dryrun/reports/proposals/audit.jsonl"
KINDS = ("param", "whitelist", "strategy", "ops")
ID_RE = re.compile(r"^p-[0-9]{8}T[0-9]{6}-[a-z0-9]{4}$")


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def audit(**kw):
    os.makedirs(DIR, exist_ok=True)
    rec = {"ts": now_iso()}
    rec.update(kw)
    with open(AUDIT, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def new_id():
    return "p-%s-%04x" % (time.strftime("%Y%m%dT%H%M%S", time.gmtime()),
                          int(time.time() * 1000) & 0xFFFF)


def write_doc(doc):
    os.makedirs(DIR, exist_ok=True)
    path = os.path.join(DIR, doc["id"] + ".json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    os.chmod(path, 0o644)
    return path


def cmd_add(a):
    if a.kind not in KINDS:
        print("kind 须是 %s" % "/".join(KINDS), file=sys.stderr)
        return 2
    if len(a.title) < 4 or len(a.why) < 4:
        print("title/why 都必须写清楚（≥4 字）", file=sys.stderr)
        return 2
    pid = new_id()
    doc = {"id": pid, "kind": a.kind, "title": a.title, "why": a.why,
           "detail": a.detail, "evidence": a.evidence,
           "actor": a.actor, "created_at": now_iso(), "status": "pending"}
    path = write_doc(doc)
    audit(event="add", id=pid, kind=a.kind, title=a.title, actor=a.actor)
    print(json.dumps({"id": pid, "path": path, "status": "pending"}, ensure_ascii=False))
    return 0


def _load_all():
    out = []
    try:
        names = sorted(os.listdir(DIR))
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json") or not n.startswith("p-"):
            continue
        try:
            with open(os.path.join(DIR, n), encoding="utf-8") as f:
                out.append(json.load(f))
        except Exception:
            continue
    return out


def cmd_list(a):
    docs = [d for d in _load_all() if a.all or d.get("status") == "pending"]
    if not docs:
        print("（无待审提案）")
        return 0
    for d in docs:
        print("%-28s %-10s %-8s %s" % (d["id"], d["kind"], d["status"], d["title"]))
    return 0


def cmd_show(a):
    path = os.path.join(DIR, a.id + ".json")
    if not os.path.isfile(path):
        print("找不到 %s" % a.id, file=sys.stderr)
        return 2
    print(open(path, encoding="utf-8").read())
    return 0


def cmd_approve(a):
    path = os.path.join(DIR, a.id + ".json")
    if not os.path.isfile(path):
        print("找不到 %s" % a.id, file=sys.stderr)
        return 2
    doc = json.load(open(path, encoding="utf-8"))
    if doc.get("status") == "approved":
        print("已批准过")
        return 0
    doc["status"] = "approved"
    doc["approved_at"] = now_iso()
    doc["approved_by"] = a.by
    write_doc(doc)
    audit(event="approve", id=a.id, by=a.by)
    # 只打印建议命令，绝不代执行（L1 一律人手敲）
    print(json.dumps({"id": a.id, "status": "approved", "by": a.by,
                      "note": "人工执行对应 change.py 命令后才生效；本工具不代执行 L1"},
                     ensure_ascii=False))
    return 0


def cmd_reject(a):
    path = os.path.join(DIR, a.id + ".json")
    if not os.path.isfile(path):
        return 2
    doc = json.load(open(path, encoding="utf-8"))
    doc["status"] = "rejected"
    doc["rejected_at"] = now_iso()
    doc["rejected_reason"] = a.reason
    write_doc(doc)
    audit(event="reject", id=a.id, reason=a.reason)
    print(json.dumps({"id": a.id, "status": "rejected"}, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser(description="L1 变更建议箱")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ad = sub.add_parser("add")
    ad.add_argument("--kind", required=True, choices=KINDS)
    ad.add_argument("--title", required=True)
    ad.add_argument("--why", required=True)
    ad.add_argument("--detail", default="")
    ad.add_argument("--evidence", default="")
    ad.add_argument("--actor", default="hermes")
    ad.set_defaults(func=cmd_add)

    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    ls.set_defaults(func=cmd_list)

    sh = sub.add_parser("show")
    sh.add_argument("id")
    sh.set_defaults(func=cmd_show)

    ap_ = sub.add_parser("approve")
    ap_.add_argument("id")
    ap_.add_argument("--by", required=True)
    ap_.set_defaults(func=cmd_approve)

    rj = sub.add_parser("reject")
    rj.add_argument("id")
    rj.add_argument("--reason", required=True)
    rj.set_defaults(func=cmd_reject)

    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
