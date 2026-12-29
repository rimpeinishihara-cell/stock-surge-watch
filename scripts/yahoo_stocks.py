"""
Yahoo!ファイナンスから「日本株ランキング（値上がり率）」、個別銘柄のニュース見出し、
そして株探(kabutan)発の「本日のランキング【値上がり率】」記事(銘柄ごとの短評付き)を取得する。

当初は株探(kabutan.jp)に直接アクセスする予定だったが、kabutan.jpはAWS WAFの
Human Verification(CAPTCHA)がGitHub ActionsのIPを含むデータセンター系IPを
一律ブロックしており、自動化からは一切アクセスできないことを確認した(CAPTCHAの
回避は行わないため、kabutan.jpへの直接アクセスは断念した)。
その代わり、Yahoo!ファイナンスの個別銘柄ニュース(/quote/XXXX.T/news)には
「株探ニュース」を出典とする記事がそのまま配信されており、その中の
「本日のランキング【値上がり率】」という記事には、値上がり率上位銘柄それぞれに
対する株探の短いコメント(個別ニュース／決算速報／テーマ)が付いていることを確認した。
これをそのまま抜粋して使うことで、AIの推測を挟まずに株探由来のコメントを提示できる。

ページはNext.jsアプリだが、ランキング・ニュース一覧とも静的HTMLに内容がそのまま
含まれる(SSR)ことを確認済み。CSSクラス名にはビルドごとに変わりうるハッシュ接尾辞が
付くため、クラス名の完全一致には依存せず、id・タグ構造・クラス名のプレフィックスで
要素を特定している。
"""
import re
import time
import unicodedata

import requests
from bs4 import BeautifulSoup

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "ja,en;q=0.9"}

RANKING_URL = "https://finance.yahoo.co.jp/stocks/ranking/up"
BASE_URL = "https://finance.yahoo.co.jp"
KABUTAN_RANKING_TITLE_PREFIX = "本日のランキング【値上がり率】"


# 短時間に読みすぎると、Yahoo!はしばらくHTTP 500を返す。間隔を空け、返されたら休み、直らなければ止める。
PAGE_INTERVAL_SEC = 2.0
RECOVERY_WAITS_SEC = (60, 120, 180, 240)  # 1回の実行での休憩(合計10分)。使い切ったら以後は読みに行かない
_last_page_at = 0.0
_recoveries = 0
_stopped = False


def _request_page(url: str, marker: str):
    """間隔を空けて1回取得する。戻り値: (HTML or None, 待てば直る見込みがあるか)"""
    global _last_page_at
    wait = PAGE_INTERVAL_SEC - (time.time() - _last_page_at)
    if wait > 0:
        time.sleep(wait)
    _last_page_at = time.time()
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
    except requests.RequestException as e:
        print(f"[yahoo_stocks] ERROR {url}: {type(e).__name__}")
        return None, True
    if resp.status_code == 404 and re.search(r"/quote/\w+\.T(?=/|$)", url):
        # 東証以外(名証・札証・福証)の銘柄。市場の記号を外すとYahoo!が正しい市場のページへ案内する
        return _request_page(re.sub(r"(/quote/\w+)\.T(?=/|$)", r"\1", url), marker)
    if resp.status_code != 200:
        print(f"[yahoo_stocks] ERROR {url}: HTTP {resp.status_code}")
        return None, resp.status_code >= 500
    resp.encoding = "utf-8"
    if marker in resp.text:
        return resp.text, False
    if "/forum" in url and "掲示板" in resp.text:
        return resp.text, False  # 本当に投稿が無い掲示板
    print(f"[yahoo_stocks] WARN {url}: 200 but no {marker} (len={len(resp.text)})")
    return None, False


def get_quote_page(url: str, marker: str = "<article"):
    """
    Yahoo!のページのHTMLを返す。取得できなければNone。
    サーバーエラーのときはRECOVERY_WAITS_SECの順に休んでから読み直し、使い切ったらその実行では読むのをやめる。
    """
    global _recoveries, _stopped
    if _stopped:
        return None
    html, temporary = _request_page(url, marker)
    while html is None and temporary:
        if _recoveries >= len(RECOVERY_WAITS_SEC):
            print("[yahoo_stocks] 休んでも回復しないため、この回はYahoo!を読むのをやめます")
            _stopped = True
            return None
        print(f"[yahoo_stocks] {RECOVERY_WAITS_SEC[_recoveries]}秒休んで再試行")
        time.sleep(RECOVERY_WAITS_SEC[_recoveries])
        _recoveries += 1
        html, temporary = _request_page(url, marker)
    return html


def _class_prefix(tag, prefix):
    classes = tag.get("class") or []
    return [c for c in classes if c.startswith(prefix)]


def get_surge_list(threshold_pct: float = 10.0, max_pages: int = 25):
    """
    日本株ランキング(値上がり率・全市場)を上位ページから取得し、threshold_pct(%)以上の
    銘柄だけを返す。ランキングは降順なので、閾値を下回った時点で打ち切る。
    途中で取得に失敗したらNone(「該当なし」の[]と区別する)。
    """
    results = []
    for page in range(1, max_pages + 1):
        url = f"{RANKING_URL}?market=all" + (f"&page={page}" if page > 1 else "")
        html = get_quote_page(url, marker="<table")
        table = BeautifulSoup(html, "html.parser").select_one("#item table") if html else None
        if not table:
            print(f"[yahoo_stocks] ERROR ranking page={page}: 取得できず")
            return None
        rows = table.select("tbody tr")
        if not rows:
            break

        threshold_reached = False
        for row in rows:
            cells = row.find_all(["td", "th"])
            if len(cells) < 4:
                continue
            name_cell, price_cell, change_cell = cells[1], cells[2], cells[3]

            name_link = name_cell.find("a")
            name = name_link.get_text(strip=True) if name_link else ""
            name = name.replace("(株)", "").strip()
            supplements = [li.get_text(strip=True) for li in name_cell.select("li")]
            code = supplements[0] if supplements else None
            market = supplements[1] if len(supplements) > 1 else ""

            price_spans = [s for s in price_cell.find_all("span")
                           if _class_prefix(s, "StyledNumber__value")]
            price_text = price_spans[0].get_text(strip=True) if price_spans else ""

            change_spans = [s for s in change_cell.find_all("span")
                             if _class_prefix(s, "StyledNumber__value")]
            if len(change_spans) < 2:
                continue
            pct_text = change_spans[1].get_text(strip=True).replace("+", "").replace(",", "")
            try:
                pct = float(pct_text)
            except ValueError:
                continue

            if pct < threshold_pct:
                threshold_reached = True
                break
            if not code:
                continue
            results.append({
                "code": code,
                "name": name,
                "market": market,
                "price": price_text,
                "change_pct": pct,
            })
        if threshold_reached:
            break
    return results


def get_stock_news(code: str, max_items: int = 10):
    """個別銘柄のニュース見出し(日時・タイトル・出典・詳細URL)を新しい順に取得する。"""
    url = f"{BASE_URL}/quote/{code}.T/news"
    html = get_quote_page(url)
    if html is None:
        return []
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for art in soup.select("article"):
        link = art.find("a")
        title_el = art.find("h3")
        if not link or not title_el:
            continue
        title = title_el.get_text(strip=True)
        time_el = art.find("time")
        datetime_text = time_el.get_text(strip=True) if time_el else ""
        media_lis = [li for li in art.select("li") if _class_prefix(li, "_NewsItem__supplement--media")]
        media = media_lis[0].get_text(strip=True) if media_lis else ""
        href = link.get("href") or ""
        items.append({
            "datetime": datetime_text,
            "title": title,
            "media": media,
            "url": (BASE_URL + href) if href.startswith("/") else href,
        })
        if len(items) >= max_items:
            break
    return items


# 銘柄固有の材料ではない、市況・一覧・定型の記事
_GENERIC_RE = re.compile(
    r"ランキング|大引け|前引け|前場|後場|寄り付き|\[PTS\]|ダイジェスト|指数|イベント|発表予定|注目すべき|総ザライ"
    r"|インパクト銘柄|ストップ高[／・]|ストップ高銘柄|本日の【|関連株|個人投資家の予想|買われた株|銘柄一覧|スケジュール|テクニカル|動いた株|など\d*社?$"
)


def headline_comment(code: str, name: str):
    """株探のランキング記事に短評が無い銘柄に出す、社名入りの当日のニュース見出し(株探を優先)。無ければNone。"""
    key = unicodedata.normalize("NFKC", name).replace(" ", "").lower()[:4]
    news = [n for n in get_stock_news(code, max_items=20)
            if re.fullmatch(r"\d{1,2}:\d{2}", n["datetime"]) and not _GENERIC_RE.search(n["title"])
            and key in unicodedata.normalize("NFKC", n["title"]).replace(" ", "").lower()]
    if not news:
        return None
    best = next((n for n in news if n["media"] == "株探ニュース"), news[0])
    return f"{best['title']}（{best['media']} {best['datetime']}）"


# "<" と ">" の前後の改行の入り方はYahoo!側のHTML変更で変わるため、空白・改行を問わず拾う
_KABUTAN_ROW_RE = re.compile(r"<\s*([0-9A-Z]{4})\s*>\s*([^\n]*)")
# 銘柄名 市場 上昇率 株価 [S] コメント
_KABUTAN_INFO_RE = re.compile(
    r"^\S+[\s　]+\S+[\s　]+[\d.]+[\s　]+[\d,.]+[\s　]*(?:S(?:[\s　]+|$))?(.*)$"
)


def _parse_kabutan_ranking_article(text: str) -> dict:
    """
    株探の「本日のランキング【値上がり率】」記事本文(get_textしたテキスト)から、
    銘柄コードごとの個別コメントを抽出する。コメントが無い銘柄は空文字列。
    「よく比較される銘柄」など、ランキング表以降のセクションは対象外にする。
    """
    cutoff = text.find("よく比較される銘柄")
    if cutoff != -1:
        text = text[:cutoff]

    comments = {}
    for code, info in _KABUTAN_ROW_RE.findall(text):
        m = _KABUTAN_INFO_RE.match(info.strip())
        comments[code] = m.group(1).strip() if m else ""
    return comments


def fetch_kabutan_ranking_comments(sample_codes) -> dict:
    """
    今日の値上がり銘柄のうち何件かのニュース一覧から、株探の
    「本日のランキング【値上がり率】」記事(全銘柄で共通)を見つけて取得し、
    {証券コード: コメント} の辞書を返す。見つからなければ空dict。
    """
    for code in sample_codes:
        news = get_stock_news(code, max_items=15)
        article = next(
            (n for n in news if n["media"] == "株探ニュース"
             and n["title"].startswith(KABUTAN_RANKING_TITLE_PREFIX)),
            None,
        )
        if not article:
            continue
        html = get_quote_page(article["url"])
        if html is None:
            continue
        soup = BeautifulSoup(html, "html.parser")
        art = soup.find("article")
        if not art:
            continue
        comments = _parse_kabutan_ranking_article(art.get_text("\n", strip=True))
        if comments:
            return comments
        print("[yahoo_stocks] ERROR kabutan ranking article: 0 rows parsed (layout changed?)")
    return {}
