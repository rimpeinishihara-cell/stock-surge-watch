"""急騰分析の一覧を画像(PNG)にする。1投稿に添付できるよう最大10枚に収める。"""
import io
import math
import os

from PIL import Image, ImageDraw, ImageFont

FONTS = {
    "regular": ["/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "C:/Windows/Fonts/YuGothM.ttc"],
    "bold": ["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", "C:/Windows/Fonts/YuGothB.ttc"],
}
WIDTH = 1200
PAD = 40
CARD_PAD = 28
GAP = 20
LINE = 1.5
MAX_IMAGES = 10
PER_IMAGE = 6  # スマホで開いたときに読める枚数の目安

BG, CARD = "#14161b", "#1f232b"
TEXT, SUB, UP, LABEL = "#eceef2", "#a3abb8", "#ff6b6b", "#7fb2ff"
NO_HEAD = "、。，．,.)）」』】〉》！？!?ーぁぃぅぇぉっゃゅょァィゥェォッャュョ%％"


def font(kind, size):
    for path in FONTS[kind]:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    raise RuntimeError("日本語フォントが見つかりません")


def wrap(text, f, width):
    """文字単位で折り返す(句読点や閉じかっこは行頭に置かない)。"""
    lines, cur = [], ""
    for ch in " ".join(str(text).split()):
        if f.getlength(cur + ch) <= width or not cur:
            cur += ch
        elif ch in NO_HEAD:
            lines.append(cur[:-1])
            cur = cur[-1] + ch
        else:
            lines.append(cur)
            cur = ch.lstrip()
    return lines + [cur] if cur else lines


def render(title, stocks):
    """stocks: [{code, name, change_pct, price, bbs_summary, kabutan_comment}] → [PNGのbytes]"""
    f_title, f_name, f_pct = font("bold", 38), font("bold", 34), font("bold", 40)
    f_label, f_body = font("bold", 22), font("regular", 27)
    inner = WIDTH - 2 * PAD - 2 * CARD_PAD
    line_h = int(27 * LINE)

    cards = []
    for s in stocks:
        parts = [(label, wrap(text, f_body, inner)) for label, text in
                 (("掲示板まとめ", s["bbs_summary"]), ("株探コメント", s["kabutan_comment"]))]
        height = CARD_PAD * 2 + 58 + sum(40 + line_h * len(ls) + 8 for _, ls in parts)
        cards.append((s, parts, height))

    per = max(PER_IMAGE, math.ceil(len(cards) / MAX_IMAGES))
    pages = [cards[i:i + per] for i in range(0, len(cards), per)]
    out = []
    for no, page in enumerate(pages, 1):
        head = 110
        img = Image.new("RGB", (WIDTH, head + sum(h + GAP for *_, h in page) + PAD - GAP), BG)
        d = ImageDraw.Draw(img)
        d.text((PAD, 34), title, font=f_title, fill=TEXT)
        if len(pages) > 1:
            d.text((WIDTH - PAD, 44), f"{no}/{len(pages)}", font=f_body, fill=SUB, anchor="ra")
        y = head
        for s, parts, h in page:
            d.rounded_rectangle((PAD, y, WIDTH - PAD, y + h), 16, fill=CARD)
            x, ty, right = PAD + CARD_PAD, y + CARD_PAD, WIDTH - PAD - CARD_PAD
            pct, price = f"+{s['change_pct']:.1f}%", f"{s['price']}円"
            d.text((right, ty - 4), pct, font=f_pct, fill=UP, anchor="ra")
            price_right = right - f_pct.getlength(pct) - 20
            d.text((price_right, ty + 6), price, font=f_body, fill=SUB, anchor="ra")
            room = price_right - f_body.getlength(price) - 24 - x
            name = f"{s['code']}  {s['name']}"
            while f_name.getlength(name) > room:
                name = name[:-2] + "…"
            d.text((x, ty), name, font=f_name, fill=TEXT)
            ty += 58
            for label, lines in parts:
                d.text((x, ty + 6), label, font=f_label, fill=LABEL)
                ty += 40
                for ln in lines:
                    d.text((x, ty), ln, font=f_body, fill=TEXT)
                    ty += line_h
                ty += 8
            y += h + GAP
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        out.append(buf.getvalue())
    return out
