"""
その日に決算を出した銘柄が夜間PTSで大きく上がっていたらDiscordに通知する(平日の夜に数回実行)。

  1. JPXの「決算発表予定日」一覧(Excel)から、今日が発表日の銘柄を取る
  2. Yahoo!ファイナンスの銘柄ページで夜間PTSの東証終値比を見て、+10%(既定)以上を残す
  3. 掲示板まとめ(Gemini優先)と、Yahoo!に配信された株探ニュースの見出しを付けて1投稿で送る
同じ銘柄は1晩に1回だけ通知する。株探(kabutan.jp)は自動アクセスを拒否しているため直接は見ない。
"""
import io
import os
import re
from datetime import date, datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import openpyxl
import requests
from bs4 import BeautifulSoup

import yahoo_stocks

JST = ZoneInfo("Asia/Tokyo")
THRESHOLD_PCT = float(os.environ.get("PTS_THRESHOLD_PCT") or "10")
STATE_FILE = "pts_notified.json"
JPX_URL = "https://www.jpx.co.jp/listing/event-schedules/financial-announcement/index.html"
MAX_HEADLINES = 4


def _jpx_get(url):
    r = requests.get(url, headers=yahoo_stocks.HEADERS, timeout=30)
    r.raise_for_status()
    return r


def earnings_today(today: date) -> dict:
    """今日が決算発表予定日の銘柄 {コード: 会社名}。"""
    page = BeautifulSoup(_jpx_get(JPX_URL).content, "html.parser")
    links = {urljoin(JPX_URL, a["href"]) for a in page.select("a[href]") if a["href"].endswith(".xlsx")}
    if not links:
        raise RuntimeError("JPXの決算発表予定の一覧が見つかりません(ページの形式変更の可能性)")
    out, dated = {}, 0
    for link in sorted(links):
        book = openpyxl.load_workbook(io.BytesIO(_jpx_get(link).content), read_only=True)
        for sheet in book.worksheets:
            for row in sheet.iter_rows(values_only=True):
                if len(row) < 3 or not isinstance(row[0], datetime) or row[1] is None:
                    continue
                dated += 1
                if row[0].date() == today:
                    out[str(row[1]).strip()] = str(row[2]).strip()
    if not dated:
        raise RuntimeError("JPXの決算発表予定の一覧を読み取れません(Excelの形式変更の可能性)")
    return out


def parse_pts(html):
    """銘柄ページから夜間PTSを読む。戻り値: {price, change_pct, time}。値が付いていなければNone。"""
    soup = BeautifulSoup(html, "html.parser")
    label = next((e for e in soup.find_all("span") if e.get_text(strip=True) == "夜間PTS"
                  and any("ptsLabel" in c for c in e.get("class") or [])), None)
    if label is None:
        raise RuntimeError("夜間PTSの欄が見つかりません(ページの形式変更の可能性)")
    box = label
    while box.parent is not None and "%" not in box.get_text():
        box = box.parent
    text = box.get_text(" ", strip=True)
    text = text[text.index("夜間PTS"):]
    price = re.match(r"夜間PTS\s*([\d,]+(?:\.\d+)?)", text)
    pct = re.search(r"\(\s*([+-]?[\d,.]+)\s*%", text)
    if not price or not pct:
        return None
    # 時刻は値段の行の外(1つ上の要素)に置かれている
    at = re.search(r"\d{1,2}:\d{2}", text) or re.search(r"\d{1,2}:\d{2}", box.parent.get_text(" ", strip=True).split("夜間PTS")[-1])
    return {"price": price.group(1), "change_pct": float(pct.group(1).replace(",", "")),
            "time": at.group() if at else ""}


def pick_headlines(news):
    """当日の株探ニュース。決算の見出しを先頭にし、予定や定型の一覧記事は除く。"""
    today = [n for n in news if n["media"] == "株探ニュース" and re.fullmatch(r"\d{1,2}:\d{2}", n["datetime"])
             and "予定" not in n["title"] and "本日の【" not in n["title"].replace("★", "")]
    earnings = [n for n in today if "決算" in n["title"]]
    return (earnings + [n for n in today if n not in earnings])[:MAX_HEADLINES]


def collect(today, skip):
    """戻り値: (通知対象の銘柄, 調べた数, 取得できなかった数)"""
    targets = {c: n for c, n in earnings_today(today).items() if c not in skip}
    print(f"[pts] 今日の決算発表予定 {len(targets)}社(通知済み・ミュートを除く)")
    hits, failed = [], 0
    for code, name in targets.items():
        html = yahoo_stocks.get_quote_page(f"{yahoo_stocks.BASE_URL}/quote/{code}.T", marker="夜間PTS")
        if html is None:
            failed += 1
            continue
        pts = parse_pts(html)
        print(f"[pts] {code} {name} {pts}")
        if pts and pts["change_pct"] >= THRESHOLD_PCT:
            hits.append({"code": code, "name": name, **pts,
                         "news": pick_headlines(yahoo_stocks.get_stock_news(code, max_items=20))})
    hits.sort(key=lambda s: -s["change_pct"])
    return hits, len(targets), failed


def format_stock(s):
    at = f"・{s['time']}時点" if s["time"] else ""
    lines = [
        f"**{s['code']} {s['name']}**  夜間PTS **+{s['change_pct']:.1f}%**  ({s['price']}円{at})",
        f"🗣️ 掲示板まとめ: {s['bbs_summary']}",
        "📰 株探ニュース:" if s["news"] else "📰 株探ニュース: 当日の記事なし",
    ]
    lines += [f"・{n['datetime']} {n['title']}" for n in s["news"]]
    return "\n".join(lines)


def main():
    import commands
    import main as surge
    import market_calendar
    import research
    import storage
    from discord_client import DiscordClient

    now = datetime.now(JST)
    if os.environ.get("TEST_POST", "").lower() == "true":  # 投稿先と見た目の確認だけ。データは取らない
        sample = {"code": "0000", "name": "テスト銘柄", "change_pct": 12.3, "price": "1,234", "time": f"{now:%H:%M}",
                  "bbs_summary": "ここに掲示板の要約が入ります", "news": [{"datetime": f"{now:%m/%d %H:%M}", "title": "ここにニュースの見出しが入ります"}]}
        header = "🧪 テスト投稿（実際の銘柄ではありません）\n" + f"**🌙 決算銘柄の夜間PTS +{THRESHOLD_PCT:.0f}%以上 1件**（{now:%Y-%m-%d %H:%M} JST時点）"
        channel = os.environ.get("PTS_CHANNEL_ID") or os.environ["CHANNEL_ID"]
        if not DiscordClient(os.environ["DISCORD_BOT_TOKEN"]).send_report(channel, header, [format_stock(sample)]):
            raise SystemExit("Discordへの投稿に失敗しました")
        print("[pts] テスト投稿 OK")
        return
    dry_run = os.environ.get("DRY_RUN", "").lower() == "true"
    if now.hour < 17 and not dry_run:
        # 夕方より前だと、前の晩の値段を今日の決算のものと取り違える
        print(f"[pts] 起動OK。{now:%H:%M}は夜間PTSの時間外のため、何もしません")
        return
    today = now.date()
    if not dry_run and not market_calendar.is_open(today):
        print("[pts] 東証の休場日のため、何もしません")
        return
    state = storage.load(STATE_FILE, {})
    notified = state.get("codes", []) if state.get("date") == today.isoformat() else []

    hits, checked, failed = collect(today, set(notified) | set(commands.load_active_mute_codes()))
    print(f"[pts] 通知対象 {len(hits)}件 / 株価を取得できず {failed}件")
    if not hits:
        if checked and failed == checked:
            raise SystemExit("Yahoo!から1銘柄も株価を取得できませんでした")
        return

    # 場中に決算を出した会社もあるため、当日の朝からの投稿を対象にする
    cutoff = datetime(today.year, today.month, today.day, 9, 0, tzinfo=JST)
    for s in hits:
        s["bbs_posts"] = research.get_yahoo_bbs(s["code"], cutoff)
        s["bbs_summary"] = None
    targets = [s for s in hits if s["bbs_posts"]]
    gemini_reason = surge.summarize_with_gemini(targets, cutoff)[1] if targets else ""
    rest = [s for s in targets if not s["bbs_summary"]]
    claude_reason = surge.summarize_with_claude(rest, cutoff)[2] if rest else ""
    reason = "・".join(r for r in (gemini_reason, claude_reason) if r)
    for s in hits:
        s["bbs_summary"] = s["bbs_summary"] or research.fallback_bbs_summary(s["bbs_posts"], reason)

    header = f"**🌙 決算銘柄の夜間PTS +{THRESHOLD_PCT:.0f}%以上 {len(hits)}件**（{now:%Y-%m-%d %H:%M} JST時点）"
    footer = f"⚠️ {failed}銘柄は株価を取得できませんでした（Yahoo!側の応答エラー）" if failed else ""
    blocks = [format_stock(s) for s in hits]
    print("\n---\n".join([header, *blocks, footer]))
    if not dry_run:
        client = DiscordClient(os.environ["DISCORD_BOT_TOKEN"])
        channel = os.environ.get("PTS_CHANNEL_ID") or os.environ["CHANNEL_ID"]
        if not client.send_report(channel, header, blocks, footer, surge.report_buttons(hits)):
            raise SystemExit("Discordへの投稿に失敗しました(次回やり直します)")
        storage.save(STATE_FILE, {"date": today.isoformat(), "codes": sorted(set(notified) | {s["code"] for s in hits})})


if __name__ == "__main__":
    main()
