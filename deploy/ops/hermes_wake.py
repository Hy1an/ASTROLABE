#!/usr/bin/env python3
"""hermes_wake.py —— 事件驱动唤醒：出现 critical 告警时让 Hermes 立刻醒来看一眼。

为什么需要
----------
只靠 cron（09:05 晨报）意味着**凌晨出的事要等 9 小时才有人判读**——用户在 TG 收到
一条生硬的告警，却没人告诉他「这是什么、要不要动手」。事件驱动唤醒补上这一步。

机制
----
1. `alert.py` 投递 critical 告警后，把事件追加到 `reports/hermes_wake_queue.jsonl`
   （同一 tag 15 分钟内只排一次）；
2. `ft-hermes-wake.timer` 每 5 分钟跑本脚本 `--once`；
3. 本脚本取**最早的一个**事件，构造窄 prompt，调 `hermes -z`（锁 + 5 分钟超时）；
4. 它的输出写 `reports/hermes_wake_log.jsonl`，并且**只有它自己判断需要升级时才发 TG**。

护栏
----
- 只有 critical 且不在 EXCLUDE 里的 tag 才唤醒（晨报自己、自检、测试都不唤）；
- 单次最多处理 1 个事件，避免一次事故刷出十次唤醒；
- flock 单实例；唤醒次数每小时 ≤4（防 LLM 抖动把账单打爆）；
- prompt 里写死：**能自己修就修、修完写 decide.log、不要打扰用户，除非是七类重大事故。**
"""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time

REPORTS = "/srv/ft-dryrun/reports"
QUEUE = os.path.join(REPORTS, "hermes_wake_queue.jsonl")
LOG = os.path.join(REPORTS, "hermes_wake_log.jsonl")
LOCK = os.path.join(REPORTS, ".hermes_wake.lock")
RATE = os.path.join(REPORTS, ".hermes_wake_rate.json")

HERMES = os.environ.get("FT_AGENT_BIN", "/root/.local/bin/hermes")
EXCLUDE = {"digest", "selftest", "opbus-ok", "heartbeat", "weekly"}
DEDUPE_SEC = 900
MAX_PER_HOUR = 4
TIMEOUT = 300

PROMPT = """系统刚触发一条 {level} 告警，你是被它叫醒的运维判读员。

告警 tag：{tag}
告警内容：{msg}
时间：{ts}

你的任务（按顺序，不要跳过）：
1. 用 op.sh 查证到底发生了什么：先 `op.sh selfcheck`，再看相关的 `op.sh logs name=cycle|daily|backup|opbus lines=40`；
2. 判断这告警是**真事故**还是**噪音/已自愈**（例如告警发出后系统已恢复）；
3. 能自己处理就处理（你有 ctl.pause / ctl.resume / svc.restart / heal.farm / farm.collect 权限）；
4. **无论如何都要写一条决策日志**：`op.sh decide.log action=wake-triage why=<依据> outcome=<结论>`
5. 只有当它属于七类重大事故（引擎停摆且重启无效、kill-switch、冻结漂移、复算不一致、
   备份连败或>26h、磁盘≥90%、你处理不了且在恶化）时，才额外提醒用户；
   否则**不要打扰用户**，把结论留给明早晨报。

输出（≤6 行）：判定=真事故/噪音/已自愈；依据（引用具体字段）；做了什么；是否需要用户介入。"""


def now():
    return time.time()


def iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t or now()))


def load_rate():
    try:
        with open(RATE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_rate(d):
    tmp = RATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, RATE)


def enqueue(tag, msg, level, dedupe=True):
    """alert.py 调用：把一次 critical 告警排进唤醒队列。"""
    if (tag or "") in EXCLUDE:
        return False
    t = now()
    if dedupe:
        try:
            with open(QUEUE, encoding="utf-8") as f:
                for line in f.readlines()[-40:]:
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if e.get("tag") == tag and t - (e.get("epoch") or 0) < DEDUPE_SEC:
                        return False
        except OSError:
            pass
    rec = {"ts": iso(t), "epoch": t, "tag": tag, "level": level, "msg": msg[:800]}
    os.makedirs(REPORTS, exist_ok=True)
    with open(QUEUE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return True


def pop_event(consume=True):
    try:
        with open(QUEUE, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return None
    if not lines:
        return None
    ev = None
    rest = []
    for i, ln in enumerate(lines):
        if ev is None:
            try:
                ev = json.loads(ln)
                continue
            except Exception:
                continue
        rest.append(ln)
    if consume:
        tmp = QUEUE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(rest) + ("\n" if rest else ""))
        os.replace(tmp, QUEUE)
    return ev


def run_hermes(prompt):
    if not os.path.isfile(HERMES):
        return 127, "找不到 hermes 可执行文件：%s" % HERMES
    try:
        p = subprocess.run([HERMES, "-z", prompt], capture_output=True,
                           timeout=TIMEOUT, cwd="/root")
        out = (p.stdout or b"").decode("utf-8", "replace")
        err = (p.stderr or b"").decode("utf-8", "replace")
        return p.returncode, (out + ("\n" + err if err.strip() else ""))[:4000]
    except subprocess.TimeoutExpired:
        return 124, "唤醒超时（>%ds）" % TIMEOUT
    except Exception as exc:  # noqa: BLE001
        return 1, "唤醒异常：%s" % exc


WAKE_TOKEN_NEED = 8000  # 一次唤醒的保守 token 预算（判读+若干次 op.sh）


def budget_ok():
    """预算闸门：今日 LLM 用量超限时不唤醒（放权不能把额度烧光）。

    budget_guard.py --need N 的约定：exit 0 允许 / 3 拒绝 / 其它视为不可用（保守拒绝）。
    """
    guard = "/srv/ft-dryrun/ops/budget_guard.py"
    if not os.path.isfile(guard):
        return True, "no-guard"
    try:
        p = subprocess.run([sys.executable, guard, "--need", str(WAKE_TOKEN_NEED)],
                           capture_output=True, timeout=60)
        if p.returncode == 0:
            return True, "ok"
        return False, "budget-denied(rc=%d)" % p.returncode
    except Exception as exc:  # noqa: BLE001
        return False, "budget-error:%s" % exc


def once():
    os.makedirs(REPORTS, exist_ok=True)
    ok, why = budget_ok()
    if not ok:
        # 不消费事件：额度恢复后仍会处理，避免事件被静默丢弃
        print(json.dumps({"skipped": why}, ensure_ascii=False))
        return 0
    with open(LOCK, "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        rate = load_rate()
        t = now()
        hist = [x for x in (rate.get("wakes") or []) if t - x < 3600]
        if len(hist) >= MAX_PER_HOUR:
            print("唤醒次数已达上限 %d/小时，跳过" % MAX_PER_HOUR)
            return 0
        ev = pop_event()
        if not ev:
            return 0
        prompt = PROMPT.format(level=ev.get("level"), tag=ev.get("tag"),
                               msg=ev.get("msg"), ts=ev.get("ts"))
        rc, out = run_hermes(prompt)
        hist.append(t)
        rate["wakes"] = hist
        save_rate(rate)
        rec = {"ts": iso(), "tag": ev.get("tag"), "rc": rc, "out": out}
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(json.dumps({"woke": ev.get("tag"), "rc": rc}, ensure_ascii=False))
        return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--enqueue", nargs=2, metavar=("TAG", "MSG"))
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    if a.enqueue:
        ok = enqueue(a.enqueue[0], a.enqueue[1], "critical")
        print("queued" if ok else "skipped(dedupe/excluded)")
        return 0
    if a.status:
        rate = load_rate()
        n = 0
        try:
            with open(QUEUE, encoding="utf-8") as f:
                n = len([x for x in f.read().splitlines() if x.strip()])
        except OSError:
            pass
        print(json.dumps({"queued": n, "wakes_last_hour": len(rate.get("wakes") or []),
                          "log": LOG}, ensure_ascii=False))
        return 0
    return once()


if __name__ == "__main__":
    sys.exit(main())
