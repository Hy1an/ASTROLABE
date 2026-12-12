#!/usr/bin/env python3
"""hermes_cron_audit.py —— Hermes(magpie) 内部 cron 的仓库声明 vs 运行态漂移检查。

背景（docs/audit/2026-11-24_架构审计四份证据.md §2）：Hermes 的 4 个 cron 只存在于 magpie 的
内部状态（/root/.hermes/cron/jobs.json），仓库里没有任何定义 ⇒ 整机重建必丢、改了什么
也无从审计。本工具把"仓库声明"（deploy/hermes/jobs/jobs.cron.json）与运行态对账。

用法：
    python3 hermes_cron_audit.py                    # 读默认路径
    python3 hermes_cron_audit.py --runtime /tmp/jobs.json --repo deploy/hermes/jobs/jobs.cron.json
    python3 hermes_cron_audit.py --json             # 机器可读输出
退出码：0 一致；1 有漂移/缺失；2 参数或读文件失败（launchd/systemd 下便于区分）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

DEFAULT_REPO = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "hermes", "jobs", "jobs.cron.json",
)
DEFAULT_RUNTIME = "/root/.hermes/cron/jobs.json"


def pick_repo(explicit):
    """仓库声明文件的定位：工具既可能从仓库跑（deploy/tools/），也可能从
    /srv/ft-dryrun/tools/ 或 /root/.hermes/jobs/ 旁边跑（已随 manifest 投放）。"""
    cands = [
        explicit,
        os.environ.get("HERMES_CRON_DECL"),
        "/root/.hermes/jobs/jobs.cron.json",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "hermes", "jobs", "jobs.cron.json"),
    ]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return explicit


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def runtime_jobs(raw):
    """兼容 [..] / {"jobs": [..]} / {"<name>": {...}} 三种形态。"""
    if isinstance(raw, list):
        return [j for j in raw if isinstance(j, dict)]
    if isinstance(raw, dict):
        for key in ("jobs", "crons", "items", "tasks"):
            if isinstance(raw.get(key), list):
                return [j for j in raw[key] if isinstance(j, dict)]
        out = []
        for name, val in raw.items():
            if isinstance(val, dict):
                item = dict(val)
                item.setdefault("name", name)
                out.append(item)
        return out
    return []


def check(repo_path, runtime_path):
    repo_path = pick_repo(repo_path)
    repo = load_json(repo_path)
    declared = [j for j in (repo.get("jobs") or []) if isinstance(j, dict)]
    if os.path.exists(runtime_path):
        runtime = runtime_jobs(load_json(runtime_path))
        runtime_error = None
    else:
        runtime, runtime_error = [], "运行态文件不存在（%s）：先在目标机确认 magpie 是否已装" % runtime_path

    by_name = {}
    for j in runtime:
        for key in ("name", "job_name", "title", "id"):
            if _norm(j.get(key)):
                by_name.setdefault(_norm(j.get(key)), j)
                break

    errors, warnings, ok = [], [], []
    jobs_dir = os.path.dirname(os.path.abspath(repo_path))
    for decl in declared:
        name = _norm(decl.get("name"))
        live = by_name.pop(name, None)
        if live is None:
            errors.append("运行态缺少任务 %s（%s）" % (name, decl.get("schedule_human")))
            continue
        sched = live.get("schedule") if isinstance(live.get("schedule"), dict) else {}
        live_expr = _norm(live.get("expr") or live.get("cron")
                          or sched.get("expr") or live.get("schedule_display"))
        decl_expr = _norm(decl.get("cron"))
        if live_expr and decl_expr and live_expr != decl_expr:
            errors.append("调度漂移 %s：仓库 %r ≠ 运行态 %r" % (name, decl_expr, live_expr))
        want_enabled = decl.get("expect_enabled", True)
        if want_enabled and live.get("enabled") is False:
            errors.append("任务被停用 %s（enabled=false，但仓库声明 expect_enabled=true）" % name)
        elif not want_enabled and live.get("enabled") is not False:
            warnings.append("声明 expect_enabled=false，但运行态仍启用 %s" % name)
        deliver = _norm(live.get("deliver"))
        want = _norm(decl.get("deliver"))
        if deliver and want and deliver.split(":")[0] != want.split(":")[0]:
            warnings.append("投递目标不同 %s：仓库 %r ≠ 运行态 %r" % (name, want, deliver))
        prompt_file = decl.get("prompt_file")
        if prompt_file:
            p = os.path.join(jobs_dir, prompt_file)
            if not os.path.isfile(p):
                errors.append("仓库 prompt 文件缺失 %s -> %s" % (name, p))
            else:
                want_text = _norm(open(p, encoding="utf-8").read())
                live_text = _norm(live.get("prompt") or live.get("message") or "")
                if live_text and want_text and live_text != want_text:
                    warnings.append(
                        "prompt 漂移 %s：运行态与 %s 不一致（%d vs %d 字符，运行态可能被 cron edit 改过）"
                        % (name, prompt_file, len(live_text), len(want_text))
                    )
        if not any(w.startswith(("调度漂移 " + name, "任务被停用 " + name, "prompt 漂移 " + name)) for w in warnings):
            ok.append(name)

    extra = list(by_name.values())
    for j in extra:
        nm = _norm(j.get("name") or j.get("id"))
        if j.get("enabled") is False:
            warnings.append("运行态存在未声明的**已停用**任务 %s（历史试验残留，不影响投递）" % nm)
        elif nm.startswith(("hermes-", "astrolabe-research-")):
            warnings.append("运行态存在仓库未声明的自建任务 %s（AI 自调度任务，属正常范围）" % nm)
        else:
            errors.append("运行态存在**启用中**的未声明任务 %s（仓库无对应声明）" % nm)
    return {"repo": repo_path, "runtime": runtime_path, "runtime_error": runtime_error,
            "ok": sorted(ok), "warnings": warnings, "errors": errors}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Hermes cron 仓库声明 vs 运行态漂移检查")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--runtime", default=DEFAULT_RUNTIME)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        report = check(args.repo, args.runtime)
    except (OSError, ValueError) as exc:
        print("读取失败：%s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("仓库声明：%s" % report["repo"])
        print("运行态：%s" % report["runtime"])
        if report["runtime_error"]:
            print("  ! %s" % report["runtime_error"])
        print("一致：%d 个任务%s" % (len(report["ok"]), ("（%s）" % ", ".join(report["ok"])) if report["ok"] else ""))
        for w in report["warnings"]:
            print("  WARN  %s" % w)
        for e in report["errors"]:
            print("  ERROR %s" % e)
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
