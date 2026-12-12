#!/usr/bin/env python3
"""farm_heal.py —— 农场失败自愈：清掉失败计数、把失败任务重新排队（幂等）。

给 Hermes 的自主动作之一（opbus 动词 heal.farm）。它只做三件事：
1. 读 farm/state.json 的 failed_counts 与 failed；
2. 对 failed_counts >= 3 的任务：把计数清零并重新排队（从 done/ 复制回 queue/）；
3. 打印做了什么，不碰任何在跑的任务、不删任何结果。

安全边界：只动 farm/queue、farm/done、farm/state.json 里的 failed_counts。
"""
import json
import os
import shutil
import sys
import time

APP = "/srv/ft-dryrun/farm"
QUEUE = os.path.join(APP, "queue")
DONE = os.path.join(APP, "done")
STATE = os.path.join(APP, "state.json")
MAX_TRIES_RESET = 3


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def main():
    st = load_json(STATE, {})
    counts = dict(st.get("failed_counts") or {})
    requeued = []
    for name, n in list(counts.items()):
        if not isinstance(n, int) or n < MAX_TRIES_RESET:
            continue
        dst = os.path.join(QUEUE, name)
        src = os.path.join(DONE, name)
        if os.path.isfile(dst):
            continue
        if not os.path.isfile(src):
            continue
        try:
            shutil.copy2(src, dst)
            os.chmod(dst, 0o644)
            requeued.append(name)
            counts[name] = 0
        except OSError as exc:
            print("重排失败 %s: %s" % (name, exc), file=sys.stderr)

    if requeued:
        st["failed_counts"] = counts
        st["healed_at"] = now_iso()
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE)

    print(json.dumps({"requeued": requeued,
                      "counts_after": {k: v for k, v in counts.items() if v}},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
