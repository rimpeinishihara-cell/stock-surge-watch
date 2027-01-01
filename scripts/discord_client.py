"""
Discordの「Botトークン」を使ってREST APIを直接叩くための薄いラッパー。
常時接続(WebSocket)は使わず、GitHub Actionsの実行中だけ通信して終了する。
"""
from __future__ import annotations

import json
import os
import time
import uuid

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
        """
        返事が来ない・Discord側の一時的なエラーのときは、少し待って送り直す。
        最後まで駄目なら例外にせず、status_codeが400以上の応答を返す。
        """
        url = f"{API_BASE}{path}"
        resp = None
        for wait in (*RETRY_WAITS, None):
            try:
                resp = self.session.request(method, url, timeout=20, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as e:
                resp = requests.Response()
                resp.status_code = 599
                resp._content = type(e).__name__.encode()
            if resp.status_code == 429:
                wait = None if wait is None else float(resp.json().get("retry_after", 1)) + 0.5
            elif resp.status_code < 500:
                break
            if wait is not None:
                print(f"[discord] {method} {resp.status_code} のため{wait}秒後に送り直し")
                time.sleep(wait)
        if resp.status_code >= 400:
            print(f"[discord] ERROR {method} {path} -> {resp.status_code} {resp.text[:300]}")
        return resp

    def _post(self, path: str, payload: dict, files: dict | None = None):
        """
        新しい投稿を送る。投稿ごとに固有の番号(nonce)を付けるので、実は届いていた投稿を
        送り直しても、Discord側が同じものと見分けて2つ目を作らない。
        """
        payload = {**payload, "nonce": uuid.uuid4().hex[:24], "enforce_nonce": True}
        if files:
            return self._request("POST", path, headers={"Content-Type": None}, files=files,
                                 data={"payload_json": json.dumps(payload, ensure_ascii=False)})
        return self._request("POST", path, json=payload)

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
            self._post(f"/channels/{channel_id}/messages", payload)


    def send_report(self, channel_id: str, header: str, blocks: list, footer: str = "",
                    buttons: list | None = None) -> bool:
        """
        見出し+銘柄ごとのブロックを、必ず1投稿で送る。送れたらTrue。
        buttons(銘柄ごとのボタンの行)があるときは、各銘柄のすぐ下に置く形で送る(send_stocks)。
        長い日は各ブロックの長い行を縮めて収め、全文をテキストファイルで添付する。
        """
        if buttons:
            return self.send_stocks(channel_id, "\n".join(x for x in (header, footer) if x), blocks, buttons)
        shown, shortened = fit_blocks(blocks, EMBED_TOTAL)
        payload = {"content": "\n".join(x for x in (header, footer) if x)[:2000],
                   "embeds": [{"description": d} for d in pack(shown)]}
        path = f"/channels/{channel_id}/messages"
        resp = None
        if shortened:
            full = "\n\n".join([header, *blocks, footer]).replace("**", "")
            resp = self._post(path, payload, {"files[0]": ("zenbun.txt", ("\ufeff" + full).encode("utf-8"), "text/plain")})
        if resp is None or resp.status_code == 403:  # 添付の権限が無ければ本文だけ送る
            resp = self._post(path, payload)
        if resp.status_code >= 400:
            return False
        sent = resp.json()
        if blocks and not sent.get("embeds"):
            # 埋め込みの権限が無いと中身が消えるので、同じ投稿を通常の文字に書き換える
            print("[discord] WARN 埋め込みが表示されないため通常の文字に切り替え")
            text = "\n\n".join([payload["content"], *fit_blocks(blocks, 1950 - len(payload["content"]))[0]])
            resp = self._request("PATCH", f"{path}/{sent['id']}", json={"content": text[:2000]})
            return resp.status_code < 400
        return True

    def send_stocks(self, channel_id: str, header: str, blocks: list, buttons: list, edit_id: str | None = None) -> bool:
        """
        「銘柄の文章→その銘柄のボタン」を上から順に並べて送る。
        1投稿の部品は40個まで(1銘柄で5個使う)なので8銘柄ごとに分け、通知が鳴るのは最初の投稿だけにする。
        edit_idを渡すと、最初の投稿は新規ではなくその投稿の書き換えになる。
        """
        path = f"/channels/{channel_id}/messages"
        pairs = list(zip(blocks, buttons, strict=True))
        pages = [pairs[:STOCKS_PER_POST - 1]]  # 1投稿目は見出しの分だけ少ない
        pages += [pairs[i:i + STOCKS_PER_POST] for i in range(STOCKS_PER_POST - 1, len(pairs), STOCKS_PER_POST)]
        for n, page in enumerate(pages):
            head = header[:1500] if n == 0 else ""
            texts, _ = fit_blocks([b for b, _ in page], V2_TEXT - len(head))
            parts = [{"type": 10, "content": head}] if head else []
            for text, (_, row) in zip(texts, page):
                parts += [{"type": 10, "content": text}, row]
            payload = {"flags": V2 | (SILENT if n else 0), "components": parts}
            if n == 0 and edit_id:
                resp = self._request("PATCH", f"{path}/{edit_id}",
                                     json={**payload, "content": None, "embeds": []})
            else:
                resp = self._post(path, payload)
            if resp.status_code >= 400:
                if n == 0:
                    return False
                # 1投稿目は届いているので、全体のやり直し(二重通知)はしない
                print(f"::error::急騰などの投稿の{n + 1}件目を送れませんでした")
        return True

    def delete_message(self, channel_id: str, message_id: str):
        self._request("DELETE", f"/channels/{channel_id}/messages/{message_id}")


RETRY_WAITS = (3, 8, 15)  # 番号の照合は「数分間」だけなので、全体で2分以内に収める
STOCKS_PER_POST = 8
V2_TEXT = 3900  # 部品を並べる形式の文字数の上限は1投稿4000文字
V2 = 1 << 15    # 文章とボタンを自由に並べる形式(Components V2)の印
SILENT = 4096   # 通知を鳴らさない投稿の印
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
