"""
みんかぶ(minkabu.jp)から、値上がり率ランキングと銘柄ごとのニュース見出しを取る。
  - 値上がり率ランキング: Yahoo!ファイナンスが落ちているときの予備
  - 銘柄ニュース: 株探配信の見出しが載るので、株探のランキング記事に短評が無い銘柄の補完に使う
"""
import re
import time
from datetime import date, datetime

import requests
from bs4 import BeautifulSoup

from yahoo_stocks import HEADERS

BASE_URL = "https://minkabu.jp"
INTERVAL_SEC = 1.0
MAX_FAILS = 3  # 続けてこの回数失敗したら、その実行ではもうアクセスしない
_last_at = 0.0
_fails = 0

# 銘柄固有の材料ではない、市況・一覧・定型の記事
_GENERIC_RE = re.compile(
    r"ランキング|大引け|前引け|前場|後場|寄り付き|\[PTS\]|ダイジェスト|指数|イベント|発表予定|注目すべき"
    r"|インパクト銘柄|ストップ高／|本日の【|決算短信|説明資料|説明会|報告書|関連株|個人投資家の予想|買われた株|動画公開|など$"
)


def _get(url):
    """1秒以上の間隔を空けて取得する(サーバーエラー・通信エラーだけ1回やり直す)。失敗ならNone。"""
    global _last_at, _fails
    if _fails >= MAX_FAILS:
        return None
    for attempt in range(2):
        time.sleep(max(0.0, INTERVAL_SEC * (1 + 4 * attempt) - (time.time() - _last_at)))
        _last_at = time.time()
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
        except requests.RequestException as e:
            print(f"[minkabu] ERROR {url}: {type(e).__name__}")
            continue
        if r.status_code == 200:
            _fails = 0
            r.encoding = "utf-8"
            return BeautifulSoup(r.text, "html.parser")
        print(f"[minkabu] ERROR {url}: HTTP {r.status_code}")
        if r.status_code < 500:
            break
    _fails += 1
    return None


def get_surge_list(threshold_pct=10.0, max_pages=25):
    """値上がり率がthreshold_pct以上の銘柄。形式は yahoo_stocks.get_surge_list と同じ。取れなければNone。"""
    out = []
    for page in range(1, max_pages + 1):
        soup = _get(f"{BASE_URL}/financial_item_ranking/rise" + (f"?page={page}" if page > 1 else ""))
        if soup is None:
            return None
        found = 0
        for tr in soup.select("table tr"):
            cells = tr.find_all("td")
            link = tr.select_one('a[href^="/stock/"]')
            pct = re.search(r"([+-][\d,.]+)%", cells[1].get_text()) if len(cells) >= 3 else None
            price = re.search(r"[\d,]+(?:\.\d+)?", cells[2].get_text()) if len(cells) >= 3 else None
            if not link or not pct or not price:
                continue
            found += 1
            value = float(pct.group(1).replace(",", ""))
            if value < threshold_pct:
                return out
            name = link.select_one("div.font-bold")
            out.append({
                "code": link["href"].split("/")[2],
                "name": name.get_text(strip=True) if name else "",
                "market": "",
                "price": re.sub(r"\.0$", "", price.group()),
                "change_pct": value,
            })
        if not found:
            print(f"[minkabu] ERROR ranking page={page}: 0 rows (layout changed?)")
            return None
    return out


def _parse_time(text, today: date):
    """「今日 15:48」「12/28 17:33」を (月, 日, 時刻) にする。"""
    m = re.search(r"今日\s*(\d{1,2}:\d{2})", text)
    if m:
        return today.month, today.day, m.group(1)
    m = re.search(r"(\d{1,2})/(\d{1,2})\s+(\d{1,2}:\d{2})", text)
    return (int(m.group(1)), int(m.group(2)), m.group(3)) if m else None


def get_stock_news(code, since: datetime):
    """since以降の、その銘柄に固有のニュース見出し(新しい順)。取得できなければNone。"""
    soup = _get(f"{BASE_URL}/stock/{code}/news")
    if soup is None:
        return None
    out = []
    today = datetime.now(since.tzinfo)
    for li in soup.select("li"):
        link = li.select_one(".title_box a")
        when = _parse_time(li.get_text(" ", strip=True), today.date()) if link else None
        if not when:
            continue
        month, day, clock = when
        year = today.year - (1 if month > today.month else 0)
        hour, minute = map(int, clock.split(":"))
        try:
            posted = datetime(year, month, day, hour, minute, tzinfo=since.tzinfo)
        except ValueError:
            continue
        title = link.get_text(strip=True)
        media = li.select_one('a[href^="/news/channel/"]')
        if posted >= since and not _GENERIC_RE.search(title):
            out.append({"at": posted, "title": title, "media": media.get_text(strip=True) if media else "適時開示"})
    return out


def headline_comment(code, since: datetime):
    """株探のランキング記事に短評が無い銘柄に出す見出し。株探の記事を優先する。無ければNone。"""
    news = get_stock_news(code, since)
    if not news:
        return None
    best = next((n for n in news if n["media"] == "株探"), news[0])
    return f"{best['title']}（{best['media']} {best['at']:%m/%d %H:%M}）"
