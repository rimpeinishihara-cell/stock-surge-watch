"""取得元の健康診断。実行環境から各サイトが読めるかを調べて表示するだけで、投稿も保存もしない。"""
import re
import time

import requests

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "ja,en;q=0.9",
}
Y = "https://finance.yahoo.co.jp"
URLS = [
    f"{Y}/stocks/ranking/up?market=all",
    f"{Y}/quote/7203.T", f"{Y}/quote/7203.T/news", f"{Y}/quote/7203.T/forum",
    f"{Y}/quote/192A.T", f"{Y}/quote/192A.T/news", f"{Y}/quote/192A.T/forum",
    "https://minkabu.jp/stock/192A", "https://minkabu.jp/stock/192A/news",
    "https://www.jpx.co.jp/listing/event-schedules/financial-announcement/index.html",
    "https://edinetdb.jp/llms.txt",
]
SHOW = ("server", "via", "age", "x-cache", "retry-after", "content-type", "x-amzn-waf-action", "cf-ray")


def main():
    for no in range(3):
        if no:
            time.sleep(40)
        print(f"===== {no + 1}回目 {time.strftime('%H:%M:%S')} UTC")
        for url in URLS:
            time.sleep(1.5)
            started = time.time()
            try:
                r = requests.get(url, headers=HEADERS, timeout=20)
            except requests.RequestException as e:
                print(f"NG {type(e).__name__} {url}")
                continue
            r.encoding = "utf-8"
            print(f"{r.status_code} {len(r.text):>7}字 {time.time() - started:.1f}秒 {url}")
            if r.status_code != 200:
                print("   ", {k: v for k, v in r.headers.items() if k.lower() in SHOW})
                body = re.sub(r"<(script|style).*?</\1>|<[^>]+>", " ", r.text, flags=re.S)
                print("   ", re.sub(r"\s+", " ", body)[:400])


if __name__ == "__main__":
    main()
