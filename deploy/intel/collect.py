#!/usr/bin/env python3
"""S0 语料摸底采集器（只统计，不建库、不打分、不接模型）。

抓取免注册新闻源，归一化后写入 <out>/YYYY-MM-DD.jsonl，并输出统计：
每源条数、语言分布、URL 去重、标题近似重复率、按日产量、失败源。

用法：collect.py [--out DIR]
退出码：0=至少一个源成功；1=全部失败。
"""
import argparse
import email.utils
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122 Safari/537.36")
TIMEOUT = 20

GNEWS = "https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={ceid}"

SOURCES = [
    ("gnews_en_crypto", "rss", GNEWS.format(q=urllib.parse.quote("bitcoin OR ethereum OR solana OR crypto"), hl="en-US", gl="US", ceid="US:en")),
    ("gnews_en_exchange", "rss", GNEWS.format(q=urllib.parse.quote("OKX OR Binance OR Coinbase"), hl="en-US", gl="US", ceid="US:en")),
    ("gnews_en_reg", "rss", GNEWS.format(q=urllib.parse.quote("crypto regulation SEC ETF"), hl="en-US", gl="US", ceid="US:en")),
    ("gnews_zh_crypto", "rss", GNEWS.format(q=urllib.parse.quote("比特币 OR 以太坊 OR 加密货币"), hl="zh-CN", gl="CN", ceid="CN:zh-Hans")),
    ("theblock", "rss", "https://www.theblock.co/rss.xml"),
    ("decrypt", "rss", "https://decrypt.co/feed"),
    ("coindesk", "rss", "https://feeds.feedburner.com/CoinDesk"),
    ("binance_ann", "binance", "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&catalogId=48&pageNo=1&pageSize=20"),
    # GDELT 已移除：实测 0 条通过相关性闸门、单次 20s、还常返回 429。收益为零。
    ("blockworks", "rss", "https://www.blockworks.co/rss"),
    ("thedefiant", "rss", "https://thedefiant.io/feed"),
]

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def strip_html(s):
    return WS_RE.sub(" ", TAG_RE.sub(" ", s or "")).strip()


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def parse_time(s):
    if not s:
        return ""
    s = s.strip()
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            continue
    return ""


def parse_rss(raw):
    out = []
    root = ET.fromstring(raw)
    for item in root.iter():
        tag = item.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        d = {}
        for ch in item:
            k = ch.tag.split("}")[-1]
            if k in ("title", "link", "pubDate", "published", "updated", "description", "summary"):
                d.setdefault(k, (ch.text or "").strip())
                if k == "link" and ch.get("href"):
                    d["link"] = ch.get("href")
            if k == "source":
                d["src"] = (ch.text or "").strip()
        title = d.get("title", "")
        src = d.get("src", "")
        if src and title.endswith(" - " + src):
            title = title[: -(len(src) + 3)]
        out.append({
            "title": title,
            "url": d.get("link", ""),
            "published_at": parse_time(d.get("pubDate") or d.get("published") or d.get("updated")),
            "summary": strip_html(d.get("description") or d.get("summary"))[:400],
            "outlet": src,
        })
    return out


def parse_binance(raw):
    j = json.loads(raw)
    out = []
    for cat in (j.get("data") or {}).get("catalogs") or []:
        for a in cat.get("articles") or []:
            out.append({
                "title": a.get("title", ""),
                "url": "https://www.binance.com/en/support/announcement/" + str(a.get("code", "")),
                "published_at": datetime.fromtimestamp((a.get("releaseDate") or 0) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "summary": "",
                "outlet": "Binance",
            })
    return out


def parse_okx(raw):
    j = json.loads(raw)
    out = []
    # 实际结构是 data[0].details（不是 data 本身），旧解析器一直取空
    details = []
    for blk in (j.get("data") or []):
        details.extend(blk.get("details") or [])
    for a in details:
        out.append({
            "title": a.get("title", ""),
            "url": a.get("url", ""),
            "published_at": datetime.fromtimestamp(int(a.get("pTime") or 0) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "summary": "",
            "outlet": "OKX",
        })
    return out


def parse_gdelt(raw):
    j = json.loads(raw)
    out = []
    for a in j.get("articles") or []:
        out.append({
            "title": a.get("title", ""),
            "url": a.get("url", ""),
            "published_at": parse_time(a.get("seendate", "")),
            "summary": "",
            "outlet": a.get("domain", ""),
        })
    return out


PARSERS = {"rss": parse_rss, "binance": parse_binance, "okx": parse_okx, "gdelt": parse_gdelt}


def norm_url(u):
    try:
        p = urllib.parse.urlsplit(u)
        q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
             if not k.lower().startswith(("utm_", "ref", "spm", "from"))]
        return urllib.parse.urlunsplit((p.scheme, p.netloc.lower(), p.path.rstrip("/"),
                                        urllib.parse.urlencode(q), ""))
    except Exception:
        return u


def cjk_ratio(s):
    if not s:
        return 0.0
    cjk = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
    letters = sum(1 for c in s if c.isalpha())
    return cjk / letters if letters else 0.0


def simhash(text):
    grams = [text[i:i + 3] for i in range(max(0, len(text) - 2))]
    if not grams:
        return 0
    v = [0] * 64
    for g in grams:
        h = int(hashlib.md5(g.encode()).hexdigest()[:16], 16)
        for i in range(64):
            v[i] += 1 if (h >> i) & 1 else -1
    out = 0
    for i in range(64):
        if v[i] > 0:
            out |= (1 << i)
    return out


def norm_title(t):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (t or "").lower())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/data/intel/corpus")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    items, status = [], {}

    for name, kind, url in SOURCES:
        t0 = time.time()
        try:
            raw = fetch(url)
            parsed = PARSERS[kind](raw)
            for it in parsed:
                it["src"] = name
                it["fetched_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            items.extend(parsed)
            status[name] = {"ok": True, "n": len(parsed), "ms": int((time.time() - t0) * 1000)}
        except urllib.error.HTTPError as e:
            status[name] = {"ok": False, "http": e.code, "ms": int((time.time() - t0) * 1000)}
        except Exception as e:
            status[name] = {"ok": False, "err": "%s: %s" % (type(e).__name__, str(e)[:120]),
                            "ms": int((time.time() - t0) * 1000)}
        if kind == "gdelt":
            time.sleep(3)

    for it in items:
        txt = (it.get("title") or "") + " " + (it.get("summary") or "")
        it["lang"] = "zh" if cjk_ratio(txt) >= 0.3 else ("en" if txt.strip() else "unknown")
        it["url_norm"] = norm_url(it.get("url", ""))
        it["sh"] = simhash(norm_title(it.get("title") or ""))

    seen, uniq = set(), []
    for it in items:
        k = it["url_norm"] or it["title"]
        if k in seen:
            continue
        seen.add(k)
        uniq.append(it)

    dup_pairs = 0
    for i in range(len(uniq)):
        for j in range(i + 1, min(i + 60, len(uniq))):
            if bin(uniq[i]["sh"] ^ uniq[j]["sh"]).count("1") <= 3:
                dup_pairs += 1

    by_src, by_lang, by_day = {}, {}, {}
    for it in uniq:
        by_src[it["src"]] = by_src.get(it["src"], 0) + 1
        by_lang[it["lang"]] = by_lang.get(it["lang"], 0) + 1
        d = (it.get("published_at") or "")[:10] or "unknown"
        by_day[d] = by_day.get(d, 0) + 1

    import os
    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, day + ".jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for it in uniq:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")

    stats = {
        "day": day,
        "fetched": len(items),
        "unique_url": len(uniq),
        "url_dup": len(items) - len(uniq),
        "title_near_dup_pairs": dup_pairs,
        "by_source": by_src,
        "by_lang": by_lang,
        "by_published_day": dict(sorted(by_day.items())),
        "sources": status,
        "file": path,
    }
    print(json.dumps(stats, ensure_ascii=False, indent=1))
    ok = sum(1 for v in status.values() if v.get("ok"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
