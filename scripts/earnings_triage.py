"""
決算が集中する日に、EDINET DBの1日100回の枠を有望な会社から使うための下見。
Yahoo!ファイナンスの「決算」ページ(発表の翌営業日には載る)から、売上高と営業利益の
前年比(累計)を読み、条件を満たしえない会社を外し、残りを有望な順に並べる。
ここでは候補を選ぶだけで、最終判定は必ずEDINET DBの数値で行う。
"""
import html
import re

SALES = r"(?:売上高|売上収益|営業収益|経常収益|収益)"
OP = r"(?:営業利益|事業利益)"
OTHER = r"売上高|売上収益|営業収益|経常収益|売上総利益|営業利益|事業利益|経常利益|税引前|純利益|損失|。"
RATE = re.compile(r"([\d,]+(?:\.\d+)?)\s*[%％]\s*(増|減|上昇|低下|の増|の減|の大幅増)|([\d.]+)倍")
UNKNOWN = 50.0  # 読めない会社は中くらいの順番にする


def to_text(page):
    t = re.sub(r"(?s)<(script|style).*?</\1>", "", page)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))


def _rate(text, name):
    """「営業利益は前年同期比12.3%増」などから増減率を読む。複数あれば高い方(見落とし防止)。"""
    out = []
    for m in re.finditer(name, text):
        if text[m.end():m.end() + 1] == "率":  # 営業利益率は別物
            continue
        rest = text[m.end():m.end() + 70]
        cut = re.search(OTHER, rest)
        r = RATE.search(rest[:cut.start()] if cut else rest)
        if r and r.group(3):
            out.append((float(r.group(3)) - 1) * 100)
        elif r:
            v = float(r.group(1).replace(",", ""))
            out.append(-v if "減" in r.group(2) or r.group(2) == "低下" else v)
    return max(out) if out else None


def parse(page, date):
    """dateに発表された決算の (種類, 売上高の前年比, 営業利益の前年比)。まだ載っていなければNone。"""
    text = to_text(page)
    m = re.search(r"月期\s*(第[１-３1-3]四半期|通期|中間期)?[^。]{0,40}?決算短信の要約\s*発表日：\s*(\d+)年(\d+)月(\d+)日", text)
    if not m or "%s-%02d-%02d" % (m.group(2), int(m.group(3)), int(m.group(4))) != date:
        return None
    body = text[m.end():]
    end = body.find("貸借対照表の変化")  # この後ろには来期の予想の増減率が出てくるので読まない
    body = body[:end if end > 0 else 1200]
    q = (m.group(1) or "").translate(str.maketrans("１２３", "123"))
    kind = {"第1": 1, "第2": 2, "第3": 3, "中間": 2}.get(q[:2], 4)
    op = _rate(body, OP)
    if op is None and re.search(r"営業損失[^。]{0,60}拡大", body):
        op = -100.0  # 赤字の拡大。赤字の縮小や黒字転換は増益にあたるのでNone(要確認)のまま
    return kind, _rate(body, SALES), op


def score(info):
    """有望さ。Noneなら条件を満たしえないので調べない。丸めや表記ゆれを見込んで基準は緩めにする。"""
    if info is None:
        return UNKNOWN
    kind, sales, op = info
    if kind == 4 and op is not None and op < 20:       # 条件: 通期営業利益 +30%以上
        return None
    if kind == 1 and ((sales is not None and sales < 12)  # 1Qは累計=四半期。条件: +20% / +100%
                      or (op is not None and op < 70)):
        return None
    s = 20 if sales is None else max(-40, min(sales, 60))
    o = 120 if op is None else max(-60, min(op, 200))  # 黒字転換などは率が出ないが、該当することが多い
    return s + o / 4 + 20
