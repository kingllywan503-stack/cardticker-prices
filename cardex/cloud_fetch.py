#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cloud_fetch.py —— Cardex 云端抓价（GitHub Actions 每 2 小时运行，也可本地手动跑）

读 cards.json -> 调 snkrdunk_card.py 抓 PSA10 行情(含 7 天曲线)
-> 最近四个自然日每日价(人民币/涨跌) -> cardex.txt（固件直接解析）
-> 调 gen_art.py 把 art_src/*.png 预渲染成 art/*.bin（板子免烧录下载卡图）

cardex.txt 每行格式（与 CardTicker 一致，固件同一套解析）：
  code|name|ask|date,cny,trend;date,cny,trend;date,cny,trend;date,cny,trend
  行内日期为北京时间(CST/UTC+8)的 MM-DD，trend: u涨 d跌 f平；# 开头为注释。
  切天按北京时间 00:00：曲线点（SNKRDUNK 以 JST 00:00 打点 = CST 前一日 23:00）
  的标签即"该日收盘"，当天那一列用当日最新成交/当前 PSA10 价补齐。

依赖：Python 标准库 + 同目录 snkrdunk_card.py；仅卡图生成需要 Pillow。
"""
import json
import subprocess
import sys
from pathlib import Path
from datetime import datetime, timezone, timedelta

HERE = Path(__file__).resolve().parent
JST = timezone(timedelta(hours=9))
CST = timezone(timedelta(hours=8))        # 数据切天基准：北京时间
FETCHER = HERE / "snkrdunk_card.py"
CARDS_CFG = HERE / "cards.json"
OUT = HERE / "cardex.txt"
RAW_DIR = HERE / "_raw"


def _now():
    return datetime.now(CST)


def _day(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, CST).strftime("%Y-%m-%d")


def _today():
    return _now().strftime("%Y-%m-%d")


def curve_days(d, rate):
    pts = (d.get("curve") or {}).get("points") or []
    by_day = {}
    for p in sorted(pts, key=lambda x: x["t"]):
        tms = p["t"] if p["t"] > 1e12 else p["t"] * 1000
        by_day[_day(tms)] = (tms, p["price"])
    days = sorted(by_day.values(), key=lambda x: x[0])[-4:]
    return [(_day(tms), round(price * rate)) for tms, price in days]


def today_point(d, rate):
    today = _today()
    best = None
    for t in (d.get("trades") or {}).get("items") or []:
        ts = t.get("ts") or 0
        if not ts or not t.get("price"):
            continue
        if _day(ts * 1000) == today and (best is None or ts > best[0]):
            best = (ts, t["price"])
    if best:
        return today, round(best[1] * rate)
    psa = (d.get("prices") or {}).get("psa10") or {}
    if psa.get("price"):
        return today, round(psa["price"] * rate)
    return None


def trade_days(d, rate):
    items = sorted((d.get("trades") or {}).get("items") or [], key=lambda x: x.get("ts") or 0)[-4:]
    out = []
    for t in items:
        ts = t.get("ts") or 0
        out.append((_day(ts * 1000) if ts else "----", round((t.get("price") or 0) * rate)))
    return out


def fill_gap(days, today):
    """曲线还没出昨日收盘点时，用前值平填缺失日，避免日期列跳天（如 12-20 直接跳 12-22）。"""
    if not days:
        return days
    out = list(days)
    d = datetime.strptime(out[-1][0], "%Y-%m-%d").date()
    end = datetime.strptime(today, "%Y-%m-%d").date()
    step = timedelta(days=1)
    d += step
    while d < end:
        out.append((d.strftime("%Y-%m-%d"), out[-1][1]))
        d += step
    return out


def build_line(card):
    code, sid, name = card["code"], int(card["id"]), card.get("name") or card["code"]
    out_json = RAW_DIR / ("price_%s.json" % code.replace("-", "_"))
    cmd = [sys.executable, str(FETCHER), str(sid), "--json", str(out_json),
           "--cny", "auto", "--range", "oneWeek"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120)
    except Exception as e:
        print("  %-9s [异常] %s" % (code, e), file=sys.stderr)
        return None
    if not out_json.exists():
        tail = ((r.stderr or "") + (r.stdout or ""))[-200:]
        print("  %-9s [抓取失败] %s" % (code, tail), file=sys.stderr)
        return None

    try:
        d = json.loads(out_json.read_text(encoding="utf-8"))
        rate = d["cny"]["rate"]
        psa = (d.get("prices") or {}).get("psa10") or {}
        ask = round((psa.get("price") or 0) * rate)
        days = curve_days(d, rate)
        if len(days) < 4:
            days = trade_days(d, rate)
        if not days or days[-1][0] != _today():
            tp = today_point(d, rate)
            if tp:
                days = fill_gap(days, tp[0]) + [tp]
        rows = []
        prev = None
        for day, cny in days:
            trend = "f"
            if prev is not None:
                trend = "u" if cny > prev else ("d" if cny < prev else "f")
            rows.append((day[5:] if len(day) == 10 else day, cny, trend))
            prev = cny
        while len(rows) < 4 and rows:
            rows.insert(0, (rows[0][0], rows[0][1], "f"))
        rows = rows[-4:]
        trs = ";".join("%s,%d,%c" % (dt, cny, tr) for dt, cny, tr in rows)
        print("  %-9s 挂单¥%-6d 成交 %s" % (code, ask, trs))
        return "%s|%s|%d|%s" % (code, name, ask, trs)
    except Exception as e:
        print("  %-9s [解析失败] %s" % (code, e), file=sys.stderr)
        return None


def ensure_art_src(cards):
    """art_src/<code>.png 缺失时，自动用 SNKRDUNK 商品主图补齐（后台加卡不用再手传 PNG）。
    主图 URL 来自 build_line() 写出的 _raw/price_<code>.json 的 card.image（cdn.snkrdunk.com webp）。
    主图常带黑底/黑边：下载后先裁掉近黑边再保存；已有 art_src 也会顺手清一次黑边。"""
    import urllib.request
    from io import BytesIO
    from gen_art import trim_black_border
    src_dir = HERE / "art_src"
    src_dir.mkdir(exist_ok=True)
    for c in cards:
        code = c["code"]
        png = src_dir / (code + ".png")
        if png.exists() and png.stat().st_size > 0:
            try:
                from PIL import Image
                old = Image.open(png)
                trimmed = trim_black_border(old)
                if trimmed.size != old.size:
                    trimmed.save(png)
                    print("  %-9s [裁黑边] %s %dx%d -> %dx%d" % (
                        code, png.name, old.width, old.height, trimmed.width, trimmed.height))
            except Exception as e:
                print("  %-9s [裁黑边跳过] %s" % (code, e), file=sys.stderr)
            continue
        j = RAW_DIR / ("price_%s.json" % code.replace("-", "_"))
        if not j.exists():
            print("  %-9s [无卡图] 缺少 %s，无法自动抓图" % (code, j.name), file=sys.stderr)
            continue
        try:
            d = json.loads(j.read_text(encoding="utf-8"))
            url = ((d.get("card") or {}).get("image") or "").strip()
            if not url:
                print("  %-9s [无卡图] price json 里没有 image" % code, file=sys.stderr)
                continue
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) CardexBot/1.0",
                "Referer": "https://snkrdunk.com/",
            })
            data = urllib.request.urlopen(req, timeout=30).read()
            from PIL import Image
            raw_im = Image.open(BytesIO(data))
            im = trim_black_border(raw_im)
            im.save(png)
            print("  %-9s [自动卡图] %s (%dx%d -> %dx%d, %d B)" % (
                code, png.name, raw_im.width, raw_im.height, im.width, im.height, png.stat().st_size))
        except Exception as e:
            print("  %-9s [自动卡图失败] %s" % (code, e), file=sys.stderr)


def main():
    RAW_DIR.mkdir(exist_ok=True)
    cfg = json.loads(CARDS_CFG.read_text(encoding="utf-8"))
    cards = cfg["cards"]
    print("Cardex 云端抓价：%d 张卡 —— %s\n" % (len(cards), ", ".join(c["code"] for c in cards)))

    old_lines = {}
    if OUT.exists():
        for ln in OUT.read_text(encoding="utf-8").splitlines():
            if ln and not ln.startswith("#") and "|" in ln:
                old_lines[ln.split("|")[0]] = ln.strip()

    new_lines = []
    for c in cards:
        line = build_line(c)
        if line is None:
            line = old_lines.get(c["code"])
            if line:
                print("  %-9s [沿用缓存]" % c["code"])
        if line:
            new_lines.append(line)

    stamp = datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
    header = "# Cardex 卡价数据 | 更新: %s | 数据源: SNKRDUNK PSA10 近四日" % stamp
    OUT.write_text(header + "\n" + "\n".join(new_lines) + "\n", encoding="utf-8")
    print("\n已写入 cardex.txt（%d 张卡）  %s" % (len(new_lines), stamp))

    # 卡图（有 Pillow 才生成；Actions 里会 pip install pillow）
    try:
        import gen_art
        print("\n自动补齐缺失卡图（SNKRDUNK 商品主图）：")
        ensure_art_src(cards)
        print("\n生成卡图 RGB565 bin：")
        gen_art.main()
    except ImportError:
        print("[跳过] 未安装 Pillow，卡图 bin 未更新（pip install pillow 后可生成）")


if __name__ == "__main__":
    main()
