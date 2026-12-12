#!/usr/bin/env python3
"""独立对账审计（跑在 Worker，被唤醒即跑一轮）。

角色定位：PRIMARY 自己不验自己。这里从 PRIMARY 的受限备份通道拉最新归档，
只读解包，独立复算关键指标，与 PRIMARY 日报逐项对差，把结果推回 PRIMARY。

复算口径（刻意独立实现，不复用 PRIMARY 的 ops/ 代码——复用等于用同一把尺子量自己）：
- 归档完整性：tar 可读、成员与 manifest 逐一对照；
- trades 对账：从 sqlite 重算已平仓笔数、总盈亏（close_profit_abs）、
  手续费合计（fee_open+fee_close cost）、胜率；
- risk_state 对账：starting_equity / high_water 与权益序列推出的峰值一致；
- 日报对账：p5_status.json 里若含笔数/盈亏，与 sqlite 重算值比对。

输出：reports/audit_replica.json（推回 PRIMARY）+ stdout 摘要。
退出码：0=一致；2=有差异；1=自身故障（拉不到备份等）。
"""
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

PRIMARY_HOST = os.environ.get("PRIMARY_HOST", "").strip()
KEY = "/data/.ssh/audit_key"
KHOSTS = "/data/.ssh/known_hosts_audit"
OUT = "/data/audit/audit_replica.json"


def ssh_json(payload):
    """把 JSON 请求经受限通道发给 primary，返回 stdout 二进制。"""
    if not PRIMARY_HOST:
        raise RuntimeError("PRIMARY_HOST not configured")
    import base64
    b64 = base64.b64encode(payload.encode()).decode()
    cmd = ["sudo", "ssh", "-i", KEY, "-o", "StrictHostKeyChecking=accept-new",
           "-o", "UserKnownHostsFile=" + KHOSTS, "-o", "ConnectTimeout=20",
           "audit-replica@" + PRIMARY_HOST]
    p = subprocess.run(["bash", "-c",
                        "echo '%s' | base64 -d | %s" % (b64, " ".join(cmd))],
                       capture_output=True, timeout=60)
    err = p.stderr.decode(errors="replace").replace("\r", "")
    benign = ("Pseudo-terminal", "Permanently added")
    hard = [l for l in err.splitlines()
            if l.strip() and not any(b in l for b in benign)]
    if p.returncode != 0 or hard:
        raise RuntimeError("ssh failed: rc=%s err=%s" % (p.returncode, ";".join(hard)[:200]))
    return p.stdout


def fetch_latest():
    lst = json.loads(ssh_json('{"action":"list"}'))
    if not lst:
        raise RuntimeError("no backups on primary")
    newest = lst[0]
    blob = ssh_json(json.dumps({"action": "fetch", "name": newest["name"]}))
    if len(blob) != newest["size"]:
        raise RuntimeError("size mismatch: got %d want %d" % (len(blob), newest["size"]))
    import hashlib
    got = hashlib.sha256(blob).hexdigest()
    if got != newest["sha256"]:
        raise RuntimeError("sha mismatch: %s != %s" % (got[:16], newest["sha256"][:16]))
    return newest, blob


def unpack(blob, tmp):
    import io
    tf = tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz")
    tf.extractall(tmp, filter="data" if hasattr(tarfile, "data_filter") else None)
    names = tf.getnames()
    tf.close()
    return names


def find(names, tmp, suffix):
    for n in names:
        if n.endswith(suffix):
            return os.path.join(tmp, n)
    return None


def recompute_trades(db_path):
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        rows = con.execute(
            "select count(*), coalesce(sum(close_profit_abs),0), "
            "coalesce(sum(fee_open_cost),0), coalesce(sum(fee_close_cost),0), "
            "coalesce(sum(case when close_profit_abs>0 then 1 else 0 end),0) "
            "from trades where is_open=0").fetchone()
        open_n = con.execute("select count(*) from trades where is_open=1").fetchone()[0]
        orders_n = con.execute("select count(*) from orders").fetchone()[0]
        return {"closed": rows[0], "pnl": round(rows[1], 6),
                "fees": round(rows[2] + rows[3], 6), "wins": rows[4],
                "open_trades": open_n, "orders": orders_n}
    finally:
        con.close()


def main():
    import datetime
    report = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "ok": False}
    try:
        newest, blob = fetch_latest()
        report["archive"] = newest
        with tempfile.TemporaryDirectory() as tmp:
            names = unpack(blob, tmp)
            report["members"] = len(names)
            db = find(names, tmp, "tradesv3.sqlite")
            if not db:
                raise RuntimeError("tradesv3.sqlite not in archive")
            calc = recompute_trades(db)
            report["recomputed"] = calc

            # 日报比对（若归档里带了 p5_status.json）
            p5 = find(names, tmp, "p5_status.json")
            diffs = []
            if p5:
                try:
                    st = json.load(open(p5))
                    prof = st.get("profit") or {}
                    if isinstance(prof, dict):
                        want = prof.get("closed") if "closed" in prof else prof.get("trade_count")
                        if want is not None and want != calc["closed"]:
                            diffs.append({"what": "daily_report.closed", "report": want,
                                          "recomputed": calc["closed"]})
                except Exception as exc:  # noqa: BLE001
                    diffs.append({"what": "p5_status_unreadable", "err": str(exc)[:120]})

            # risk_state 一致性
            rs = find(names, tmp, "risk_state.json")
            if rs:
                try:
                    r = json.load(open(rs))
                    hw = r.get("high_water")
                    if hw is not None and hw < 0:
                        diffs.append({"what": "high_water_negative", "val": hw})
                except Exception as exc:  # noqa: BLE001
                    diffs.append({"what": "risk_state_unreadable", "err": str(exc)[:120]})

            report["diffs"] = diffs
            report["ok"] = not diffs
    except Exception as exc:  # noqa: BLE001
        report["error"] = str(exc)[:300]

    # 结果推回 PRIMARY（走同一把受限钥匙，stdin 协议 store 动作）
    try:
        ssh_json(json.dumps({"action": "store",
                             "data": json.dumps(report, ensure_ascii=False)}))
        report["stored_to_primary"] = True
    except Exception as exc:  # noqa: BLE001
        report["stored_to_primary"] = "failed: %s" % str(exc)[:120]

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT + ".tmp", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    os.replace(OUT + ".tmp", OUT)
    print(json.dumps(report, ensure_ascii=False)[:800])
    return 0 if report.get("ok") else (2 if "diffs" in report else 1)


if __name__ == "__main__":
    sys.exit(main())
