"""
Discordの「Botトークン」を使ってREST APIを直接叩くための薄いラッパー。
常時接続(WebSocket)は使わず、GitHub Actionsの実行中だけ通信して終了する。
"""
from __future__ import annotations

import json
import os
import time

import requests

API_BASE = "https://discord.com/api/v10"


class DiscordClient:
    def __init__(self, token: str | None = None):
        self.token = token or os.environ["DISCORD_BOT_TOKEN"]
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bot {self.token}",
            "Content-Type": "application/json",
        })

    def _request(self, method: str, path: str, **kwargs):
        url = f"{API_BASE}{path}"
        for attempt in range(3):
            resp = self.session.request(method, url, timeout=20, **kwargs)
            if resp.status_code == 429:
                retry_after = resp.json().get("retry_after", 1)
                print(f"[discord] rate limited, waiting {retry_after}s")
                time.sleep(float(retry_after) + 0.5)
                continue
            if resp.status_code >= 400:
                print(f"[discord] ERROR {method} {path} -> {resp.status_code} {resp.text[:300]}")
            return resp
        return resp

    def get_messages_after(self, channel_id: str, after_id: str | None, limit: int = 50):
        """
        after_id より新しいメッセージを古い順に取得する。
        (Discord APIは新しい順にしか返さないため、こちらで並び替える)
        """
        params = {"limit": limit}
        if after_id:
            params["after"] = after_id
        resp = self._request("GET", f"/channels/{channel_id}/messages", params=params)
        if resp.status_code != 200:
            return []
        messages = resp.json()
        messages.sort(key=lambda m: int(m["id"]))
        return messages

    def send_message(self, channel_id: str, content: str, components: list | None = None):
        """
        Discordの1メッセージは2000文字までなので、長い場合は分割して送る。
        componentsを指定した場合(ボタン等)は、分割した最後のメッセージにだけ付ける。
        """
        chunks = _split_message(content)
        for i, chunk in enumerate(chunks):
            payload = {"content": chunk}
            if components and i == len(chunks) - 1:
                payload["components"] = components
            self._request("POST", f"/channels/{channel_id}/messages", json=payload)


    def send_report(self, channel_id: str, header: str, blocks: list, footer: str = "",
                    components: list | None = None, silent: bool = False) -> bool:
        """
        見出し+銘柄ごとのブロックを、必ず1投稿で送る。送れたらTrue。
        ボタンが25個を超える日だけ、残りのボタンを通知音なしの投稿で下に続ける。
        長い日は各ブロックの長い行を縮めて収め、全文をテキストファイルで添付する。
        """
        shown, shortened = fit_blocks(blocks, EMBED_TOTAL)
        payload = {"content": "\n".join(x for x in (header, footer) if x)[:2000],
                   "embeds": [{"description": d} for d in pack(shown)]}
        if components:
            payload["components"] = components[:MAX_ROWS]
        if silent:
            payload["flags"] = SILENT
        path = f"/channels/{channel_id}/messages"
        resp = None
        if shortened:
            full = "\n\n".join([header, *blocks, footer]).replace("**", "")
            resp = self._request(
                "POST", path, headers={"Content-Type": None},
                data={"payload_json": json.dumps(payload, ensure_ascii=False)},
                files={"files[0]": ("zenbun.txt", ("\ufeff" + full).encode("utf-8"), "text/plain")},
            )
        if resp is None or resp.status_code == 403:  # 添付の権限が無ければ本文だけ送る
            resp = self._request("POST", path, json=payload)
        if resp.status_code >= 400:
            return False
        sent = resp.json()
        if blocks and not sent.get("embeds"):
            # 埋め込みの権限が無いと中身が消えるので、同じ投稿を通常の文字に書き換える
            print("[discord] WARN 埋め込みが表示されないため通常の文字に切り替え")
            text = "\n\n".join([payload["content"], *fit_blocks(blocks, 1950 - len(payload["content"]))[0]])
            resp = self._request("PATCH", f"{path}/{sent['id']}", json={"content": text[:2000]})
            if resp.status_code >= 400:
                return False
        self._send_more_buttons(channel_id, components)
        return True

    def _send_more_buttons(self, channel_id: str, components: list | None):
        """1投稿に入りきらないボタンを、通知音なしの投稿で続ける。失敗しても本文は届いているので続行する。"""
        for i in range(MAX_ROWS, len(components or []), MAX_ROWS):
            self._request("POST", f"/channels/{channel_id}/messages", json={
                "content": "🗑️ 非表示ボタンのつづき", "components": components[i:i + MAX_ROWS], "flags": SILENT})

    def add_buttons(self, channel_id: str, message_id: str, content: str, components: list) -> bool:
        """投稿済みのメッセージを書き換えてボタンを付ける。"""
        resp = self._request("PATCH", f"/channels/{channel_id}/messages/{message_id}",
                             json={"content": content[:2000], "components": components[:MAX_ROWS]})
        if resp.status_code >= 400:
            return False
        self._send_more_buttons(channel_id, components)
        return True


MAX_ROWS = 5   # Discordの上限は1投稿5行(1行5個)
SILENT = 4096  # 通知を鳴らさない投稿の印


EMBED_TOTAL = 5800  # Discordの上限は1投稿の埋め込み合計6000文字
EMBED_EACH = 4000


def fit_blocks(blocks: list, limit: int):
    """合計がlimitに収まるよう各行を縮める。戻り値: (ブロック, 縮めたか)"""
    def size(bs):
        return sum(len(b) + 2 for b in bs)

    def cut(width):
        return ["\n".join(ln if len(ln) <= width or ln.startswith(("**", "http")) else ln[:width - 1] + "…"
                          for ln in b.split("\n")) for b in blocks]

    if size(blocks) <= limit and all(len(b) <= EMBED_EACH for b in blocks):
        return list(blocks), False
    for width in range(400, 19, -5):
        out = cut(width)
        if size(out) <= limit:
            return out, True
    out = cut(20)
    kept = []
    for b in out:
        if size(kept) + len(b) + 2 > limit - 30:
            break
        kept.append(b)
    return kept + [f"ほか{len(out) - len(kept)}件"], True


def pack(blocks: list) -> list[str]:
    """ブロックを埋め込みの上限ごとにまとめる。"""
    out = []
    for b in blocks:
        if out and len(out[-1]) + len(b) + 2 <= EMBED_EACH:
            out[-1] += "\n\n" + b
        else:
            out.append(b)
    return out


def _split_message(content: str, limit: int = 1900) -> list[str]:
    if len(content) <= limit:
        return [content]
    lines = content.split("\n")
    chunks = []
    current = ""
    for line in lines:
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks
