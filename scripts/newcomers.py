"""
「oni-ru」条件に新しく入った銘柄をDiscordに通知する(毎日夕方に1回実行。土日は見きれなかった分の続き)。

条件(すべて満たす):
  - 四半期(3か月)売上高   前年同期比 +20%以上
  - 四半期(3か月)営業利益 前年同期比 +100%以上
  - 通期営業利益(直近の実績) 前期比 +30%以上
  - 時価総額 2000億円以下
「新しく入った」= 今回の決算で条件を満たし、1つ前の四半期決算の時点では満たしていなかった銘柄。

データ: EDINET DB (https://edinetdb.jp) の公式API。無料枠は1日100回なので、
決算が集中する日は次の順で回数を節約し、有望な会社をその日のうちに確認する。
  1. Yahoo!ファイナンスの決算ページの前年比と、空いている日に取っておいた過去の決算の控えで概算する
  2. 条件を満たしうる会社だけを、有望な順にEDINET DBの数値で確定させる
当日の数値がEDINET DBにまだ載っていない会社は、1の概算で判定して速報として通知する。
控えは再配布にならないようリポジトリには入れず、GitHub Actionsのキャッシュに置く。
計算はマネックス銘柄スカウターに合わせる(2026-12-29に一覧と照合):
  - 比較元が赤字のときは (今回 - 前回) / 前回の絶対値。黒字転換や赤字縮小も増益に数える
  - 連結と単体が入れ替わった会社も、そのまま比べる
"""
import json
import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

import earnings_triage

JST = ZoneInfo("Asia/Tokyo")
API = "https://edinetdb.jp/v1"
STATE_FILE = "newcomers.json"
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".cache", "history.json")

MIN_Q_SALES = 20.0
MIN_Q_OP = 100.0
MIN_FY_OP = 30.0
MAX_CAP = 2000  # 億円

MAX_REQUESTS = int(os.environ.get("EDINETDB_MAX_REQUESTS") or "95")
PREFETCH_UNTIL = 80  # 控えに使うのはここまで(残りは手動の利用や再実行のために空けておく)
BUSY = 60  # 確認待ちがこの数を超えたら下見をする
LOOKBACK_DAYS = 7
SEED_DAYS = 100
MAX_WAIT_DAYS = 7  # 決算の数値がこの日数たっても載らない銘柄はあきらめる
KEEP_DONE_DAYS = 30


class LimitReached(Exception):
    pass


class Api:
    def __init__(self, key):
        self.headers = {"X-API-Key": key}
        self.used = 0

    def get(self, path, **params):
        for attempt in range(3):
            if self.used >= MAX_REQUESTS:
                raise LimitReached()
            self.used += 1
            try:
                r = requests.get(API + path, headers=self.headers, params=params, timeout=30)
            except requests.RequestException as e:
                print(f"[newcomers] {path}: {type(e).__name__}")
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code == 429:
                raise LimitReached()
            if r.status_code in (401, 403):
                raise RuntimeError(f"EDINET DBのキーが無効です (HTTP {r.status_code})")
            if r.status_code == 404:
                return []
            if r.ok:
                data = r.json().get("data")
                if isinstance(data, dict):  # 一覧が data の1段下にある形にも対応
                    data = next((v for v in data.values() if isinstance(v, list)), None)
                if not isinstance(data, list):
                    raise RuntimeError(f"EDINET DBの応答の形が想定と違います: {path}")
                return [snake_keys(x) for x in data]
            print(f"[newcomers] {path}: HTTP {r.status_code}")
            time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"EDINET DBから取得できません: {path}")


def snake_keys(row):
    return {re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: "_" + m.group(1).lower(), k): v for k, v in row.items()}


# ---------- 判定 ----------

def index_rows(rows):
    """{(決算期末の年, 月, 四半期): 行}。同じ期が複数あれば連結を優先し、次に新しい開示を使う。"""
    best = {}
    for r in rows:
        fye, q = r.get("fiscal_year_end"), r.get("quarter")
        if not fye or not q or r.get("revenue") is None:
            continue
        key = (int(fye[:4]), int(fye[5:7]), int(q))
        rank = (bool(r.get("is_consolidated")), r.get("disclosure_date") or "")
        if key not in best or rank > best[key][0]:
            best[key] = (rank, r)
    return {k: v[1] for k, v in best.items()}


def single_quarter(idx, key):
    """累計から3か月分の (売上高, 営業利益) を出す。材料が足りなければNone。"""
    y, m, q = key
    cur = idx.get(key)
    if cur is None or cur.get("operating_income") is None:
        return None
    if q == 1:
        return cur["revenue"], cur["operating_income"]
    prev = idx.get((y, m, q - 1))
    if prev is None or prev.get("operating_income") is None:
        return None
    return cur["revenue"] - prev["revenue"], cur["operating_income"] - prev["operating_income"]


def growth(now, before):
    if now is None or not before:
        return None
    return (now - before) / abs(before) * 100


def judge(idx, key):
    """keyの決算時点の3指標。戻り値: (満たすか or None=データ不足, 指標dict)"""
    y, m, q = key
    now, before = single_quarter(idx, key), single_quarter(idx, (y - 1, m, q))
    fy = y if q == 4 else y - 1  # その時点で発表済みの直近の通期
    a, b = idx.get((fy, m, 4)), idx.get((fy - 1, m, 4))
    if now is None or before is None or a is None:
        return None, {}
    if b is not None and a.get("operating_income") is not None and b.get("operating_income") is not None:
        fy_op = growth(a["operating_income"], b["operating_income"])
    elif a.get("operating_income_change") is not None:
        fy_op = a["operating_income_change"]
    else:
        return None, {}
    v = {"q_sales": growth(now[0], before[0]), "q_op": growth(now[1], before[1]), "fy_op": fy_op}
    ok = (v["q_sales"] is not None and v["q_sales"] >= MIN_Q_SALES
          and v["q_op"] is not None and v["q_op"] >= MIN_Q_OP
          and v["fy_op"] is not None and v["fy_op"] >= MIN_FY_OP)
    return ok, v


def previous_key(key):
    y, m, q = key
    return (y, m, q - 1) if q > 1 else (y - 1, m, 4)


def check_company(rows, since):
    """since以降に開示された最新の決算を判定する。戻り値: (状態, 指標, key)
    状態: wait=数値がまだ無い / unknown=データ不足 / no / stay=前回から継続 / new=新規"""
    idx = index_rows(rows)
    fresh = [k for k, r in idx.items() if (r.get("disclosure_date") or "") >= since]
    if not fresh:
        return "wait", {}, None
    key = max(fresh)
    ok, values = judge(idx, key)
    if ok is None:
        return "unknown", {}, key
    if not ok:
        return "no", values, key
    before, _ = judge(idx, previous_key(key))
    return ("stay" if before else "new"), values, key


# ---------- 実行 ----------

def screen(api, *conditions):
    codes, offset = set(), 0
    while True:
        rows = api.get("/screener", conditions=json.dumps(list(conditions)), limit=500, offset=offset)
        codes |= {r["edinet_code"] for r in rows}
        if len(rows) < 500:
            return codes
        offset += 500


def fetch_non_growers(api, cache, today):
    """
    直近の通期営業利益が+30%に届いていない会社。四半期決算では調べなくてよい。
    前期が赤字の会社は増益率の扱いがデータ元で違うため、ここには入れず必ず調べる。1週間使い回す。
    """
    saved = cache.get("non_growers")
    if saved and saved["date"] > (today - timedelta(days=7)).isoformat():
        return set(saved["codes"])
    codes = screen(api, {"metric": "oi-growth", "operator": "gte", "value": -100},
                   {"metric": "oi-growth", "operator": "lt", "value": MIN_FY_OP - 1})
    if not codes:
        raise RuntimeError("通期の増益率の一覧が空でした(データ元の異常の可能性)")
    try:
        codes -= screen(api, {"metric": "operating-income", "operator": "lt", "value": 0, "years_ago": 1})
    except RuntimeError as e:
        print(f"[newcomers] WARN 前期赤字の会社を絞り込めません: {e}")
    cache["non_growers"] = {"date": today.isoformat(), "codes": sorted(codes)}
    return codes


def market_cap(code, get_page):
    """時価総額(億円)。読めなければNone。"""
    page = get_page(f"https://finance.yahoo.co.jp/quote/{code}")
    m = page and re.search(r"時価総額\s*(?:用語)?\s*([\d,]+)\s*百万円", earnings_triage.to_text(page))
    return int(m.group(1).replace(",", "")) / 100 if m else None


def fetch_disclosures(api, since, until):
    """期間内の決算短信の一覧。1回1000件までなので、多い期間は半分ずつに分ける。"""
    rows = api.get("/events", event_type="earnings_summary", since=since.isoformat(),
                   until=until.isoformat(), limit=1000)
    if len(rows) < 1000 or since >= until:
        return rows
    mid = since + (until - since) // 2
    return fetch_disclosures(api, since, mid) + fetch_disclosures(api, mid + timedelta(days=1), until)


# ---------- 過去の決算の控え(混雑日にAPIの回数を使わずに済ませる) ----------

FIELDS = ("fiscal_year_end", "quarter", "revenue", "operating_income", "is_consolidated",
          "disclosure_date", "operating_income_change")


def fetch_company(api, cache, ec, today):
    rows = api.get(f"/companies/{ec}/earnings", limit=12)
    cache.setdefault("rows", {})[ec] = {
        "at": max((r.get("disclosure_date") or "" for r in rows), default=""),
        "tried": today.isoformat(), "rows": [[r.get(f) for f in FIELDS] for r in rows]}
    return rows


def project(cache, ec, info):
    """控えとYahoo!の前年比から今回の決算を概算する。戻り値: (idx, key) / None(概算できない)"""
    saved = cache.get("rows", {}).get(ec)
    if not saved or info is None or info[1] is None or info[2] is None:
        return None
    kind, sales, op = info
    idx = index_rows([dict(zip(FIELDS, r)) for r in saved["rows"]])
    if not idx:
        return None
    y, m, q = max(idx)
    key = (y, m, q + 1) if q < 4 else (y + 1, m, 1)
    before = idx.get((key[0] - 1, m, kind))
    if key[2] != kind or before is None or (before.get("operating_income") or 0) <= 0:
        return None
    idx[key] = {**before, "revenue": before["revenue"] * (1 + sales / 100),
                "operating_income": before["operating_income"] * (1 + op / 100),
                "operating_income_change": op if kind == 4 else None}
    return idx, key


def estimate(cache, ec, info):
    """概算で条件を満たしそうか。True/False/None(概算できない)。"""
    p = project(cache, ec, info)
    ok, v = judge(*p) if p else (None, {})
    if ok is None:
        return None
    # 概算なので基準は緩め。ここを通った会社だけEDINET DBの数値で確定させる
    return all(v[k] is not None and v[k] >= limit for k, limit in
               (("q_sales", MIN_Q_SALES - 8), ("q_op", MIN_Q_OP - 30), ("fy_op", MIN_FY_OP - 5)))


def flash(cache, ec, item, get_page):
    """数値がまだ載っていない決算を概算で判定する。戻り値はcheck_companyと同じ。際どい会社はwaitのまま。"""
    page = get_page(f"https://finance.yahoo.co.jp/quote/{item['code']}/financials", "決算")
    info = earnings_triage.parse(page, item["date"]) if page else None
    guess = estimate(cache, ec, info)
    if guess is None:
        return "wait", {}, None
    idx, key = project(cache, ec, info)
    ok, values = judge(idx, key)
    if not ok:
        return ("wait" if guess else "no"), values, key
    before, _ = judge(idx, previous_key(key))
    return ("stay" if before else "new"), {**values, "flash": True}, key


def triage(queue, cache, done, today, get_page):
    """混雑日の下見。条件を満たしえない会社を外し、残りに有望さ(score)を付ける。"""
    dropped = estimated = 0
    for ec, item in list(queue.items()):
        if item.get("score") is not None:
            continue
        page = get_page(f"https://finance.yahoo.co.jp/quote/{item['code']}/financials", "決算")
        info = earnings_triage.parse(page, item["date"]) if page else None
        guess = estimate(cache, ec, info)
        estimated += guess is not None
        score = 1000 if guess else None if guess is False else earnings_triage.score(info)
        if score is None:
            done[f"{ec}:{item['date']}"] = today.isoformat()
            del queue[ec]
            dropped += 1
        elif info is not None:  # まだ載っていない会社は次回もう一度見る
            item["score"] = score
    print(f"[newcomers] 下見: 対象外 {dropped}社 / 控えで概算 {estimated}社 / 確認へ {len(queue)}社")


def prefetch(api, cache, non_growers, today, skip):
    """余った回数で過去の決算を控えておく。四半期決算で対象になる会社を先に、次の発表が近い順。"""
    saved, count = cache.setdefault("rows", {}), 0
    fresh = (today - timedelta(days=2)).isoformat()  # 発表直後は数値がまだ載っていない
    retry = (today - timedelta(days=7)).isoformat()
    todo = [(ec in non_growers, date, ec) for ec, (date, code) in cache.get("last", {}).items()
            if code not in skip and date < fresh
            and (ec not in saved or (saved[ec]["at"] < date and saved[ec]["tried"] < retry))]
    for _, _, ec in sorted(todo):
        if api.used >= PREFETCH_UNTIL:
            break
        fetch_company(api, cache, ec, today)
        count += 1
    print(f"[newcomers] 控え: 今回 {count}社 / 合計 {len(saved)}社 / 残り {len(todo) - count}社")


def run(api, state, today, skip=(), cache=None, get_page=None):
    """stateとcacheを更新し、(新規銘柄のリスト, 集計) を返す。"""
    cache = {} if cache is None else cache
    done = state.setdefault("done", {})
    queue = state.setdefault("queue", {})
    stats = {"checked": 0, "unknown": [], "left": 0, "gave_up": []}
    non_growers = fetch_non_growers(api, cache, today)
    recent = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
    back = LOOKBACK_DAYS if cache.get("last") else SEED_DAYS  # 初回だけ前の四半期まで見る
    last = cache.setdefault("last", {})
    for e in fetch_disclosures(api, today - timedelta(days=back), today):
        ec, date, code = e.get("edinet_code"), e.get("event_date"), (e.get("sec_code") or "")[:4]
        if not ec or not date:
            continue
        if date > last.get(ec, ("",))[0]:
            last[ec] = [date, code]
        if date < recent or code in skip:  # ミュート中の銘柄には回数を使わない
            continue
        if f"{ec}:{date}" in done or ec in queue:
            continue
        if "通期" not in (e.get("title") or "") and ec in non_growers:
            done[f"{ec}:{date}"] = today.isoformat()
            continue
        queue[ec] = {"date": date, "code": code, "name": e.get("filer_name") or ec}

    if get_page and len(queue) > BUSY:
        triage(queue, cache, done, today, get_page)
    found = []
    try:
        for ec, item in sorted(queue.items(), key=lambda x: (-(x[1].get("score") or earnings_triage.UNKNOWN), x[1]["date"])):
            rows = fetch_company(api, cache, ec, today)
            status, values, key = check_company(rows, item["date"])
            stats["checked"] += 1
            if status == "wait" and get_page:
                status, values, key = flash(cache, ec, item, get_page)
            if status == "wait":
                if (today - datetime.fromisoformat(item["date"]).date()).days < MAX_WAIT_DAYS:
                    continue
                stats["gave_up"].append(item["code"])
            elif status == "unknown":
                stats["unknown"].append(item["code"])
            elif status == "new":
                found.append({**item, **values, "key": key})
            print(f"[newcomers] {item['code']} {status} {values}")
            done[f"{ec}:{item['date']}"] = today.isoformat()
            del queue[ec]
        prefetch(api, cache, non_growers, today, skip)
    except LimitReached:
        print("[newcomers] 1日の上限に到達。残りは次回")
    except RuntimeError as e:  # 途中で通信が切れても、見つけた分は通知する
        if not stats["checked"]:
            raise
        print(f"[newcomers] WARN {e}")
    stats["left"] = len(queue)
    stats["left_hot"] = sum((i.get("score") or 0) >= 1000 for i in queue.values())
    limit = (today - timedelta(days=KEEP_DONE_DAYS)).isoformat()
    state["done"] = {k: v for k, v in done.items() if v >= limit}
    return found, stats


def build_report(found, muted, stats):
    """1投稿分の (見出し, 銘柄ごとのブロック, 末尾) を返す。"""
    blocks = []
    for f in found:
        y, m, q = f["key"]
        blocks.append(
            f"**{f['code']} {f['name']}**（{y}年{m}月期 {'通期' if q == 4 else f'{q}Q'}・{f['date']}発表{'・速報値' if f.get('flash') else ''}）\n"
            f"四半期売上 +{f['q_sales']:.0f}% / 四半期営利 +{f['q_op']:.0f}% / 通期営利 +{f['fy_op']:.0f}%"
            + (f" / 時価総額 {f['cap']:,.0f}億円" if f.get("cap") else "") + "\n"
            f"https://finance.yahoo.co.jp/quote/{f['code']}"
        )
    header = f"**🆕 oni-ru条件の新規 {len(found)}件**" + (f"（ほかにミュート中 {muted}件）" if muted else "")
    footer = "データ出典: EDINET DB (<https://edinetdb.jp>)、元データ: 金融庁EDINET・各社決算短信"
    if stats["left"]:
        footer = f"⏳ 未確認の決算 {stats['left']}社は次回に確認\n" + footer
    return header, blocks, footer


def main():
    import commands
    import market_calendar
    import storage
    import yahoo_stocks
    from discord_client import DiscordClient

    if os.environ.get("TEST_POST", "").lower() == "true":  # 投稿先と見た目の確認だけ。データは取らない
        sample = {"code": "0000", "name": "テスト銘柄", "date": datetime.now(JST).date().isoformat(), "key": (2027, 3, 2),
                  "q_sales": 50.0, "q_op": 200.0, "fy_op": 100.0, "cap": 300}
        header, blocks, footer = build_report([sample], 0, {"left": 0})
        channel = os.environ.get("NEWCOMER_CHANNEL_ID") or os.environ["CHANNEL_ID"]
        if not DiscordClient(os.environ["DISCORD_BOT_TOKEN"]).send_report(channel, "🧪 テスト投稿（実際の銘柄ではありません）\n" + header, blocks, footer):
            raise SystemExit("Discordへの投稿に失敗しました")
        print("[newcomers] テスト投稿 OK")
        return

    dry_run = os.environ.get("DRY_RUN", "").lower() == "true"
    now = datetime.now(JST)
    if now.hour < 17 and not dry_run:
        # 当日の決算が載るのは18時台。その前に動くと、1日100回の枠を先に使ってしまう
        print(f"[newcomers] 起動OK。{now:%H:%M}はまだ当日分が載っていないため、何もしません")
        return
    key = os.environ.get("EDINETDB_API_KEY")
    if not key:
        print("::warning::EDINETDB_API_KEY が未設定のため何もしません")
        return
    api = Api(key)
    state = storage.load(STATE_FILE, {})
    mutes = commands.load_active_mute_codes()
    cache = {}
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, encoding="utf-8") as f:
            cache = json.load(f)
    found, stats = run(api, state, datetime.now(JST).date(), mutes, cache, yahoo_stocks.get_quote_page)
    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, separators=(",", ":"))
    for f in found:
        f["cap"] = market_cap(f["code"], yahoo_stocks.get_quote_page)
        if f["cap"] and f["cap"] > MAX_CAP:
            print(f"[newcomers] {f['code']} 時価総額 {f['cap']:,.0f}億円のため対象外")
    found = [f for f in found if not f["cap"] or f["cap"] <= MAX_CAP]  # 時価総額が読めない日は通知を優先
    found = state.pop("held", []) + found  # 休場日に見つけて、まだ知らせていない分
    if not dry_run and not market_calendar.is_open(now.date()):
        print(f"[newcomers] 東証の休場日のため投稿しません。次の営業日にまとめて知らせる分 {len(found)}件")
        state["held"] = found
        storage.save(STATE_FILE, state)
        return
    shown = [f for f in found if f["code"] not in mutes]
    print(f"[newcomers] API {api.used}回 / 確認 {stats['checked']}社 / 新規 {len(found)}件 / "
          f"データ不足 {stats['unknown']} / 数値が載らず断念 {stats['gave_up']} / 残り {stats['left']}社(うち有望 {stats['left_hot']}社)")
    if shown:  # 新規が無い日は投稿しない
        header, blocks, footer = build_report(shown, len(found) - len(shown), stats)
        print("\n\n".join([header, *blocks, footer]))
        if not dry_run:
            client = DiscordClient(os.environ["DISCORD_BOT_TOKEN"])
            channel = os.environ.get("NEWCOMER_CHANNEL_ID") or os.environ["CHANNEL_ID"]
            if not client.send_report(channel, header, blocks, footer):
                raise SystemExit("Discordへの投稿に失敗しました(次回やり直します)")
    if not dry_run:  # 試運転で「確認済み」にすると本番で通知されなくなる
        storage.save(STATE_FILE, state)


if __name__ == "__main__":
    main()
