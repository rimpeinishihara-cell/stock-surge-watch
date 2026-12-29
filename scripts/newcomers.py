"""
「oni-ru」条件に新しく入った銘柄をDiscordに通知する(毎朝1回実行。土日は見きれなかった分の続き)。

条件(すべて満たす):
  - 四半期(3か月)売上高   前年同期比 +20%以上
  - 四半期(3か月)営業利益 前年同期比 +100%以上
  - 通期営業利益(直近の実績) 前期比 +30%以上
「新しく入った」= 今回の決算で条件を満たし、1つ前の四半期決算の時点では満たしていなかった銘柄。

データ: EDINET DB (https://edinetdb.jp) の公式API。無料枠は1日100回なので、
上限で見きれなかった分は state/newcomers.json に残して翌日に回す。
比較元の利益が0以下(黒字転換など)は増益率を計算できないため対象外。
"""
import json
import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

JST = ZoneInfo("Asia/Tokyo")
API = "https://edinetdb.jp/v1"
STATE_FILE = "newcomers.json"

MIN_Q_SALES = 20.0
MIN_Q_OP = 100.0
MIN_FY_OP = 30.0

MAX_REQUESTS = int(os.environ.get("EDINETDB_MAX_REQUESTS") or "95")
LOOKBACK_DAYS = 7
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
    """累計から3か月分の (売上高, 営業利益, 連結か) を出す。材料が足りなければNone。"""
    y, m, q = key
    cur = idx.get(key)
    if cur is None or cur.get("operating_income") is None:
        return None
    if q == 1:
        return cur["revenue"], cur["operating_income"], bool(cur.get("is_consolidated"))
    prev = idx.get((y, m, q - 1))
    if (prev is None or prev.get("operating_income") is None
            or bool(prev.get("is_consolidated")) != bool(cur.get("is_consolidated"))):
        return None
    return (cur["revenue"] - prev["revenue"], cur["operating_income"] - prev["operating_income"],
            bool(cur.get("is_consolidated")))


def growth(now, before):
    if now is None or before is None or before <= 0:
        return None
    return (now / before - 1) * 100


def judge(idx, key):
    """keyの決算時点の3指標。戻り値: (満たすか or None=データ不足, 指標dict)"""
    y, m, q = key
    now, before = single_quarter(idx, key), single_quarter(idx, (y - 1, m, q))
    fy = y if q == 4 else y - 1  # その時点で発表済みの直近の通期
    a, b = idx.get((fy, m, 4)), idx.get((fy - 1, m, 4))
    if now is None or before is None or a is None:
        return None, {}
    if now[2] != before[2]:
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

def fetch_annual_growers(api):
    """通期営業利益が+30%以上の会社。四半期決算はこの会社だけ調べればよく、APIの回数を減らせる。"""
    codes, offset = set(), 0
    conditions = json.dumps([{"metric": "oi-growth", "operator": "gte", "value": MIN_FY_OP - 1}])
    while True:
        rows = api.get("/screener", conditions=conditions, limit=500, offset=offset)
        codes |= {r["edinet_code"] for r in rows}
        if len(rows) < 500:
            return codes
        offset += 500


def fetch_disclosures(api, today):
    out, offset = [], 0
    since = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
    while True:
        rows = api.get("/events", event_type="earnings_summary", since=since,
                       until=today.isoformat(), limit=1000, offset=offset)
        out += rows
        if len(rows) < 1000:
            return out
        offset += 1000


def run(api, state, today, skip=()):
    """stateを更新し、(新規銘柄のリスト, 集計) を返す。"""
    done = state.setdefault("done", {})
    queue = state.setdefault("queue", {})
    stats = {"checked": 0, "unknown": [], "left": 0, "gave_up": []}
    growers = fetch_annual_growers(api)
    if not growers:
        raise RuntimeError("通期増益の会社一覧が空でした(データ元の異常の可能性)")
    for e in fetch_disclosures(api, today):
        ec, date = e.get("edinet_code"), e.get("event_date")
        if (e.get("sec_code") or "")[:4] in skip:  # ミュート中の銘柄には回数を使わない
            continue
        if not ec or not date or f"{ec}:{date}" in done or ec in queue:
            continue
        if "通期" not in (e.get("title") or "") and ec not in growers:
            done[f"{ec}:{date}"] = today.isoformat()
            continue
        queue[ec] = {"date": date, "code": (e.get("sec_code") or "")[:4], "name": e.get("filer_name") or ec}

    found = []
    try:
        for ec, item in sorted(queue.items(), key=lambda x: x[1]["date"]):
            rows = api.get(f"/companies/{ec}/earnings", limit=12)
            status, values, key = check_company(rows, item["date"])
            stats["checked"] += 1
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
    except LimitReached:
        print("[newcomers] 1日の上限に到達。残りは次回")
    stats["left"] = len(queue)
    limit = (today - timedelta(days=KEEP_DONE_DAYS)).isoformat()
    state["done"] = {k: v for k, v in done.items() if v >= limit}
    return found, stats


def build_report(found, muted, stats):
    """1投稿分の (見出し, 銘柄ごとのブロック, 末尾) を返す。"""
    blocks = []
    for f in found:
        y, m, q = f["key"]
        blocks.append(
            f"**{f['code']} {f['name']}**（{y}年{m}月期 {'通期' if q == 4 else f'{q}Q'}・{f['date']}発表）\n"
            f"四半期売上 +{f['q_sales']:.0f}% / 四半期営利 +{f['q_op']:.0f}% / 通期営利 +{f['fy_op']:.0f}%\n"
            f"https://finance.yahoo.co.jp/quote/{f['code']}.T"
        )
    header = f"**🆕 oni-ru条件の新規 {len(found)}件**" + (f"（ほかにミュート中 {muted}件）" if muted else "")
    footer = "データ出典: EDINET DB (<https://edinetdb.jp>)、元データ: 金融庁EDINET・各社決算短信"
    if stats["left"]:
        footer = f"⏳ 未確認の決算 {stats['left']}社は次回に確認\n" + footer
    return header, blocks, footer


def main():
    import commands
    import storage
    from discord_client import DiscordClient

    dry_run = os.environ.get("DRY_RUN", "").lower() == "true"
    key = os.environ.get("EDINETDB_API_KEY")
    if not key:
        print("::warning::EDINETDB_API_KEY が未設定のため何もしません")
        return
    api = Api(key)
    state = storage.load(STATE_FILE, {})
    mutes = commands.load_active_mute_codes()
    found, stats = run(api, state, datetime.now(JST).date(), mutes)
    shown = [f for f in found if f["code"] not in mutes]
    print(f"[newcomers] API {api.used}回 / 確認 {stats['checked']}社 / 新規 {len(found)}件 / "
          f"データ不足 {stats['unknown']} / 数値が載らず断念 {stats['gave_up']} / 残り {stats['left']}社")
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
