"""
その日に決算を出した銘柄が夜間PTSで大きく上がっていたらDiscordに通知する(平日の夜に数回実行)。

  1. 株探の「PTSナイトタイムセッション 株価上昇率ランキング」から+10%(既定)以上の銘柄を取る
  2. 銘柄ごとの株探ニュースで、当日付けの「決算」ニュースがある銘柄だけ残す
  3. 掲示板まとめ(Gemini優先)と株探ニュースの見出しを付けて投稿する
同じ銘柄は1晩に1回だけ通知する。
"""
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

JST = ZoneInfo("Asia/Tokyo")
THRESHOLD_PCT = float(os.environ.get("PTS_THRESHOLD_PCT") or "10")
STATE_FILE = "pts_notified.json"
RANKING_URL = ("https://kabutan.jp/warning/pts_night_price_increase"
               "?market=0&capitalization=-1&stc=&stm=0&page={page}")
NEWS_URL = "https://kabutan.jp/stock/news?code={code}"
MAX_PAGES = 5
MAX_HEADLINES = 4
CRAWL_DELAY_SEC = 3.0  # 株探のrobots.txtの指定
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "ja,en;q=0.9",
}
_last_access = 0.0


def get_soup(url):
    global _last_access
    error = ""
    for _ in range(3):
        wait = CRAWL_DELAY_SEC - (time.time() - _last_access)
        if wait > 0:
            time.sleep(wait)
        _last_access = time.time()
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
        except requests.RequestException as e:
            error = type(e).__name__
            continue
        if r.status_code == 200:
            r.encoding = "utf-8"
            return BeautifulSoup(r.text, "html.parser")
        error = f"HTTP {r.status_code}"
        if r.status_code in (401, 403, 404):
            break
    raise RuntimeError(f"株探を取得できません ({error}): {url}")


def _num(text):
    m = re.search(r"[-+]?[\d,]+(?:\.\d+)?", text)
    return float(m.group().replace(",", "")) if m else None


def parse_ranking(soup):
    """戻り値: (基準となる終値の日, [{code, name, close, price, pct, volume}])"""
    table = soup.select_one("table.stock_table")
    day = re.search(r"(\d{1,2})日終値", table.get_text(" ", strip=True)) if table else None
    if not day:
        raise RuntimeError("株探のPTSランキングを読み取れません(ページの形式変更の可能性)")
    rows = []
    for tr in table.select("tr"):
        a = tr.select_one('td a[href*="code="]')
        name = tr.select_one('th[scope="row"]')
        tds = [td.get_text(" ", strip=True) for td in tr.select("td")]
        if not a or not name or len(tds) < 9:
            continue
        # コード / 市場 / アイコン×2 / 終値 / PTS株価 / 差 / 率 / 出来高 ...
        pct = _num(tds[7])
        if pct is None:
            continue
        rows.append({"code": a.get_text(strip=True), "name": name.get_text(strip=True),
                     "close": tds[4], "price": tds[5], "change_pct": pct, "volume": tds[8]})
    return int(day.group(1)), rows


def fetch_jumpers(today):
    """今夜のPTSで閾値以上に上がっている銘柄。今日の終値が基準でなければ(休場日など)空。"""
    out = {}
    for page in range(1, MAX_PAGES + 1):
        day, rows = parse_ranking(get_soup(RANKING_URL.format(page=page)))
        if day != today.day:
            print(f"[pts] ランキングは{day}日終値基準(今日は{today.day}日)。今夜の分ではないので終了")
            return []
        for r in rows:
            if r["change_pct"] >= THRESHOLD_PCT:
                out.setdefault(r["code"], r)
        if not rows or rows[-1]["change_pct"] < THRESHOLD_PCT:
            break
    return list(out.values())


def parse_news(soup, today):
    """当日の株探ニュース [{time, category, title}]。新しい順。"""
    out = []
    for tr in soup.select("table.s_news_list tr"):
        t, ctg = tr.select_one("time[datetime]"), tr.select_one(".newslist_ctg")
        links = [a for a in tr.select("a") if a.get_text(strip=True)]
        if not t or not ctg or not links:
            continue
        when = datetime.fromisoformat(t["datetime"])
        if when.date() == today:
            out.append({"time": when, "category": ctg.get_text(strip=True),
                        "title": links[-1].get_text(strip=True)})
    return out


def pick_headlines(news):
    """決算ニュースを先頭に、関係の薄い定型記事(テク・開示PDF)を除いて並べる。"""
    earnings = [n for n in news if n["category"] == "決算"]
    others = [n for n in news if n["category"] not in ("決算", "開示", "テク")]
    return (earnings + others)[:MAX_HEADLINES]


def collect(today, skip):
    """通知対象の銘柄。skipは通知済み・ミュート中のコード。"""
    hits = []
    for s in fetch_jumpers(today):
        if s["code"] in skip:
            continue
        news = parse_news(get_soup(NEWS_URL.format(code=s["code"])), today)
        earnings = [n for n in news if n["category"] == "決算"]
        print(f"[pts] {s['code']} {s['name']} +{s['change_pct']}% 当日の決算ニュース {len(earnings)}件")
        if earnings:
            s["news"] = pick_headlines(news)
            s["disclosed"] = min(n["time"] for n in earnings)
            hits.append(s)
    return hits


def format_stock(s):
    lines = [
        f"**{s['code']} {s['name']}**  夜間PTS **+{s['change_pct']:.1f}%**  "
        f"({s['close']}円 → {s['price']}円・出来高{s['volume']}株)",
        f"🗣️ 掲示板まとめ: {s['bbs_summary']}",
        "📰 株探ニュース:",
    ]
    lines += [f"・{n['time']:%H:%M} {n['title']}" for n in s["news"]]
    return "\n".join(lines)


def main():
    import commands
    import main as surge
    import research
    import storage
    from discord_client import DiscordClient

    now = datetime.now(JST)
    today = now.date()
    dry_run = os.environ.get("DRY_RUN", "").lower() == "true"
    state = storage.load(STATE_FILE, {})
    notified = state.get("codes", []) if state.get("date") == today.isoformat() else []

    hits = collect(today, set(notified) | set(commands.load_active_mute_codes()))
    print(f"[pts] 通知対象 {len(hits)}件")
    if not hits:
        return

    close = datetime(today.year, today.month, today.day, 15, 30, tzinfo=JST)
    for s in hits:
        # 決算が場中なら発表時刻から、引け後なら15:30から後の投稿を集める
        s["bbs_posts"] = research.get_yahoo_bbs(s["code"], min(s["disclosed"], close))
        s["bbs_summary"] = None
    targets = [s for s in hits if s["bbs_posts"]]
    _, gemini_reason = surge.summarize_with_gemini(targets, close) if targets else (0, "")
    rest = [s for s in targets if not s["bbs_summary"]]
    claude_reason = surge.summarize_with_claude(rest, close)[2] if rest else ""
    reason = "・".join(r for r in (gemini_reason, claude_reason) if r)

    for s in hits:
        s["bbs_summary"] = s["bbs_summary"] or research.fallback_bbs_summary(s["bbs_posts"], reason)
    header = f"**🌙 決算銘柄の夜間PTS +{THRESHOLD_PCT:.0f}%以上 {len(hits)}件**（{now:%Y-%m-%d %H:%M} JST時点）"
    blocks = [format_stock(s) for s in hits]
    print("\n---\n".join([header, *blocks]))
    if not dry_run:
        client = DiscordClient(os.environ["DISCORD_BOT_TOKEN"])
        channel = os.environ.get("PTS_CHANNEL_ID") or os.environ["CHANNEL_ID"]
        if not client.send_report(channel, header, blocks, "", surge.report_buttons([s["code"] for s in hits])):
            raise SystemExit("Discordへの投稿に失敗しました(次回やり直します)")
        storage.save(STATE_FILE, {"date": today.isoformat(), "codes": sorted(set(notified) | {s["code"] for s in hits})})


if __name__ == "__main__":
    main()
