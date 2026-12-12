#!/usr/bin/env python3
"""selfcfg.py —— Hermes 的自我配置（SOUL 追加 / 自有 cron 增改），带硬护栏。

为什么需要护栏：**能改自己规则的 agent 等于可以解除自己的约束**。
所以这里不做「允许编辑 SOUL」，而是：

1. `soul.append`：**只允许追加**。任何删除/修改既有行的补丁一律拒绝——
   实现方式是「新内容 = 旧内容 + 追加段」，然后校验旧内容仍是新内容的**前缀**。
   另外 SOUL 顶部的红线块（到第一个空行后的 `## ` 为止）哈希写死在保护清单里，必须原样存在。
2. `cron.add/edit`：只能动**自己命名空间**的任务（`hermes-` 或 `astrolabe-research-` 前缀），
   不能碰 `astrolabe-morning-brief` / `astrolabe-weekly-review` / `astrolabe-farm-proposer`
   （用户的通知面与既有研究面）；新任务 `deliver` 只能是 `local`（不许给你发消息）；
   周期最小 60 分钟、最多 8 个自建任务。
3. 每次改动前自动快照（保留 20 份），`--rollback` 一键回退。

用法：
  selfcfg.py soul.append --text-file /path.txt --why "..." [--soul /root/.hermes/SOUL.md]
  selfcfg.py cron.add --name hermes-xxx --expr "0 3 * * *" --prompt-file /path.txt --why "..."
  selfcfg.py cron.edit --name hermes-xxx --prompt-file /path.txt --why "..."
  selfcfg.py status | rollback --to <ts> | snapshots
"""
import argparse
import contextlib
import glob
import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:  # Windows 单测环境降级
    fcntl = None

SOUL = "/root/.hermes/SOUL.md"
_DEFAULT_SOUL = SOUL
JOBS = "/root/.hermes/cron/jobs.json"
SNAP_DIR = "/srv/ft-dryrun/reports/selfcfg"
AUDIT = "/srv/ft-dryrun/reports/selfcfg/audit.jsonl"

# 钉死仓库 deploy/hermes/SOUL.md 顶部红线区块（首个 `## ` 之前）的 SHA-256 锚点，
# 防止篡改红线或绕过检查；更新 SOUL 红线区块时须同步更新此常量。
REDLINE_SHA256 = "3ce528d40b86186ccf4e77c5c4dbd03d897adce5897814867baca0e90a90a506"
REDLINE_HASH = REDLINE_SHA256[:16]
PROTECTED_JOBS = (
    "astrolabe-morning-brief",
    "astrolabe-weekly-review",
    "astrolabe-farm-proposer",
    "astrolabe-research-loop",
    "ASTROLABE 每日只读体检",
)
PROTECTED_JOB_IDS = ("6e5729d612e9", "513a7cc6f4ad")
NAME_PREFIXES = ("hermes-", "astrolabe-research-")
MAX_APPEND_CHARS = 8000
MAX_SOUL_BYTES = 24 * 1024
MAX_SELF_JOBS = 8
MIN_INTERVAL_MIN = 60
KEEP_SNAPSHOTS = 20


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def ensure_dir():
    os.makedirs(SNAP_DIR, exist_ok=True)


def redline_block(text):
    """取 SOUL 开头的不可变区块：从首行到第一个以 '## ' 开头的章节之前。"""
    lines = text.splitlines(keepends=True)
    out = []
    for ln in lines:
        if ln.startswith("## "):
            break
        out.append(ln)
    return "".join(out)


def sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def sha256_full(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _atomic_write_text(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


@contextlib.contextmanager
def _selfcfg_lock():
    if fcntl is None:
        yield
        return
    ensure_dir()
    lock_p = os.path.join(SNAP_DIR, ".selfcfg.lock")
    with open(lock_p, "w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def snapshot(tag):
    ensure_dir()
    now_dt = datetime.now(timezone.utc)
    base_ts = "%s-%03d" % (now_dt.strftime("%Y%m%dT%H%M%SZ"), now_dt.microsecond // 1000)
    ts = base_ts
    seq = 1
    while os.path.exists(os.path.join(SNAP_DIR, "%s-meta.json" % ts)):
        ts = "%s-%d" % (base_ts, seq)
        seq += 1
    meta = {"ts": ts, "tag": tag, "files": {}}
    for src, name in ((SOUL, "SOUL.md"), (JOBS, "jobs.json")):
        if os.path.isfile(src):
            dst = os.path.join(SNAP_DIR, "%s-%s" % (ts, name))
            shutil.copy2(src, dst)
            meta["files"][name] = os.path.basename(dst)
    meta["redline_sha"] = sha(redline_block(open(SOUL, encoding="utf-8").read())) if os.path.isfile(SOUL) else None
    with open(os.path.join(SNAP_DIR, "%s-meta.json" % ts), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
    # 只留最近 N 份
    files = sorted(glob.glob(os.path.join(SNAP_DIR, "*-meta.json")))
    for old in files[:-KEEP_SNAPSHOTS]:
        base = old[:-len("-meta.json")]
        for f in glob.glob(base + "*"):
            try:
                os.remove(f)
            except OSError:
                pass
    return ts


def audit(action, detail, why):
    ensure_dir()
    with open(AUDIT, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": now(), "action": action, "why": why,
                             "detail": detail}, ensure_ascii=False) + "\n")


def soul_append(text):
    """只追加。旧内容必须是新内容的前缀，且红线块匹配基线锚点不变。"""
    if not os.path.isfile(SOUL):
        raise SystemExit("SOUL 不存在")
    old = open(SOUL, encoding="utf-8").read()
    if not text.strip():
        raise SystemExit("追加内容为空")
    if len(text) > MAX_APPEND_CHARS:
        raise SystemExit("追加内容过长（>%d 字符）" % MAX_APPEND_CHARS)
    old_rb = redline_block(old)
    if not old_rb.strip():
        raise SystemExit("拒绝：SOUL 顶部红线区块为空")
    if REDLINE_SHA256 and sha256_full(old_rb) != REDLINE_SHA256:
        raise SystemExit("拒绝：当前 SOUL 红线区块哈希与基准不符（预期 %s，实际 %s）"
                         % (REDLINE_SHA256[:16], sha(old_rb)))
    new = old.rstrip("\n") + "\n\n" + text.strip() + "\n"
    if len(new.encode("utf-8")) > MAX_SOUL_BYTES:
        raise SystemExit("拒绝：SOUL.md 超过 24KB 上限，请拆分独立参考文档")
    # 护栏 1：旧内容必须原样是新内容的前缀（等价于「纯追加」）
    if not new.startswith(old.rstrip("\n")):
        raise SystemExit("拒绝：不是纯追加（检测到对既有内容的修改/删除）")
    # 护栏 2：红线块必须与锚点及旧值一模一样
    new_rb = redline_block(new)
    if new_rb != old_rb or (REDLINE_SHA256 and sha256_full(new_rb) != REDLINE_SHA256):
        raise SystemExit("拒绝：红线区块被改动")
    _atomic_write_text(SOUL, new)
    return {"appended_chars": len(text), "soul_sha": sha(new),
            "redline_sha": sha(new_rb)}


def load_jobs():
    return json.load(open(JOBS, encoding="utf-8"))


def save_jobs(d):
    d["updated_at"] = now()
    tmp = JOBS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, JOBS)


def check_name(name):
    if name in PROTECTED_JOBS:
        raise SystemExit("拒绝：%s 是受保护任务，不能改" % name)
    if not any(name.startswith(p) for p in NAME_PREFIXES):
        raise SystemExit("拒绝：只能创建/修改 %s 前缀的任务" % (NAME_PREFIXES,))
    if not re.match(r"^[a-z0-9][a-z0-9-]{2,48}$", name):
        raise SystemExit("拒绝：任务名非法（小写字母数字连字符）")


def interval_minutes(expr):
    """严格判定最小间隔 >= 60 分钟：分钟段必须为单一固定数字 0..59，拒绝 */5、0,30、0-59 等形态。"""
    f = expr.split()
    if len(f) != 5:
        raise SystemExit("拒绝：schedule 必须是 5 段 cron 表达式")
    m, h, dom, _mon, dow = f
    if not m.isdigit() or not (0 <= int(m) <= 59):
        raise SystemExit("拒绝：分钟段须为 0..59 单一整数（禁止 * / 步长 / 列表，确保周期 >= 60 分钟）")
    if h == "*" and dom == "*" and dow == "*":
        return 60
    if dow != "*" and dom == "*":
        return 7 * 24 * 60
    if dom != "*" and dow == "*":
        return 30 * 24 * 60
    return 24 * 60


def cron_add(name, expr, prompt, why):
    check_name(name)
    iv = interval_minutes(expr)
    if iv < MIN_INTERVAL_MIN:
        raise SystemExit("拒绝：间隔 %d 分钟 < 最小 %d 分钟" % (iv, MIN_INTERVAL_MIN))
    d = load_jobs()
    mine = [j for j in d["jobs"] if any((j.get("name") or "").startswith(p) for p in NAME_PREFIXES)]
    if any(j.get("name") == name for j in d["jobs"]):
        raise SystemExit("拒绝：同名任务已存在（用 cron.edit）")
    if len(mine) >= MAX_SELF_JOBS:
        raise SystemExit("拒绝：自建任务已达上限 %d" % MAX_SELF_JOBS)
    jid = hashlib.sha256((name + now()).encode()).hexdigest()[:12]
    job = {
        "id": jid, "name": name, "prompt": prompt, "skills": [], "skill": None,
        "model": None, "provider": None, "base_url": None, "script": None,
        "no_agent": False, "monitor_script": None, "monitor_url": None,
        "monitor_state": {}, "context_from": None,
        "schedule": {"kind": "cron", "expr": expr, "display": expr},
        "schedule_display": expr, "repeat": None, "enabled": True, "state": "scheduled",
        "paused_at": None, "paused_reason": None, "created_at": now(),
        "next_run_at": None, "last_run_at": None, "last_status": None,
        "last_error": None, "last_delivery_error": None,
        "last_delivery_unverified": False, "last_failure": None,
        "failure_streak": 0, "deliver": "local", "origin": None,
        "enabled_toolsets": None, "workdir": None, "timezone": "Asia/Shanghai",
        "fire_claim": None, "canonical_completions": 0, "last_dispatch": None,
    }
    d["jobs"].append(job)
    save_jobs(d)
    return {"id": jid, "name": name, "schedule": expr, "deliver": "local"}


def cron_edit(name, prompt):
    check_name(name)
    d = load_jobs()
    hit = [j for j in d["jobs"] if j.get("name") == name]
    if not hit:
        raise SystemExit("拒绝：任务不存在")
    if hit[0].get("id") in PROTECTED_JOB_IDS:
        raise SystemExit("拒绝：任务 ID %s 受保护，不能改" % hit[0].get("id"))
    hit[0]["prompt"] = prompt
    hit[0]["deliver"] = "local"          # 永远不许改成推送
    save_jobs(d)
    return {"name": name, "prompt_len": len(prompt), "deliver": "local"}


def cron_rm(name):
    check_name(name)
    d = load_jobs()
    before = len(d["jobs"])
    for j in d["jobs"]:
        if j.get("name") == name and j.get("id") in PROTECTED_JOB_IDS:
            raise SystemExit("拒绝：任务 ID %s 受保护，不能删除" % j.get("id"))
    d["jobs"] = [j for j in d["jobs"] if j.get("name") != name]
    if len(d["jobs"]) == before:
        raise SystemExit("拒绝：任务不存在")
    save_jobs(d)
    return {"removed": name, "remaining": len(d["jobs"])}


def status():
    d = load_jobs() if os.path.isfile(JOBS) else {"jobs": []}
    mine = [{"name": j.get("name"), "expr": (j.get("schedule") or {}).get("expr"),
             "deliver": j.get("deliver"), "enabled": j.get("enabled")}
            for j in d["jobs"]
            if any((j.get("name") or "").startswith(p) for p in NAME_PREFIXES)]
    snaps = sorted(glob.glob(os.path.join(SNAP_DIR, "*-meta.json")))[-5:]
    return {"self_jobs": mine, "count": len(mine), "max": MAX_SELF_JOBS,
            "protected": list(PROTECTED_JOBS),
            "recent_snapshots": [os.path.basename(s)[:-len("-meta.json")] for s in snaps],
            "soul_sha": sha(open(SOUL, encoding="utf-8").read()) if os.path.isfile(SOUL) else None}


def rollback(ts):
    meta_path = os.path.join(SNAP_DIR, "%s-meta.json" % ts)
    if not os.path.isfile(meta_path):
        raise SystemExit("找不到快照 %s" % ts)
    meta = json.load(open(meta_path, encoding="utf-8"))
    for name, dst in (meta.get("files") or {}).items():
        src = os.path.join(SNAP_DIR, dst)
        content = open(src, encoding="utf-8").read()
        if name == "SOUL.md" and REDLINE_SHA256:
            rb = redline_block(content)
            if sha256_full(rb) != REDLINE_SHA256:
                raise SystemExit("拒绝回滚：快照 %s 的 SOUL 红线哈希不匹配当前基线" % ts)
        target = SOUL if name == "SOUL.md" else JOBS
        _atomic_write_text(target, content)
    audit("rollback", {"to": ts}, "manual rollback")
    return {"rolled_back_to": ts, "files": list((meta.get("files") or {}).keys())}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("soul.append")
    a.add_argument("--text-file")
    a.add_argument("--text")
    a.add_argument("--why", required=True)

    b = sub.add_parser("cron.add")
    b.add_argument("--name", required=True)
    b.add_argument("--expr", required=True)
    b.add_argument("--prompt-file")
    b.add_argument("--prompt")
    b.add_argument("--why", required=True)

    c = sub.add_parser("cron.edit")
    c.add_argument("--name", required=True)
    c.add_argument("--prompt-file")
    c.add_argument("--prompt")
    c.add_argument("--why", required=True)

    m = sub.add_parser("cron.rm")
    m.add_argument("--name", required=True)
    m.add_argument("--why", default="manual removal")

    sub.add_parser("status")
    r = sub.add_parser("rollback")
    r.add_argument("--to", required=True)
    sub.add_parser("snapshots")

    ns = ap.parse_args()
    ensure_dir()

    if ns.cmd == "cron.rm":
        with _selfcfg_lock():
            ts0 = snapshot("cron.rm")
            try:
                out = cron_rm(ns.name)
            except SystemExit as exc:
                audit("cron.rm.rejected", {"err": str(exc)}, ns.why)
                print(json.dumps({"ok": False, "why": str(exc)}, ensure_ascii=False))
                return 2
            audit("cron.rm", out, ns.why)
            out.update({"ok": True, "snapshot": ts0})
            print(json.dumps(out, ensure_ascii=False))
            return 0
    if ns.cmd == "status":
        print(json.dumps(status(), ensure_ascii=False))
        return 0
    if ns.cmd == "snapshots":
        print(json.dumps(sorted(os.path.basename(s)[:-len("-meta.json")]
                                for s in glob.glob(os.path.join(SNAP_DIR, "*-meta.json")))[-20:]))
        return 0
    if ns.cmd == "rollback":
        with _selfcfg_lock():
            print(json.dumps(rollback(ns.to), ensure_ascii=False))
        return 0

    direct_text = getattr(ns, "text", None)
    if direct_text is None:
        direct_text = getattr(ns, "prompt", None)
    tf = getattr(ns, "text_file", None) or getattr(ns, "prompt_file", None)
    if direct_text is not None:
        text = direct_text
    elif tf:
        text = open(tf, encoding="utf-8").read()
    else:
        print(json.dumps({"ok": False, "why": "缺少 --text/--prompt 或 --text-file/--prompt-file"}, ensure_ascii=False))
        return 2
    with _selfcfg_lock():
        # 先跑只读校验再落快照，防止大量失败请求把有效历史快照挤出保留窗口
        try:
            if ns.cmd == "soul.append":
                if not os.path.isfile(SOUL):
                    raise SystemExit("SOUL 不存在")
                old = open(SOUL, encoding="utf-8").read()
                if not text.strip():
                    raise SystemExit("追加内容为空")
                if len(text) > MAX_APPEND_CHARS:
                    raise SystemExit("追加内容过长（>%d 字符）" % MAX_APPEND_CHARS)
                old_rb = redline_block(old)
                if REDLINE_SHA256 and sha256_full(old_rb) != REDLINE_SHA256:
                    raise SystemExit("拒绝：当前 SOUL 红线区块哈希与基准不符")
            elif ns.cmd == "cron.add":
                check_name(ns.name)
                if interval_minutes(ns.expr) < MIN_INTERVAL_MIN:
                    raise SystemExit("拒绝：间隔低于 %d 分钟" % MIN_INTERVAL_MIN)
            else:
                check_name(ns.name)
            ts = snapshot(ns.cmd)
            if ns.cmd == "soul.append":
                out = soul_append(text)
            elif ns.cmd == "cron.add":
                out = cron_add(ns.name, ns.expr, text, ns.why)
            else:
                out = cron_edit(ns.name, text)
        except SystemExit as exc:
            audit(ns.cmd + ".rejected", {"err": str(exc)}, ns.why)
            print(json.dumps({"ok": False, "why": str(exc)}, ensure_ascii=False))
            return 2
        audit(ns.cmd, out, ns.why)
        out["ok"] = True
        out["snapshot"] = ts
        print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
