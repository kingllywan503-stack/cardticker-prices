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
UTC = timezone.utc
FETCHER = HERE / "snkrdunk_card.py"
CARDS_CFG = HERE / "cards.json"
OUT = HERE / "cards.txt"
RAW_DIR = HERE / "_raw"


def _utc_day(ts_ms):
    """毫秒时间戳 -> UTC 日期 YYYY-MM-DD。

    SNKRDUNK 的日线点时间戳都是 UTC 15:00（= JST 次日 00:00），官网按 UTC 日期
    归属（UTC 12-17 15:00 的点标 12/17）。之前按 JST 转日期导致全部卡晚 1 天
    （2026-12-19 界王核对 ID 103079 发现），故统一按 UTC 取日期。
    """
    return datetime.fromtimestamp(ts_ms / 1000.0, UTC).strftime("%Y-%m-%d")


def _today_utc():
    return datetime.now(UTC).strftime("%Y-%m-%d")


def curve_days(d, rate):
    """PSA10 价格曲线 -> 最近三个自然日 [(YYYY-MM-DD, cny)]（旧->新，UTC 日期，同日取最后一点）。"""
    pts = (d.get("curve") or {}).get("points") or []
    by_day = {}
    for p in sorted(pts, key=lambda x: x["t"]):
        tms = p["t"] if p["t"] > 1e12 else p["t"] * 1000   # 兼容秒级时间戳
        day = _utc_day(tms)
        by_day[day] = (tms, p["price"])
    days = sorted(by_day.values(), key=lambda x: x[0])[-3:]
    return [(_utc_day(tms), round(price * rate)) for tms, price in days]


def today_point(d, rate):
    """补「今日」点：最新日线还没覆盖到今天(UTC)时用当日真实行情补一个点。

    取值优先级：当日(UTC)最新一笔 PSA10 成交价 -> 当前 PSA10 最低挂牌价。
    两者都没有返回 None（不凭空造点）。
    """
    today = _today_utc()
    best = None
    for t in (d.get("trades") or {}).get("items") or []:
        ts = t.get("ts") or 0
        if not ts or not t.get("price"):
            continue
        if _utc_day(ts * 1000) == today and (best is None or ts > best[0]):
            best = (ts, t["price"])
    if best:
        return today, round(best[1] * rate)
    psa = (d.get("prices") or {}).get("psa10") or {}
    if psa.get("price"):
        return today, round(psa["price"] * rate)
    return None


def trade_days(d, rate):
    """回退：PSA10 最近三笔成交 [(YYYY-MM-DD, cny)]（UTC 日期）。"""
    items = sorted((d.get("trades") or {}).get("items") or [], key=lambda x: x.get("ts") or 0)[-3:]
    out = []
    for t in items:
        ts = (t.get("ts") or 0)
        day = _utc_day(ts * 1000) if ts else "----"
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
        # 最新日线点还没到今天(UTC)：用当日最新成交/最低挂牌价补一个今日点
        if not days or days[-1][0] != _today_utc():
            tp = today_point(d, rate)
            if tp:
                days = days + [tp]
        rows = []
        prev = None
        for day, cny in days:
            trend = "f"
            if prev is not None:
                trend = "u" if cny > prev else ("d" if cny < prev else "f")
            rows.append((day[5:] if len(day) == 10 else day, cny, trend))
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
