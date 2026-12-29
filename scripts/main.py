"""
GitHub Actions から毎日実行されるメイン処理。

やること:
  1. コマンド用チャンネル(通知先と同じチャンネル)の新着メッセージを読み、
     !mute などのコマンドを実行して返信
  2. Yahoo!ファイナンスの値上がり率ランキングから、+10%(既定)以上の銘柄を取得
  3. ミュート銘柄を除外
  4. 株探(kabutan)発の「本日のランキング【値上がり率】」記事(Yahoo!ファイナンス
     ニュース経由)から、銘柄ごとの短評をそのまま抜粋する(AIには推測させない)。
     短評が無い銘柄は、同じくYahoo!に配信された当日のニュース見出しで補う
  5. 各銘柄について、前営業日15:30以降のYahoo!ファイナンス掲示板の投稿を集め、
     「掲示板の声まとめ」を作る(無料のGemini優先。残った分だけ上限額つきでClaude)
  6. Discordに投稿する

Yahoo!が落ちていて中身が揃わないときは投稿せず、後の予備の回(check.ymlのschedule)でやり直す。
最後の回(17時以降)は、取れた分だけで投稿する。
"""
import os
import re
import time
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

import commands
import research
import storage
import yahoo_stocks
from discord_client import DiscordClient

JST = ZoneInfo("Asia/Tokyo")

THRESHOLD_PCT = float(os.environ.get("SURGE_THRESHOLD_PCT") or "10")
MAX_CLAUDE_CALLS = int(os.environ.get("MAX_CLAUDE_CALLS_PER_RUN") or "40")
CLAUDE_MODEL = os.environ.get("ANTHROPIC_MODEL") or research.DEFAULT_MODEL

# Gemini無料枠のレート制限(毎分10回程度を想定)に引っかからないよう間隔を空ける
GEMINI_INTERVAL_SEC = 7.0
# 混雑で失敗した銘柄は、間を空けて全体を何巡かやり直す(有料のClaudeに回す分を減らすため)
GEMINI_ROUNDS = 5
GEMINI_ROUND_WAIT_SEC = 60
GEMINI_BUSY_STREAK = 3  # 連続でこの回数混雑したら、その巡は切り上げて待つ
GEMINI_TIME_BUDGET_SEC = 12 * 60

# Claude(有料)に使う1回の実行あたりの上限額(円・概算)
MAX_CLAUDE_COST_JPY = float(os.environ.get("MAX_CLAUDE_COST_JPY") or "20")

# $ / 1M tokens (input, output) — https://docs.claude.com/ の価格表を参照
PRICE_TABLE_USD = {
    "claude-haiku-4-5-20251001": (1.0, 5.0),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-sonnet-5": (2.0, 10.0),
}
# 為替は概算の固定レート(厳密なリアルタイムレートは取得していない)
USD_JPY_RATE = 150.0


REPORT_STATE = "last_report.json"
BUTTON_HINT = "🗑️ 下のボタンを1回押すと、その銘柄を一生非表示にします"


def process_commands(client: DiscordClient, channel_id: str):
    state = storage.load("last_message_id.json", {"id": None})
    messages = client.get_messages_after(channel_id, state.get("id"))
    if not messages:
        return
    for msg in messages:
        state["id"] = msg["id"]
        if msg.get("author", {}).get("bot"):
            continue
        reply = commands.handle_command(msg.get("content", ""))
        if reply:
            client.send_message(channel_id, reply)
    storage.save("last_message_id.json", state)


def mute_buttons(code: str) -> list:
    """銘柄ごとの「1か月/3か月/一生 非表示」ボタン。クリックはworker/(Cloudflare Worker)が受け取る。"""
    return [{
        "type": 1,
        "components": [
            {"type": 2, "style": 2, "label": "1か月非表示", "custom_id": f"mute:30:{code}"},
            {"type": 2, "style": 2, "label": "3か月非表示", "custom_id": f"mute:90:{code}"},
            {"type": 2, "style": 4, "label": "一生非表示", "custom_id": f"mute:perm:{code}"},
        ],
    }]


def claude_cost_jpy(usage) -> float:
    # 価格表にないモデルは高めに見積もり、上限が効かなくなるのを防ぐ
    price_in, price_out = PRICE_TABLE_USD.get(CLAUDE_MODEL, (5.0, 25.0))
    cost_usd = (
        usage["input_tokens"] / 1_000_000 * price_in
        + usage["output_tokens"] / 1_000_000 * price_out
    )
    return cost_usd * USD_JPY_RATE


def summarize_with_gemini(targets, cutoff):
    """無料のGeminiで要約する。戻り値: (要約できた件数, 使えなかった理由)"""
    if not os.environ.get("GEMINI_API_KEY"):
        return 0, "Geminiキー未設定"
    started = time.time()
    last_call = 0.0
    done = 0
    reason = ""
    pending = list(targets)
    for round_no in range(GEMINI_ROUNDS):
        if round_no:
            if time.time() - started + GEMINI_ROUND_WAIT_SEC > GEMINI_TIME_BUDGET_SEC:
                break
            time.sleep(GEMINI_ROUND_WAIT_SEC)
        retry = []
        streak = 0
        for i, s in enumerate(pending):
            if streak >= GEMINI_BUSY_STREAK or time.time() - started > GEMINI_TIME_BUDGET_SEC:
                retry += pending[i:]
                break
            wait = GEMINI_INTERVAL_SEC - (time.time() - last_call)
            if wait > 0:
                time.sleep(wait)
            last_call = time.time()
            try:
                s["bbs_summary"] = research.summarize_bbs_gemini(
                    s["code"], s["name"], s["change_pct"], s["bbs_posts"], cutoff
                )
                done += 1
                streak = 0
            except research.GeminiUnavailable as e:
                print(f"[main] Gemini unavailable for {s['code']} ({e.kind}): {e}")
                if e.kind == "quota":
                    return done, "Gemini無料枠切れ"
                if e.kind == "busy":
                    reason = "Gemini混雑"
                    streak += 1
                    retry.append(s)
                else:
                    reason = reason or "Geminiエラー"
        pending = retry
        if not pending:
            break
    return done, reason


def summarize_with_claude(targets, cutoff):
    """Geminiで要約できなかった分だけClaudeで要約する。戻り値: (件数, usage, 使えなかった理由)"""
    usage_total = {"input_tokens": 0, "output_tokens": 0}
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return 0, usage_total, "Claudeキー未設定"
    calls = 0
    reason = ""
    for s in targets:
        if calls >= MAX_CLAUDE_CALLS or claude_cost_jpy(usage_total) >= MAX_CLAUDE_COST_JPY:
            return calls, usage_total, "Claude上限額に到達"
        try:
            summary, usage = research.summarize_bbs(
                s["code"], s["name"], s["change_pct"],
                research.trim_posts_for_claude(s["bbs_posts"]), cutoff, model=CLAUDE_MODEL,
            )
        except Exception as e:
            print(f"[main] Claude summarize failed for {s['code']}: {e}")
            if "credit balance" in str(e):
                return calls, usage_total, "Claude残高不足"  # 残りも必ず失敗するので打ち切る
            reason = "Claudeエラー"
            continue
        calls += 1
        for k in usage_total:
            usage_total[k] += usage[k]
        if summary:
            s["bbs_summary"] = summary
    return calls, usage_total, reason


def build_report(shown, muted_count, total_found, cost_line=None, warnings=()):
    """1投稿分の (見出し, 銘柄ごとのブロック, 末尾) を返す。"""
    now_str = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    header = (
        f"**📈 本日の値上がり率+{THRESHOLD_PCT:.0f}%以上 検知**（{now_str} JST時点）\n"
        f"検知: {total_found}件 / 表示: {len(shown)}件"
        + (f" / ミュート銘柄で非表示: {muted_count}件" if muted_count else "")
        + ("\n🗣️=掲示板まとめ　📰=株探コメント" if shown else "")
    )
    if not shown:
        header += "\n\n該当する銘柄はありませんでした。"
    blocks = [
        f"**{s['code']} {s['name']}**  **+{s['change_pct']:.1f}%**  ({s['price']}円)\n"
        f"🗣️ {s['bbs_summary']}"
        + (f"\n📰 {s['kabutan_comment']}" if s["kabutan_comment"] != "記載なし" else "")
        for s in shown
    ]
    footer = [cost_line] if cost_line else []
    footer += [f"⚠️ {w}" for w in warnings]
    return header, blocks, "\n".join(footer)


def report_buttons(stocks) -> list:
    """
    非表示ボタンの行(1行5個まで)。5銘柄以内なら期間も選べる3つ、それより多い日は
    1銘柄1個の「押すと一生非表示」にする。
    """
    if len(stocks) <= 5:
        rows = []
        for s in stocks:
            row = mute_buttons(s["code"])[0]
            for button in row["components"]:
                button["label"] = f"{s['code']} {button['label']}"
            rows.append(row)
        return rows
    buttons = [{"type": 2, "style": 2, "custom_id": f"mute:perm:{s['code']}",
                "label": f"✕ {s['code']} {unicodedata.normalize('NFKC', s['name'])[:8]}".strip()} for s in stocks]
    return [{"type": 1, "components": buttons[i:i + 5]} for i in range(0, len(buttons), 5)]


def add_buttons_to_last_report(client, channel_id):
    """投稿済みの最新の急騰分析に、あとから非表示ボタンを付ける(新しい通知は鳴らさない)。"""
    reports = [m for m in client.get_messages_after(channel_id, None)
               if m.get("author", {}).get("bot") and m.get("embeds") and "本日の値上がり率" in m.get("content", "")]
    if not reports:
        raise SystemExit("ボタンを付ける投稿が見つかりません")
    last = reports[-1]
    text = "\n".join(e.get("description", "") for e in last["embeds"])
    mutes = commands.load_active_mute_codes()
    stocks = [{"code": c, "name": n} for c, n in re.findall(r"^\*\*(\w{4}) (.+?)\*\*", text, re.M) if c not in mutes]
    content = re.sub(r"\n非表示にするには: .*", "\n" + BUTTON_HINT, last["content"])
    print(f"[main] {last['id']} に {len(stocks)}銘柄のボタンを付けます")
    if not stocks or not client.add_buttons(channel_id, last["id"], content, report_buttons(stocks)):
        raise SystemExit("ボタンを付けられませんでした")


def main():
    token = os.environ["DISCORD_BOT_TOKEN"]
    channel_id = os.environ["CHANNEL_ID"]
    dry_run = os.environ.get("DRY_RUN", "").lower() == "true"

    now = datetime.now(JST)
    today = now.date().isoformat()
    last_try = dry_run or now.hour >= 17
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        # GitHubの予約実行は何時間も遅れることがある。夜中や翌朝に届いた予備の回では投稿しない
        if not 16 <= now.hour <= 20:
            print(f"[main] 予備の回が遅れて{now:%H:%M}に動いたため、何もしません")
            return
        last = storage.load(REPORT_STATE, {})
        if last.get("date") == today and last.get("time", "") >= "15:30":
            print("[main] 今日の分は投稿済みのため、予備の回は何もしません")
            return

    client = DiscordClient(token)
    if os.environ.get("ADD_BUTTONS", "").lower() == "true":
        add_buttons_to_last_report(client, channel_id)
        return

    # 1. コマンド処理を先に行う(ミュート設定を直後の判定に反映させるため)
    process_commands(client, channel_id)

    mute_codes = commands.load_active_mute_codes()  # 期限切れは自動で間引かれる

    # 2. 値上がり率ランキングを取得
    surges = yahoo_stocks.get_surge_list(THRESHOLD_PCT)
    if surges is None:
        if last_try and not dry_run:
            client.send_message(channel_id, "⚠️ 本日の急騰分析は、Yahoo!ファイナンスの障害のため作れませんでした。")
            storage.save(REPORT_STATE, {"date": today, "time": f"{now:%H:%M}"})
        raise SystemExit("値上がり率ランキングを取得できませんでした" + ("" if last_try else "(後の回でやり直します)"))
    total_found = len(surges)

    # 3. ミュート銘柄を除外
    surges = [s for s in surges if s["code"] not in mute_codes]
    muted_count = total_found - len(surges)

    # 4. 株探「本日のランキング」記事の個別コメントをまとめて取得(全銘柄で共通の1記事)
    kabutan_comments = yahoo_stocks.fetch_kabutan_ranking_comments(
        [s["code"] for s in surges[:5]]
    )

    bbs_cutoff = research.previous_business_day_1530()

    # 5. 各銘柄の前営業日15:30以降の掲示板投稿を集め、声をまとめる
    for s in surges:
        s["bbs_posts"] = research.get_yahoo_bbs(s["code"], bbs_cutoff)
        s["bbs_summary"] = None
    missing = sum(1 for s in surges if s["bbs_posts"] is None)
    if missing * 2 > len(surges) and not last_try:
        raise SystemExit(f"Yahoo!の障害で{len(surges)}件中{missing}件を取得できないため、投稿せず後の回でやり直します")
    for s in surges:
        s["kabutan_comment"] = (
            kabutan_comments.get(s["code"]) or yahoo_stocks.headline_comment(s["code"], s["name"]) or "記載なし"
        )

    targets = [s for s in surges if s["bbs_posts"]]  # 投稿ゼロの銘柄にはAIを使わない
    gemini_calls, gemini_reason = summarize_with_gemini(targets, bbs_cutoff)
    rest = [s for s in targets if not s["bbs_summary"]]
    claude_calls, usage, claude_reason = summarize_with_claude(rest, bbs_cutoff) if rest else (0, None, "")

    reason = "・".join(r for r in (gemini_reason, claude_reason) if r)
    for s in surges:
        if not s["bbs_summary"]:
            s["bbs_summary"] = research.fallback_bbs_summary(s["bbs_posts"], reason)
    shown = surges

    warnings = []
    if surges and not kabutan_comments:
        warnings.append("株探のランキング記事を読み取れませんでした（記事未配信か、ページの形式変更）")
    unfetched = sum(1 for s in surges if s["bbs_posts"] is None)
    if unfetched:
        warnings.append(f"掲示板 {unfetched}件のページを取得できませんでした（Yahoo!側の応答エラー）")
    failed = sum(1 for s in targets if s["bbs_summary"].startswith("(要約できず"))
    if failed:
        warnings.append(f"掲示板まとめ {failed}件を要約できませんでした（{reason or '原因不明'}）")

    cost_line = None
    if claude_calls or gemini_calls:
        cost_jpy = claude_cost_jpy(usage) if usage else 0.0
        cost_line = (
            f"💰 本日のAI判定コスト: 約{cost_jpy:.1f}円 "
            f"(Gemini無料枠 {gemini_calls}件 / Claude {claude_calls}件)"
        )

    header, blocks, footer = build_report(shown, muted_count, total_found, cost_line, warnings)
    print("\n---\n".join([header, *blocks, footer]))
    if not dry_run:
        buttons = report_buttons(shown)
        if len(shown) > 5:
            footer = "\n".join(x for x in (footer, BUTTON_HINT) if x)
        if not client.send_report(channel_id, header, blocks, footer, buttons):
            raise SystemExit("Discordへの投稿に失敗しました")
        storage.save(REPORT_STATE, {"date": today, "time": f"{now:%H:%M}"})


if __name__ == "__main__":
    main()
