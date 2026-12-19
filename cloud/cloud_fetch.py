#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cloud_fetch.py —— CardTicker 云端抓价（GitHub Actions 定时运行）

流程：
  读 cards.json -> 对每张卡调 snkrdunk_card.py 抓最新行情(JSON)
  -> 取 PSA10 价格曲线最近三个自然日的每日价(换算人民币、判涨跌)
  -> 生成 cards.txt（每行一张卡，格式与固件 NVS 完全一致）

输出 cards.txt 每行格式（固件可直接解析）：
  code|name|ask|date,cny,trend;date,cny,trend;date,cny,trend
注释行以 # 开头，固件解析时自动跳过。

依赖：仅 Python 标准库 + 同目录 snkrdunk_card.py（纯标准库，无 pip 依赖）
"""
import json
import subprocess
import sys
from pathlib import Path
from datetime import datetime, timezone, timedelta

HERE = Path(__file__).resolve().parent
JST = timezone(timedelta(hours=9))
FETCHER = HERE / "snkrdunk_card.py"
CARDS_CFG = HERE / "cards.json"
OUT = HERE / "cards.txt"
RAW_DIR = HERE / "_raw"


def curve_days(d, rate):
    """PSA10 价格曲线 -> 最近三个自然日 [(MM-DD, cny)]（旧->新），同日取最后一点。"""
    pts = (d.get("curve") or {}).get("points") or []
    by_day = {}
    for p in sorted(pts, key=lambda x: x["t"]):
        ts = p["t"] / 1000.0 if p["t"] > 1e12 else float(p["t"])
        day = datetime.fromtimestamp(ts, JST).strftime("%m-%d")
        by_day[day] = (ts, p["price"])
    days = sorted(by_day.values(), key=lambda x: x[0])[-3:]
    return [(datetime.fromtimestamp(ts, JST).strftime("%m-%d"), round(price * rate))
            for ts, price in days]


def trade_days(d, rate):
    """回退：PSA10 最近三笔成交 [(MM-DD, cny)]。"""
    items = sorted((d.get("trades") or {}).get("items") or [], key=lambda x: x.get("ts") or 0)[-3:]
    out = []
    for t in items:
        ts = (t.get("ts") or 0)
        day = datetime.fromtimestamp(ts, JST).strftime("%m-%d") if ts else "----"
        out.append((day, round((t.get("price") or 0) * rate)))
    return out


def build_line(card):
    """抓一张卡，返回固件格式的文本行；失败返回 None。"""
    code, sid, name = card["code"], int(card["id"]), card["name"]
    out_json = RAW_DIR / ("price_%s.json" % code.replace("-", "_"))
    cmd = [sys.executable, str(FETCHER), str(sid), "--json", str(out_json), "--cny", "auto"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120)
    except Exception as e:
        print("  %-9s [异常] %s" % (code, e), file=sys.stderr)
        return None
    if r.returncode != 0 or not out_json.exists():
        tail = (r.stderr or r.stdout or "")[-200:]
        print("  %-9s [抓取失败] %s" % (code, tail), file=sys.stderr)
        return None

    try:
        d = json.loads(out_json.read_text(encoding="utf-8"))
        rate = d["cny"]["rate"]
        psa = (d.get("prices") or {}).get("psa10") or {}
        ask = round((psa.get("price") or 0) * rate)
        days = curve_days(d, rate)
        if len(days) < 3:
            days = trade_days(d, rate)
        rows = []
        prev = None
        for date, cny in days:
            trend = "f"
            if prev is not None:
                trend = "u" if cny > prev else ("d" if cny < prev else "f")
            rows.append((date, cny, trend))
            prev = cny
        while len(rows) < 3 and rows:
            rows.insert(0, (rows[0][0], rows[0][1], "f"))
        rows = rows[-3:]
        trs = ";".join("%s,%d,%c" % (dt, cny, tr) for dt, cny, tr in rows)
        line = "%s|%s|%d|%s" % (code, name, ask, trs)
        print("  %-9s 挂单¥%-6d 成交 %s" % (code, ask, trs))
        return line
    except Exception as e:
        print("  %-9s [解析失败] %s" % (code, e), file=sys.stderr)
        return None


def main():
    RAW_DIR.mkdir(exist_ok=True)
    cfg = json.loads(CARDS_CFG.read_text(encoding="utf-8"))
    cards = cfg["cards"]
    print("云端抓价：%d 张卡 —— %s\n" % (len(cards), ", ".join(c["code"] for c in cards)))

    # 读旧 cards.txt 作为缓存：某张卡本次抓失败时保留旧行（不让屏上数据回退成空）
    old_lines = {}
    if OUT.exists():
        for ln in OUT.read_text(encoding="utf-8").splitlines():
            if ln and not ln.startswith("#") and "|" in ln:
                old_lines[ln.split("|")[0]] = ln.strip()

    new_lines = []
    for c in cards:
        line = build_line(c)
        if line is None:
            line = old_lines.get(c["code"])      # 抓失败 -> 用上次成功的数据
            if line:
                print("  %-9s [沿用缓存]" % c["code"])
        if line:
            new_lines.append(line)

    stamp = datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
    header = "# CardTicker 卡价数据 | 更新: %s | 数据源: SNKRDUNK PSA10 近三日" % stamp
    OUT.write_text(header + "\n" + "\n".join(new_lines) + "\n", encoding="utf-8")
    print("\n已写入 cards.txt（%d 张卡）" % len(new_lines))
    print("更新时间: %s" % stamp)


if __name__ == "__main__":
    main()
