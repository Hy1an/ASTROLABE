#!/usr/bin/env python3
"""S1 v2：bge-m3 去重/聚类 + 实体/类型标注 + 按重要性截断的摘要集。

L1 去重  cosine>=0.90 且无模板冲突 → 塌缩到代表（tier 优先，其次最早）
L2 聚类  cosine>=0.83 且无模板冲突 → 不塌缩，保留全部成员
L3 摘要  (实体, UTC 日) 分桶 → 桶内按重要性取前 3 → 全局取前 N（默认 40）

重要性只用于排版排序，不产生任何被策略代码消费的信号。
"""
import argparse
import hashlib
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone

# 必须在 transformers / huggingface_hub 首次导入之前设置：这些库在 import 时就把
# HF_HUB_OFFLINE 读进模块常量，之后再 setdefault 不生效（2026-11-16/17 因此挂死 15 分钟）。
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ.setdefault("HF_HOME", "/data/intel/hf")

import numpy as np

BGE_REV = "5617a9f61b028005a4858fdac845db406aefb181"
# 本地快照优先：不依赖 HF 缓存目录布局，也彻底断掉联网探测
BGE_LOCAL = "/data/intel/hf/bge-m3-snap"
MAX_AGE_H = 48
# 交易所公告低频（上币/下架每月几次），48h 会漏掉仍在生效期内的下架公告
ANN_AGE_H = 168
HIST = "/data/intel/state/history.npz"
REPEAT_THR = 0.90      # 与历史事件余弦 >= 0.90 视为同一件事重现
FOLLOW_THR = 0.82      # 0.82~0.90 视为同一事件的后续进展
HIST_KEEP_DAYS = 30    # 历史保留 30 天，超期淘汰
DEDUP_THR = 0.90
CLUSTER_THR = 0.82
PER_BUCKET = 3
GLOBAL_CAP = 40

AUTO = [re.compile(r"\bprice on .{0,40}at \d{1,2}(am|pm)?\b", re.I),
        re.compile(r"crypto prediction market", re.I),
        # 交易所自动行情页："X Price, Y Price, Live Charts, and Marketcap - Coinbase Singapore"
        # 这类页面每小时换标题、内容只是报价，进了摘要会挤掉真新闻（实测一天 6 条）
        re.compile(r"live charts,?\s*(and\s*)?market\s?cap", re.I),
        re.compile(r"\bprice,\s*[A-Z0-9]{2,12}\s+price\b", re.I)]
NOISE = re.compile(r"(fruit fly|play doom|horoscope|lottery|celebrity|water heater|gadget|recipe|"
                   r"crossword|weather forecast)", re.I)
# 相关性闸门：不含任何加密语汇的条目直接丢弃（挡掉体育比分、AI 公司 IPO 等）
# 交易所品牌名必须进闸门：公告标题常常只写 "Binance Futures Will Launch ..."，
# 不含任何币种词，旧闸门会把全部交易所公告挡掉（实测 binance_ann 20 条全灭）。
CRYPTO_GATE = re.compile(r"(binance|okx|coinbase|bybit|kraken|kucoin|upbit|bithumb|gate\.io|"
                         r"crypto|bitcoin|btc|ethereum|\beth\b|solana|\bsol\b|xrp|ripple|dogecoin|\bdoge\b|"
                         r"\bbnb\b|okb|cardano|chainlink|uniswap|near protocol|arbitrum|bitcoin cash|"
                         r"ethena|filecoin|hyperliquid|ondo finance|pepe coin|stacks|\bsui\b|\btrx\b|"
                         r"worldcoin|zcash|official trump|\$trump|\$hype|\$ena|\$wld|\$stx|"
                         r"blockchain|defi|stablecoin|altcoin|web3|\bnft\b|hyperliquid|"
                         r"perps?\b|onchain|on-chain|hashrate|miner|交易所|加密|区块链|比特币|以太坊|币安|欧易|稳定币|代币)",
                         re.I)

TEMPLATES = [r"binance futures will launch", r"usd[Ⓢ$]?-margined", r"perpetual", r"\bperps?\b",
             r"will launch", r"will list", r"adds? support for", r"announcement", r"\bnotice\b"]

ENT = [("BTC", ["bitcoin", "btc", "比特币"]), ("ETH", ["ethereum", "ether", "eth", "以太坊", "以太"]),
       ("SOL", ["solana", "sol"]), ("XRP", ["xrp", "ripple", "瑞波"]),
       ("DOGE", ["dogecoin", "doge", "狗狗币"]), ("BNB", ["bnb", "binance coin", "币安币"]),
       ("OKB", ["okb"]),
       # 策略白名单其余 18 币种（v4.6 全量 25 对）：使用全称 + case:大写精确边界/带币种前缀防普通英文误命中
       ("LINK", ["chainlink", "case:LINK", "$link", "link/usdt"]),
       ("NEAR", ["near protocol", "nearprotocol", "case:NEAR", "$near", "near/usdt"]),
       ("UNI", ["uniswap", "case:UNI", "$uni", "uni/usdt"]),
       ("ADA", ["cardano", "case:ADA", "$ada", "ada/usdt"]),
       ("ARB", ["arbitrum", "case:ARB", "$arb", "arb/usdt"]),
       ("BCH", ["bitcoin cash", "case:BCH", "$bch", "bch/usdt"]),
       ("ENA", ["ethena", "case:ENA", "$ena", "ena/usdt"]),
       ("FIL", ["filecoin", "case:FIL", "$fil", "fil/usdt"]),
       ("GRAM", ["gram token", "ton gram", "$gram", "gram/usdt"]),
       ("HYPE", ["hyperliquid", "case:HYPE", "$hype", "hype/usdt"]),
       ("ONDO", ["ondo finance", "case:ONDO", "$ondo", "ondo/usdt"]),
       ("PEPE", ["pepe coin", "pepecoin", "case:PEPE", "$pepe", "pepe/usdt"]),
       ("STX", ["stacks", "case:STX", "$stx", "stx/usdt"]),
       ("SUI", ["sui network", "sui blockchain", "case:SUI", "$sui", "sui/usdt"]),
       ("TRUMP", ["official trump", "trump coin", "trump token", "$trump", "trump/usdt"]),
       ("TRX", ["tron", "case:TRX", "$trx", "trx/usdt"]),
       ("WLD", ["worldcoin", "case:WLD", "$wld", "wld/usdt"]),
       ("ZEC", ["zcash", "case:ZEC", "$zec", "zec/usdt"]),
       ("MACRO", ["cpi", "fomc", "federal reserve", "fed", "inflation", "美联储", "通胀", "加息", "降息", "利率"]),
       ("ETF", ["etf", "现货etf"]),
       ("REG", ["sec", "cftc", "regulat", "监管", "合规", "法案"]),
       ("EXCH", ["binance", "okx", "coinbase", "kraken", "币安", "欧易", "交易所"])]

TYPES = [
    ("security", ["hack", "exploit", "breach", "stolen", "theft", "vulnerab", "phishing", "scam",
                  "fraud", "漏洞", "被盗", "攻击", "quantum", "bug", "flaw", "disclose", "drain"]),
    ("regulatory", ["sec", "cftc", "lawsuit", "regulat", "court", "judge", "settlement", "监管",
                    "起诉", "法案", "central bank", "央行", "watchdog", "policy", "bill", "act",
                    "taxpayer", "clears", "approval", "license"]),
    ("macro", ["cpi", "fomc", "inflation", "fed", "美联储", "通胀", "加息", "降息", "gdp", "tariff",
               "treasury", "jobs report", "unemployment"]),
    ("corporate", ["earnings", "revenue", "eps", "shares", "ipo", "valuation", "acquire", "merger",
                   "sale of", "custody", "partnership", "layoff", "resign", "step down", "ceo",
                   "cfo", "财报", "营收", "收购", "出售", "托管", "上市", "index"]),
    ("exchange", ["binance", "okx", "coinbase", "kraken", "币安", "欧易", "listing", "delist",
                  "上线", "下架", "公告", "交易对", "futures"]),
    ("onchain", ["whale", "巨鲸", "inflow", "outflow", "流入", "流出", "miner", "矿工", "hashrate",
                 "on-chain", "onchain", "staking", "链上", "moved"]),
    ("project", ["mainnet", "upgrade", "airdrop", "空投", "unlock", "解锁", "token", "代币",
                 "fork", "分叉", "defi", "app layer", "ecosystem"]),
    ("commentary", ["analysis", "prediction", "opinion", "forecast", "outlook", "分析", "观点",
                    "预测", "how low", "what will", "worth in", "what's next", "good for",
                    "should you", "buy, sell or hold", "here's why", "recast", "how to", "faces"]),
]

TYPE_W = {"security": 2.0, "regulatory": 2.0, "macro": 1.8, "exchange": 1.2, "corporate": 1.2,
          "onchain": 1.2, "project": 1.0, "commentary": 0.4, "other": 0.3}
TIER_SCORE = {"T1": 2.0, "T2": 1.0, "T3": 0.0}
TIER_RANK = {"T1": 0, "T2": 1, "T3": 2}
T1 = {"Binance", "OKX", "Coinbase", "Reuters", "CoinDesk", "coindesk", "The Block", "theblock",
      "Decrypt", "decrypt", "Bloomberg", "WSJ", "Financial Times"}
T2 = {"Yahoo Finance", "TradingView", "Moomoo", "ChainCatcher", "证券之星", "PANews",
      "The New York Times", "WIRED", "Forbes", "CNBC"}


def kw_hit(text, kws):
    low = text.lower()
    for k in kws:
        if k.startswith("case:"):
            sym = k[5:]
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(sym) + r"(?![A-Za-z0-9])", text):
                return True
        elif re.fullmatch(r"[a-z0-9 ,'\-]+", k):
            if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", low):
                return True
        elif k in low:
            return True
    return False


def tier_of(outlet):
    return "T1" if outlet in T1 else ("T2" if outlet in T2 else "T3")


def parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def residual(t):
    s = (t or "").lower()
    for p in TEMPLATES:
        s = re.sub(p, " ", s)
    return set(re.findall(r"[0-9a-z\u4e00-\u9fff]{3,}", s))


def load_hist():
    """历史事件指纹：embedding + 元信息。用于判定"新增 / 后续 / 重现"。"""
    if not os.path.exists(HIST):
        return None, []
    try:
        d = np.load(HIST, allow_pickle=True)
        return d["emb"], json.loads(str(d["meta"]))
    except Exception as e:
        print("history unreadable, treating all as new:", e, flush=True)
        return None, []


def save_hist(emb, meta):
    os.makedirs(os.path.dirname(HIST), exist_ok=True)
    np.savez_compressed(HIST, emb=emb, meta=json.dumps(meta, ensure_ascii=False))


def is_cjk(s):
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))


def guard_block(t1, t2):
    # 跨语言标题没有可比词法，守卫只在同语言内生效，否则会挡掉 m3 的跨语言合并
    if is_cjk(t1) != is_cjk(t2):
        return False
    r1, r2 = residual(t1), residual(t2)
    if not r1 or not r2:
        return False
    return len(r1 & r2) / len(r1 | r2) < 0.15


def embed(titles, cache):
    """逐条缓存：只有新增标题才真正过编码器。

    旧版按"整个标题集的 md5"缓存，标题集一变（每天必然变）就全部重算 37s。
    现在按标题逐条存 state/emb_cache.npz，日增量只有 ~10-20 条新标题，
    编码时间从 37s 降到 ~2s。键用标题 sha1（标题即内容，够用）。
    """
    keys = [hashlib.sha1(t.encode()).hexdigest() for t in titles]
    cache_path = os.path.join(cache, "emb_cache.npz")
    store = {}
    if os.path.exists(cache_path):
        try:
            with np.load(cache_path) as z:
                store = {k: z[k] for k in z.files}
        except Exception as e:
            print("emb cache unreadable, rebuilding:", e, flush=True)
    missing = [i for i, k in enumerate(keys) if k not in store]
    if missing:
        # 锁定 revision 并禁用 safetensors：否则 transformers 会为探测 safetensors 再拉一份 2.1GB 的
        # 单文件快照（9a0624b…），与已有的 pytorch_model.bin 重复占盘。
        from sentence_transformers import SentenceTransformer
        if os.path.isdir(BGE_LOCAL):
            m = SentenceTransformer(BGE_LOCAL, device="cpu",
                                    model_kwargs={"use_safetensors": False})
        else:
            m = SentenceTransformer("BAAI/bge-m3", revision=BGE_REV, device="cpu",
                                    model_kwargs={"use_safetensors": False})
        e = m.encode([titles[i] for i in missing], batch_size=16,
                     normalize_embeddings=True, show_progress_bar=False)
        for j, i in enumerate(missing):
            store[keys[i]] = e[j]
        os.makedirs(cache, exist_ok=True)
        np.savez_compressed(cache_path, **store)
    return np.vstack([store[k] for k in keys])


class UF:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra

    def groups(self):
        g = {}
        for i in range(len(self.p)):
            g.setdefault(self.find(i), []).append(i)
        return list(g.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default="/data/intel/corpus/2026-11-12.jsonl")
    ap.add_argument("--out", default="/data/intel/events")
    ap.add_argument("--cache", default="/data/intel/exp")
    ap.add_argument("--cap", type=int, default=GLOBAL_CAP)
    ap.add_argument("--cluster-thr", type=float, default=CLUSTER_THR)
    # 产物日期：默认今天，但补跑历史语料时必须显式指定，否则会用旧语料覆盖今天的 digest
    ap.add_argument("--day", default=None)
    args = ap.parse_args()

    rows = [json.loads(l) for l in open(args.corpus, encoding="utf-8")]
    now = datetime.now(timezone.utc)
    items, st = [], {"raw": len(rows)}
    for r in rows:
        ts = parse_ts(r.get("published_at") or "")
        lim = ANN_AGE_H if (r.get("src") or "").endswith("_ann") else MAX_AGE_H
        if ts is not None and (now - ts).total_seconds() / 3600 > lim:
            continue
        t = r.get("title") or ""
        if any(p.search(t) for p in AUTO) or NOISE.search(t) or len(t) < 12 or not CRYPTO_GATE.search(t):
            continue
        r["ts"] = ts
        r["outlet"] = r.get("outlet") or r.get("src")
        r["tier"] = tier_of(r["outlet"])
        items.append(r)
    st["after_filter"] = len(items)

    emb = embed([i["title"] for i in items], args.cache)
    sim = emb @ emb.T
    n = len(items)

    uf1 = UF(n)
    for i in range(n):
        for j in range(i + 1, n):
            if sim[i][j] >= DEDUP_THR and not guard_block(items[i]["title"], items[j]["title"]):
                uf1.union(i, j)
    reps = []
    for g in uf1.groups():
        g.sort(key=lambda k: (TIER_RANK[items[k]["tier"]],
                              items[k]["ts"] or datetime.max.replace(tzinfo=timezone.utc)))
        reps.append(g)
    st["dedup_groups"] = len(reps)
    st["collapsed"] = n - len(reps)

    m = len(reps)
    uf2 = UF(m)
    for a in range(m):
        for b in range(a + 1, m):
            ia, ib = reps[a][0], reps[b][0]
            if sim[ia][ib] >= args.cluster_thr and not guard_block(items[ia]["title"], items[ib]["title"]):
                uf2.union(a, b)
    clusters = uf2.groups()
    st["clusters"] = len(clusters)

# novelty：与历史指纹比对，判定 新增 / 后续 / 重现
    # 历史只记录"进入过日报"的事件——读者没见过的，对读者就是新的
    hist_emb, hist_meta = load_hist()
    today = now.strftime("%Y-%m-%d")
    novelty_of, matched_of = {}, {}
    for ci, cg in enumerate(clusters):
        v = emb[reps[cg[0]][0]]
        nov, matched = "new", -1
        if hist_emb is not None and len(hist_emb):
            s = hist_emb @ v
            j = int(s.argmax())
            if s[j] >= REPEAT_THR:
                nov, matched = "repeat", j
                # 幂等：同一天重跑时，当天首次见到的事件仍算"新增"，
                # 否则跑第二遍就会把今天的新事件全标成"重现"。
                if hist_meta[j].get("first_seen") == today:
                    nov = "new"
            elif s[j] >= FOLLOW_THR:
                nov, matched = "followup", j
        novelty_of[ci] = nov
        matched_of[ci] = matched

    events = []
    for ci, cg in enumerate(clusters):
        members = [items[k] for gi in cg for k in reps[gi]]
        head = items[reps[cg[0]][0]]
        ent = next((e for e, kws in ENT if kw_hit(head["title"], kws)), "OTHER")
        typ = next((t for t, kws in TYPES if kw_hit(head["title"], kws)), "other")
        tiers = sorted({mm["tier"] for mm in members})
        events.append({
            "event_id": "ev_%s_%03d" % (now.strftime("%Y%m%d"), ci),
            "title": head["title"], "entity": ent, "event_type": typ,
            "lang": head["lang"], "tier": tiers[0], "published_at": head.get("published_at"),
            "ts": head["ts"], "outlets": sorted({mm["outlet"] for mm in members}),
            "member_count": len(members), "novelty": novelty_of[ci], "_ci": ci,
            "members": [{"title": mm["title"], "outlet": mm["outlet"], "url": mm.get("url"),
                         "published_at": mm.get("published_at")} for mm in members],
        })
    st["by_entity"], st["by_type"] = {}, {}
    for e in events:
        st["by_entity"][e["entity"]] = st["by_entity"].get(e["entity"], 0) + 1
        st["by_type"][e["event_type"]] = st["by_type"].get(e["event_type"], 0) + 1

    # L3：分桶 + 重要性截断（重要性仅用于排序）
    # novelty 只做标签，不参与排序：否则同一份语料重跑会得到不同的摘要集，
    # 且"排序即议程设置"——不该让"新"这个属性悄悄改变读者看到什么。
    # 时间衰减同理只作用于"旧闻沉底"：半衰期 24h，47h 前的旧闻 -1.5 而 2h 前的 +1.4。
    # 注意：加入后重要性依赖运行时刻，日报 = f(语料, 运行时间)；运行时间固定 09:05 CST，
    # 当天重跑排序会有微小差异——这是有意为之，"日报"本来就含"今天"这个语义。
    for e in events:
        age_h = 48.0
        if e.get("ts") is not None:
            age_h = max(0.0, (now - e["ts"]).total_seconds() / 3600)
        fresh = 1.5 * (0.5 ** (age_h / 24.0))
        e["importance"] = round(2.0 * math.log1p(e["member_count"]) + TIER_SCORE[e["tier"]]
                                + TYPE_W[e["event_type"]] + fresh, 3)
    buckets = {}
    for e in events:
        day = (e["published_at"] or "")[:10]
        buckets.setdefault((e["entity"], day), []).append(e)
    kept = []
    for k, es in buckets.items():
        es.sort(key=lambda x: -x["importance"])
        kept.extend(es[:PER_BUCKET])
    kept.sort(key=lambda x: -x["importance"])
    digest = kept[:args.cap]
    # 只把进入日报的事件写入历史；未入选的明天仍算"新"
    new_rows = []
    for e in digest:
        ci = e["_ci"]
        j = matched_of[ci]
        if j >= 0:
            hist_meta[j]["last_seen"] = today
            hist_meta[j]["seen"] = int(hist_meta[j].get("seen", 1)) + 1
        else:
            hist_meta.append({"title": e["title"], "first_seen": today,
                              "last_seen": today, "seen": 1})
            new_rows.append(emb[reps[clusters[ci][0]][0]])
    if new_rows:
        add = np.vstack(new_rows).astype("float32")
        hist_emb = add if hist_emb is None else np.vstack([hist_emb, add])
    if hist_emb is not None and len(hist_meta):
        cutoff = (now - timedelta(days=HIST_KEEP_DAYS)).strftime("%Y-%m-%d")
        keep = [i for i, m in enumerate(hist_meta) if m.get("last_seen", "") >= cutoff]
        if len(keep) != len(hist_meta):
            hist_emb = hist_emb[keep]
            hist_meta = [hist_meta[i] for i in keep]
        save_hist(hist_emb, hist_meta)
    st["novelty"] = {k: sum(1 for e in digest if e["novelty"] == k)
                     for k in ("new", "followup", "repeat")}

    st["buckets"] = len(buckets)
    st["digest"] = len(digest)
    st["digest_by_type"] = {}
    for e in digest:
        st["digest_by_type"][e["event_type"]] = st["digest_by_type"].get(e["event_type"], 0) + 1

    os.makedirs(args.out, exist_ok=True)
    day = args.day or now.strftime("%Y-%m-%d")
    with open(os.path.join(args.out, "events-%s.jsonl" % day), "w", encoding="utf-8") as f:
        for e in events:
            e.pop("ts", None)
            e.pop("_ci", None)
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    with open(os.path.join(args.out, "digest-%s.jsonl" % day), "w", encoding="utf-8") as f:
        for i, e in enumerate(digest):
            f.write(json.dumps({"rank": i + 1, "event_id": e["event_id"], "title": e["title"],
                                "entity": e["entity"], "event_type": e["event_type"],
                                "tier": e["tier"], "member_count": e["member_count"],
                                "novelty": e["novelty"],
                                "outlets": e["outlets"], "published_at": e["published_at"],
                                "importance": e["importance"],
                                # 原文链接：日报要能追溯到具体报道，否则无法核对
                                "url": next((m.get("url") for m in e["members"] if m.get("url")), None),
                                "links": [{"outlet": m["outlet"], "url": m.get("url")}
                                          for m in e["members"][:3] if m.get("url")]},
                               ensure_ascii=False) + "\n")
    json.dump(st, open(os.path.join(args.out, "stats-%s.json" % day), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(st, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
