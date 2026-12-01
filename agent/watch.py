"""爬蟲技師－盯盤模式：美股時段每 5 分鐘，盯「黃仁勳／輝達」新聞和美股行情。

用法：
  python -m agent.watch          抓一次，更新 docs/data/watch.json，有重大消息才發 Telegram
  python -m agent.watch --test   不上網，測試「重大消息」判斷

會發 Telegram 的情況（避免每 5 分鐘洗版）：
  1. 新出現的黃仁勳／輝達新聞，標題有 KEY_WORDS 裡的關鍵字（聽證、調查、出口管制…）
  2. 輝達、費半、台積電 ADR、那斯達克期貨的漲跌幅，每跨過一個「級距」（見 STEPS）
完全不呼叫 AI，不花錢。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from agent.news import classify, fetch_google, is_noise, norm

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "data" / "watch.json"
TPE = ZoneInfo("Asia/Taipei")
KEEP = 80  # 最多保留幾則新聞


def gnews(q: str, lang: str = "zh") -> str:
    if lang == "en":
        return f"https://news.google.com/rss/search?q={quote(q)}+when:1h&hl=en-US&gl=US&ceid=US:en"
    return f"https://news.google.com/rss/search?q={quote(q)}+when:1h&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"


SOURCES = [
    ("黃仁勳", gnews("黃仁勳 OR 輝達")),
    ("黃仁勳", gnews("Jensen Huang OR Nvidia", "en")),
    ("美股", gnews("美股 OR 道瓊 OR 那斯達克 OR 費半")),
]

# 標題出現這些字，算「重大消息」，會發 Telegram
KEY_WORDS = ["聽證", "國會", "調查", "辭職", "下台", "出口管制", "禁令", "制裁", "財報", "GTC", "暫停", "起訴",
             "hearing", "Congress", "probe", "investigation", "resign", "export", "ban", "earnings", "subpoena"]

# 行情：代號、名稱、每跨過幾 % 通知一次
QUOTES = [
    ("NVDA", "輝達", 2.0),
    ("TSM", "台積電ADR", 2.0),
    ("^SOX", "費城半導體", 2.0),
    ("NQ=F", "那斯達克期貨", 1.0),
    ("^GSPC", "標普500", 1.0),
    ("^DJI", "道瓊", 1.0),
]


def is_key(title: str) -> bool:
    t = title.lower()
    return any(k.lower() in t for k in KEY_WORDS)


def fetch_quotes() -> dict:
    import yfinance as yf

    out = {}
    for sym, name, _ in QUOTES:
        try:
            fi = yf.Ticker(sym).fast_info
            last, prev = float(fi["last_price"]), float(fi["previous_close"])
            out[sym] = {"name": name, "price": round(last, 2), "chg_pct": round((last / prev - 1) * 100, 2)}
            print(f"  ✓ {name} {last:.2f}（{out[sym]['chg_pct']:+.2f}%）")
        except Exception as e:
            print(f"  ✗ {name} 抓不到：{e}")
    return out


def bucket(chg: float, step: float) -> int:
    """把漲跌幅換成級距：例如 step=2 時，+2.3% → 1、-4.1% → -2、+1.5% → 0"""
    return int(chg / step)


def main() -> str:
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
    except Exception:
        old = {}
    now_tpe = datetime.now(TPE)
    today = now_tpe.strftime("%Y-%m-%d")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)

    # ---- 新聞 ----
    print("== 新聞 ==")
    seen = {norm(n["title"]): n for n in old.get("items", [])
            if datetime.fromisoformat(n["time"]) >= cutoff}
    new_items = []
    for topic, url in SOURCES:
        try:
            got = fetch_google(url)
            print(f"  ✓ {topic} 抓到 {len(got)} 則")
        except Exception as e:
            print(f"  ✗ {topic} 失敗：{e}")
            continue
        for it in got:
            k = norm(it["title"])
            if not k or k in seen or it["time"] < cutoff or is_noise(it["title"]):
                continue
            rec = {**it, "time": it["time"].isoformat(), "topic": topic, **classify(it["title"]),
                   "key": is_key(it["title"])}
            seen[k] = rec
            new_items.append(rec)
    items = sorted(seen.values(), key=lambda n: n["time"], reverse=True)[:KEEP]

    # ---- 行情 ----
    print("== 行情 ==")
    quotes = fetch_quotes()

    # ---- 要不要通知 ----
    first_run = not old  # 第一次跑不發舊新聞，避免一次洗一堆
    alerts = []
    key_news = [n for n in new_items if n["key"]]
    if key_news and not first_run:
        for n in key_news[:5]:
            alerts.append(f"📰 [{n['topic']}] {n['title']}（{n['source']}）")
    last = old.get("buckets", {}) if old.get("bucket_day") == today else {}
    buckets = {}
    for sym, name, step in QUOTES:
        q = quotes.get(sym)
        if not q:
            if sym in last:
                buckets[sym] = last[sym]
            continue
        b = bucket(q["chg_pct"], step)
        buckets[sym] = b
        if b != last.get(sym, 0) and abs(b) >= abs(last.get(sym, 0)) and b != 0:
            arrow = "🔺" if q["chg_pct"] > 0 else "🔻"
            alerts.append(f"{arrow} {name} {q['chg_pct']:+.2f}%（{q['price']}）")

    if alerts:
        from agent import notify
        notify.telegram("🛰️ 盯盤快訊 " + now_tpe.strftime("%m/%d %H:%M") + "\n" + "\n".join(alerts))

    data = {"updated": now_tpe.strftime("%Y-%m-%d %H:%M"), "quotes": quotes, "items": items,
            "bucket_day": today, "buckets": buckets}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    nv = quotes.get("NVDA")
    summary = (f"盯盤：新增 {len(new_items)} 則（重大 {len(key_news)}）"
               + (f"，輝達 {nv['chg_pct']:+.2f}%" if nv else "")
               + (f"，已發 {len(alerts)} 則快訊" if alerts else ""))
    print(summary)
    return summary


if __name__ == "__main__":
    if "--test" in sys.argv:
        for t in ["黃仁勳出席國會聽證 輝達股價震盪", "輝達 GTC 華府登場", "輝達股價小漲", "Jensen Huang faces Congress hearing"]:
            print(is_key(t), t)
        for c, s in [(2.3, 2), (-4.1, 2), (1.5, 2), (-0.9, 1)]:
            print(c, s, bucket(c, s))
    else:
        main()
