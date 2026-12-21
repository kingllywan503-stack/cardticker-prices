# -*- coding: utf-8 -*-
"""gen_art.py —— 把 art_src/<code>.png 预渲染成固件可直接 blit 的 RGB565 二进制。

输出 art/<code>.bin（小端 uint16，先大卡后缩略图）：
  138*192 = 26496 px  首页大卡（object-fit:cover + 圆角8，合成 #FFF398）
  40*54   = 2160  px  价格页缩略图（圆角3，合成 #121514）
  合计 (26496+2160)*2 = 57312 字节

渲染前会先裁掉源图四周近黑边（SNKRDUNK 自动抓取的主图常是 1000x1000 黑底图），
避免缩略图/大卡四周出现黑框。

新增卡牌：把 PNG 放进 art_src/（文件名 = cards.json 里的 code），跑一次本脚本即可，
不需要重新编译固件（板子会从云端下载这个 bin）。
"""
import struct
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
SRC = HERE / "art_src"
OUT = HERE / "art"

HOME_BG = (255, 243, 152)    # #FFF398
PRICE_BG = (18, 21, 20)      # #121514
ART_W, ART_H, ART_R = 138, 192, 8
THUMB_W, THUMB_H, THUMB_R = 40, 54, 3
SS = 4
BLOB_BYTES = (ART_W * ART_H + THUMB_W * THUMB_H) * 2


def rgb565(r, g, b):
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def rounded_mask(w, h, radius):
    big = Image.new("L", (w * SS, h * SS), 0)
    d = ImageDraw.Draw(big)
    d.rounded_rectangle((0, 0, w * SS - 1, h * SS - 1), radius=radius * SS, fill=255)
    return big.resize((w, h), Image.Resampling.LANCZOS)


def trim_black_border(im, thresh=16):
    """裁掉四周近黑边（保留 card 本体）。没有明显黑边时原样返回 RGB 图。"""
    rgb = im.convert("RGB")
    w, h = rgb.size
    gray = rgb.convert("L").point(lambda p: 255 if p > thresh else 0)
    bbox = gray.getbbox()
    if not bbox:
        return rgb
    l, t, r, b = bbox
    if (r - l) < w * 0.35 or (b - t) < h * 0.35:
        return rgb
    if l == 0 and t == 0 and r == w and b == h:
        return rgb
    pad = 2
    l = max(0, l - pad)
    t = max(0, t - pad)
    r = min(w, r + pad)
    b = min(h, b + pad)
    return rgb.crop((l, t, r, b))


def cover_fit(im, w, h):
    im = im.convert("RGBA")
    sw, sh = im.size
    scale = max(w / sw, h / sh)
    nw, nh = max(w, round(sw * scale)), max(h, round(sh * scale))
    im2 = im.resize((nw, nh), Image.Resampling.LANCZOS)
    left, top = (nw - w) // 2, (nh - h) // 2
    return im2.crop((left, top, left + w, top + h))


def card_to_u16(img, w, h, radius, bg):
    fit = cover_fit(img, w, h)
    mask = rounded_mask(w, h, radius)
    canvas = Image.new("RGBA", (w, h), bg + (255,))
    canvas.paste(fit.convert("RGB"), (0, 0), mask)
    return [rgb565(r, g, b) for (r, g, b, a) in canvas.getdata()]


def build_blob(png_path):
    src = trim_black_border(Image.open(png_path))
    art = card_to_u16(src, ART_W, ART_H, ART_R, HOME_BG)
    thumb = card_to_u16(src, THUMB_W, THUMB_H, THUMB_R, PRICE_BG)
    return struct.pack("<%dH" % (len(art) + len(thumb)), *(art + thumb))


def main(codes=None):
    OUT.mkdir(exist_ok=True)
    files = sorted(SRC.glob("*.png"))
    if codes:
        files = [f for f in files if f.stem in codes]
    for f in files:
        blob = build_blob(f)
        assert len(blob) == BLOB_BYTES, (f, len(blob))
        dst = OUT / (f.stem + ".bin")
        dst.write_bytes(blob)
        print("  %-12s -> %s (%d B)" % (f.stem, dst.name, len(blob)))
    if not files:
        print("[提示] art_src/ 里没有 PNG")


if __name__ == "__main__":
    main()
