#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SNKRDUNK card price fetcher.

For a single SNKRDUNK listing this script collects:
  * current lowest listing price per condition chip (A / PSA10 / ARS10 / ...)
  * the recent price curve (PSA10 filtered when the card is graded, otherwise market-wide)
  * the latest sold trades (price + time, PSA10 only when available)

Usage:
    python snkrdunk_card.py 819292
    python snkrdunk_card.py OP13-040
    python snkrdunk_card.py https://snkrdunk.com/apparels/819292
    python snkrdunk_card.py OP13-040 --pick 4 --html out.html --json out.json

Exit codes: 0 ok, 1 fatal.
"""

import argparse
import datetime as _dt
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://snkrdunk.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

PSA10 = "trading_card_single_psa10"
JST = _dt.timezone(_dt.timedelta(hours=9))
UTC = _dt.timezone.utc
GRADE_COST = 250  # 固定送评成本（JPY）—— 送评收益率公式用

# ---------------------------------------------------------------- http layer


class Client:
    def __init__(self, proxy=None, insecure=False, timeout=30):
        self.timeout = timeout
        handlers = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        if insecure:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        self.opener = urllib.request.build_opener(*handlers)

    def get(self, url, accept="application/json", retries=3):
        last = None
        for _ in range(retries):
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": accept,
                "Accept-Language": "ja,en-US;q=0.8,en;q=0.7",
                "Referer": BASE + "/",
            })
            try:
                with self.opener.open(req, timeout=self.timeout) as r:
                    return r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if e.code in (400, 403, 404):
                    raise RuntimeError(f"HTTP {e.code} for {url}") from None
                last = e
            except Exception as e:  # noqa: BLE001 - network flake, retry
                last = e
        raise RuntimeError(f"request failed: {url} ({last})")

    def json(self, path, params=None):
        url = BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        return json.loads(self.get(url))


# ------------------------------------------------------------------ FX rate

FX_ENDPOINTS = (
    ("https://api.frankfurter.app/latest?from=JPY&to=CNY",
     lambda d: (d.get("rates") or {}).get("CNY")),  # ECB, daily, primary
    ("https://api.exchangerate-api.com/v4/latest/JPY",
     lambda d: (d.get("rates") or {}).get("CNY")),  # fallback
)


def fetch_cny_rate(client=None, timeout=12):
    """Fetch live JPY->CNY rate. Returns (rate, source) or (None, None)."""
    getter = client.get if client else (lambda u: urllib.request.urlopen(
        urllib.request.Request(u, headers={"User-Agent": UA}), timeout=timeout
    ).read().decode("utf-8", "replace"))
    for url, extract in FX_ENDPOINTS:
        try:
            d = json.loads(getter(url))
            rate = float(extract(d))
            if 0 < rate < 1:  # sanity check
                source = url.split("/")[2] + (f"@{d['date']}" if d.get("date") else "")
                return round(rate, 6), source
        except Exception:  # noqa: BLE001 - try next provider
            continue
    return None, None


# --------------------------------------------------------------- resolution


def resolve(client, query):
    """Turn a user query (id / product number / URL) into candidate apparels."""
    q = query.strip()
    m = re.search(r"/apparels/(\d+)", q)
    if m:
        return [{"id": int(m.group(1))}]
    if q.isdigit():
        return [{"id": int(q)}]
    for key in (q, q.upper(), q.lower()):
        try:
            data = client.json("/v1/apparels", {"productNumber": key})
        except RuntimeError:
            continue
        items = data.get("apparels") or []
        if items:
            return [{"id": a["id"], "productNumber": a.get("productNumber"),
                     "name": a.get("name")} for a in items]
    return []


# ------------------------------------------------------------------ fetchers


def fetch_apparel(client, apparel_id):
    return client.json(f"/v1/apparels/{apparel_id}")


CHIP_RE = re.compile(r"\{[^{}]*?\"conditionId\":\d+[^{}]*?\}")


def fetch_chips(client, apparel_id):
    """Scrape condition chips (A / PSA10 / ARS10 / ...) from the page RSC payload."""
    html = client.get(f"{BASE}/apparels/{apparel_id}", accept="text/html")
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
    rsc = []
    for c in chunks:
        try:
            rsc.append(json.loads('"' + c + '"'))
        except Exception:  # noqa: BLE001 - chunk with raw escapes, skip
            continue
    blob = "".join(rsc)
    chips, order = {}, []
    for raw in CHIP_RE.findall(blob):
        try:
            o = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        text = (o.get("text") or "").strip()
        if not text or "usedMinPrice" not in o or text in chips:
            continue
        chips[text] = {
            "text": text,
            "price": o.get("usedMinPrice"),
            "code": o.get("conditionCode"),
            "hasListing": bool(o.get("hasListing")),
        }
        order.append(text)
    return [chips[t] for t in order]


def fetch_history(client, catalog_id, condition_code=None, rng="oneWeek", variant_id=None):
    params = {}
    if condition_code:
        params["condition_code"] = condition_code
    if rng:
        params["range"] = rng
    if variant_id:
        params["variant_id"] = variant_id
    return client.json(f"/v3/products/{catalog_id}/trading-history", params)


def pick_single_variant(history):
    """从 filters.variants 里取「1枚」的 id，没有就 None。

    不传 variant_id 时，trading-history 会把多枚打包成交摊成「每枚均价」，
    偶尔冒出远超行情的离群点（实测 ST21-014：11/11 报 75,250，而当天真实成交
    在 2.2 万上下；12/5 报 30,425）。这些点会把 Y 轴上沿拉到 3 倍，
    区间内 18,000~24,000 的正常波动被压成一条近似水平线，和官网图表看起来
    完全不是一个形状（界王 2026-12-12 发现）。官网图表默认按「1枚」画，这边跟它对齐。
    """
    opts = ((history.get("filters") or {}).get("variants") or {}).get("options") or []
    for o in opts:
        if (o.get("name") or "").strip() == "1枚":
            return o.get("id")
    return None


def normalize_points(history):
    pts = []
    for line in (history.get("chart") or {}).get("lines") or []:
        for p in line.get("points") or []:
            ts, price = p.get("timestamp"), p.get("price")
            if ts is None or price is None:
                continue
            pts.append({"t": int(ts), "price": int(price)})
    pts.sort(key=lambda x: x["t"])
    out = []
    for p in pts:
        if out and out[-1]["t"] == p["t"]:
            out[-1] = p
        else:
            out.append(p)
    return out


def normalize_trades(history, limit=5, only_psa10=True):
    rows = []
    for t in history.get("trades") or []:
        title = (t.get("title") or "").strip()
        if only_psa10 and title and title != "PSA10":
            continue
        sold = t.get("soldAt") or ""
        rows.append({
            "price": t.get("price"),
            "soldAt": sold,
            "title": title,
            "label": t.get("label"),
            "ts": _parse_iso(sold),
        })
    rows.sort(key=lambda r: r["ts"] or 0, reverse=True)
    return rows[:limit]


def _parse_iso(s):
    if not s:
        return None
    try:
        return _dt.datetime.strptime(s.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ helpers


def yen(v):
    if v in (None, 0, "0"):
        return "—"
    return "¥" + format(int(v), ",")


def utc_date(ms):
    """曲线点日期（按 UTC）。

    SNKRDUNK 日线点时间戳都是 UTC 15:00（= JST 次日 00:00），官网按 UTC 日期
    标注（UTC 12-17 15:00 的点显示 12/17）。按 JST 转会全部晚 1 天。
    """
    return _dt.datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d")


def jst_stamp(epoch):
    """成交时间（真实时刻），仍按 JST 展示。"""
    if not epoch:
        return "—"
    return _dt.datetime.fromtimestamp(epoch, JST).strftime("%Y-%m-%d %H:%M")


def utc_md(ms):
    """Month/Day in UTC (matches SNKRDUNK official chart labels), e.g. 12/4."""
    d = _dt.datetime.fromtimestamp(ms / 1000, UTC)
    return f"{d.month}/{d.day}"


def plain(v):
    """Thousands-separated digits without a currency sign (design uses bare numbers)."""
    return f"{int(v):,}" if isinstance(v, (int, float)) and v else "—"


BLOCKS = "▁▂▃▄▅▆▇█"


def sparkline(points):
    if len(points) < 2:
        return ""
    vals = [p["price"] for p in points]
    lo, hi = min(vals), max(vals)
    if hi == lo:
        return BLOCKS[3] * len(vals)
    return "".join(BLOCKS[min(len(BLOCKS) - 1, int((v - lo) / (hi - lo) * (len(BLOCKS) - 1)))]
                   for v in vals)


def stats(points):
    if not points:
        return {}
    vals = [p["price"] for p in points]
    first, last = vals[0], vals[-1]
    return {
        "count": len(vals),
        "first": first,
        "last": last,
        "high": max(vals),
        "low": min(vals),
        "delta": last - first,
        "pct": ((last - first) / first * 100) if first else 0.0,
    }


RANGE_CN = {"oneWeek": "近一周", "oneMonth": "近一个月", "threeMonths": "近三个月", "all": "全部"}


# ------------------------------------------------------------------- output


def build_payload(query, apparel, chips, points, trades, scope, rng, cny_rate=None, cny_source=None):
    chip_map = {c["text"]: c for c in chips}
    a = chip_map.get("A")
    psa = chip_map.get("PSA10")
    st = stats(points)
    a_price, psa_price = (a or {}).get("price"), (psa or {}).get("price")
    # PSA10 相对 Raw A 的溢价率（参考值）
    premium = (round((psa_price - a_price) / a_price * 100, 1)
               if a_price and psa_price else None)
    # 送评收益率 —— 设计图里的大百分比
    # = (PSA10 − Raw A − 固定送评成本) ÷ (Raw A + 固定送评成本)
    denominator = (a_price + GRADE_COST) if a_price else 0
    grade_yield = (round((psa_price - a_price - GRADE_COST) / denominator * 100, 1)
                   if denominator and psa_price else None)
    payload = {
        "query": query,
        "fetchedAt": _dt.datetime.now(JST).isoformat(timespec="seconds"),
        "card": {
            "id": apparel.get("id"),
            "productCatalogId": apparel.get("productCatalogId"),
            "productNumber": apparel.get("productNumber"),
            "name": apparel.get("name"),
            "localizedName": apparel.get("localizedName"),
            "url": f"{BASE}/apparels/{apparel.get('id')}",
            "image": (apparel.get("primaryMedia") or {}).get("imageUrl"),
            "usedListingCount": apparel.get("usedListingCount"),
            "listingCount": apparel.get("listingCount"),
            "minPrice": apparel.get("minPrice"),
            "isTradingCard": (apparel.get("apparelInfo") or {}).get("isTradingCard"),
        },
        "prices": {
            "a": {"price": a_price, "listed": (a or {}).get("hasListing")},
            "psa10": {"price": psa_price, "listed": (psa or {}).get("hasListing")},
            "premium": premium,
            "gradeYield": grade_yield,
            "gradeCost": GRADE_COST,
            "chips": chips,
        },
        "curve": {"scope": scope, "range": rng, "label": RANGE_CN.get(rng, rng),
                  "points": points, "stats": st},
        "trades": {"scope": scope, "items": trades},
    }
    if cny_rate:
        def conv(v):
            return round(v * cny_rate, 1) if isinstance(v, (int, float)) and v else None
        payload["cny"] = {
            "rate": cny_rate,
            "source": cny_source or "user",
            "a": conv((a or {}).get("price")),
            "psa10": conv((psa or {}).get("price")),
            "last": conv(st.get("last")),
            "trades": [conv(t["price"]) for t in trades],
        }
    return payload


def render_markdown(p):
    c, pr, cv, td = p["card"], p["prices"], p["curve"], p["trades"]
    pts, st, scope = cv["points"], cv["stats"], cv["scope"]
    is_psa = scope == "psa10"
    L = []
    L.append(f"# SNKRDUNK · {c['productNumber'] or c['id']}")
    L.append("")
    L.append(f"**{c['name']}**")
    L.append("")
    L.append(f"- 卡牌编号：`{c['productNumber']}`")
    L.append(f"- SNKRDUNK ID：`{c['id']}`（productCatalogId `{c['productCatalogId']}`）")
    listed = c.get("usedListingCount") or c.get("listingCount") or 0
    L.append(f"- 在售数量：{listed} 件")
    L.append(f"- 页面：{c['url']}")
    L.append(f"- 抓取时间：{p['fetchedAt']} (JST)")
    L.append("")
    L.append("## 当前最低挂牌价")
    L.append("")
    L.append("| 品相 | 价格 | 状态 |")
    L.append("| --- | --- | --- |")
    if pr["chips"]:
        for label, key in (("A品", "a"), ("PSA10", "psa10")):
            d = pr[key]
            state = "在售" if d["listed"] and d["price"] else "无在售"
            L.append(f"| **{label}** | {yen(d['price'])} | {state} |")
    else:
        L.append(f"| 最低价（未拆封/新品） | {yen(c.get('minPrice'))} | 无分级品相 |")
    if p.get("cny"):
        L.append("")
        L.append(f"> 折合人民币（1 JPY = {p['cny']['rate']} CNY，来源 {p['cny'].get('source', 'user')}）：A品 ¥{p['cny']['a']} / PSA10 ¥{p['cny']['psa10']}")
    others = [ch for ch in pr["chips"] if ch["text"] not in ("A", "PSA10")]
    if others:
        L.append("")
        L.append("<details><summary>其他品相 / 鉴定品价格</summary>")
        L.append("")
        L.append("| 品相 | 价格 |")
        L.append("| --- | --- |")
        for ch in others:
            L.append(f"| {ch['text']} | {yen(ch['price'])} |")
        L.append("")
        L.append("</details>")
    L.append("")
    title = "PSA10 一周价格曲线" if is_psa else f"{cv['label']}价格走势（全品相 · 该商品无 PSA10 数据）"
    L.append(f"## {title}")
    L.append("")
    if not pts:
        L.append("_该区间没有成交记录，无法生成曲线。_")
    else:
        L.append(f"```\n{sparkline(pts)}\n```")
        L.append("")
        L.append("| 日期 (UTC，与官网一致) | 价格 |")
        L.append("| --- | --- |")
        for pt in pts:
            L.append(f"| {utc_date(pt['t'])} | {yen(pt['price'])} |")
        L.append("")
        arrow = "▲" if st["delta"] > 0 else ("▼" if st["delta"] < 0 else "—")
        L.append(f"- 区间：{utc_date(pts[0]['t'])} → {utc_date(pts[-1]['t'])}（{st['count']} 个数据点）")
        L.append(f"- 起 {yen(st['first'])} / 高 {yen(st['high'])} / 低 {yen(st['low'])} / 现 {yen(st['last'])}")
        L.append(f"- 区间变动：{arrow} {yen(abs(st['delta']))}（{st['pct']:+.2f}%）")
    L.append("")
    head = "PSA10 最近 5 笔成交" if is_psa else "最近 5 笔成交（全品相）"
    L.append(f"## {head}")
    L.append("")
    items = td["items"]
    if not items:
        L.append("_该区间暂无成交记录。_")
    else:
        L.append("| # | 成交时间 (JST) | 价格 | 品相 | 数量 |")
        L.append("| --- | --- | --- | --- | --- |")
        for i, t in enumerate(items, 1):
            cond = t["title"] if t["title"] and t["title"] not in ("1個", "2個", "3個") else "—"
            L.append(f"| {i} | {jst_stamp(t['ts'])} | {yen(t['price'])} | {cond} | {t['label'] or '—'} |")
    L.append("")
    return "\n".join(L)


def _nice_step(span, target=4):
    """Pick a human-friendly axis step (1/2/5 x 10^n)."""
    raw = max(span / target, 1.0)
    exp = 0
    while raw >= 10:
        raw /= 10
        exp += 1
    while raw < 1:
        raw *= 10
        exp -= 1
    for m in (1, 2, 5, 10):
        if raw <= m:
            return m * (10 ** exp)
    return 10 * (10 ** exp)


def _svg_chart(points, width=760, height=300):
    pad_l, pad_r, pad_t, pad_b = 82, 24, 18, 42
    if len(points) < 2:
        return '<p style="color:#9aa0a6">数据点不足，无法绘制曲线。</p>'
    xs = [p["t"] for p in points]
    ys = [p["price"] for p in points]
    t0, t1 = min(xs), max(xs)
    lo, hi = min(ys), max(ys)
    step = _nice_step(hi - lo)
    y_min = max(0, (lo // step) * step - step)
    y_max = ((hi // step) + 1) * step
    span_t = (t1 - t0) or 1
    span_y = (y_max - y_min) or 1

    def X(t):
        return pad_l + (t - t0) / span_t * (width - pad_l - pad_r)

    def Y(v):
        return pad_t + (y_max - v) / span_y * (height - pad_t - pad_b)

    coords = [(X(p["t"]), Y(p["price"])) for p in points]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    base = height - pad_b
    area = f"{pad_l},{base} {poly} {width - pad_r},{base}"
    grid = []
    v = y_min
    while v <= y_max:
        yy = Y(v)
        grid.append(
            f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{width - pad_r}" y2="{yy:.1f}" '
            f'stroke="#d8dee2" stroke-dasharray="4 4"/>'
            f'<text x="{pad_l - 10}" y="{yy + 4:.1f}" text-anchor="end" '
            f'font-size="12" fill="#9aa0a6">{int(v):,}</text>'
        )
        v += step
    n = len(points)
    idxs = sorted({round(i * (n - 1) / 3) for i in range(4)}) if n >= 4 else list(range(n))
    xlabels = ""
    for i in idxs:
        x = X(points[i]["t"])
        anchor = "start" if i == 0 else ("end" if i == n - 1 else "middle")
        xlabels += (f'<text x="{x:.1f}" y="{base + 22}" text-anchor="{anchor}" '
                    f'font-size="12" fill="#9aa0a6">{utc_md(points[i]["t"])}</text>')
    lx, ly = coords[-1]
    return f'''<svg viewBox="0 0 {width} {height}" width="100%" style="max-width:{width}px;display:block">
  <defs><linearGradient id="tg" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%" stop-color="#3fc7b7" stop-opacity=".60"/>
    <stop offset="100%" stop-color="#3fc7b7" stop-opacity=".02"/>
  </linearGradient></defs>
  {''.join(grid)}
  <polygon points="{area}" fill="url(#tg)"/>
  <polyline points="{poly}" fill="none" stroke="#26a69a" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round"/>
  <circle cx="{lx:.1f}" cy="{ly:.1f}" r="4.5" fill="#26a69a" stroke="#fff" stroke-width="2"/>
  {xlabels}
</svg>'''


def render_html(p):
    c, pr, cv, td = p["card"], p["prices"], p["curve"], p["trades"]
    pts, st, scope = cv["points"], cv["stats"], cv["scope"]
    is_psa = scope == "psa10"
    cny = p.get("cny")
    rate = cny["rate"] if cny else None
    has_chips = bool(pr["chips"])

    a_price = pr["a"]["price"] if has_chips else c.get("minPrice")
    p_price = pr["psa10"]["price"]
    a_num, p_num = plain(a_price), plain(p_price)
    a_yuan = f'{cny["a"]:,.1f}' if cny and cny.get("a") else "—"
    p_yuan = f'{cny["psa10"]:,.1f}' if cny and cny.get("psa10") else "—"

    gy = pr.get("gradeYield")
    gy_txt = f"{gy:+.1f}%" if gy is not None else "—"
    gy_color = "#2e9e5b" if (gy is not None and gy > 0) else ("#d32f2f" if gy is not None and gy < 0 else "#111")
    cost = pr.get("gradeCost", 250)
    delta = st.get("delta") or 0
    pct = st.get("pct")
    arrow = "▲" if delta > 0 else ("▼" if delta < 0 else "—")
    week_txt = f"{arrow} {abs(pct):.2f}%" if pct is not None else "—"
    week_color = "#d32f2f" if delta > 0 else ("#2e9e5b" if delta < 0 else "#8a8a8a")

    img = c.get("image")
    hero_img = (f'<img src="{img}" alt="{c["productNumber"] or c["id"]}">'
                if img else '<div class="noimg">NO IMAGE</div>')

    items = td["items"]
    trade_rows = "".join(
        f'<tr><td class="num">{plain(t["price"])}</td><td>{jst_stamp(t["ts"])}</td>'
        f'<td>{t["title"] or "—"}</td><td>{t["label"] or "—"}</td></tr>' for t in items
    ) or '<tr><td colspan="4" class="muted">该区间暂无成交</td></tr>'

    curve_title = ("PSA10 一周价格曲线" if is_psa
                   else f"{cv['label']}价格走势（全品相 · 无 PSA10 数据）")
    trade_title = "PSA10 最近 5 笔成交" if is_psa else "最近 5 笔成交（全品相）"
    src = cny.get("source") if cny else None
    src_txt = "实时汇率" if src and src != "user" else "指定汇率"
    cny_note = (f'<div class="note">蓝 = 日元挂牌最低价，橙 = 人民币（1 JPY = {rate} CNY，{src_txt}：{src}）。</div>'
                if cny else '<div class="note">蓝 = 日元挂牌最低价。用 --cny auto 获取实时汇率（默认）；--cny off 关闭。</div>')

    return f'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SNKRDUNK · {c["productNumber"] or c["id"]}</title>
<style>
:root{{--blue:#1b3fd8;--orange:#ff5722;--line:#ececec;--muted:#9aa0a6;--teal:#26a69a}}
*{{box-sizing:border-box}}
body{{margin:0;padding:36px 28px 60px;background:#fff;color:#111;
font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:920px;margin:0 auto}}
.hero{{display:flex;gap:40px;align-items:flex-start;margin-bottom:22px}}
.left{{width:250px;flex:none;text-align:center}}
.left img{{width:100%;border-radius:16px;background:#f2f4f5;display:block;box-shadow:0 8px 24px rgba(0,0,0,.09)}}
.noimg{{width:100%;aspect-ratio:3/4;border-radius:16px;background:#f2f4f5;display:flex;align-items:center;justify-content:center;color:#bbb;font-size:13px}}
.pnum{{font-size:27px;font-weight:800;margin-top:16px;letter-spacing:.01em}}
.right{{flex:1;min-width:0;padding-top:4px}}
.pblock{{border-bottom:1px solid var(--line);padding:8px 0 18px}}
.plabel{{font-size:31px;font-weight:800;line-height:1.1;letter-spacing:-.02em}}
.prow{{display:flex;align-items:center;gap:16px;margin-top:10px;flex-wrap:wrap}}
.dot{{width:14px;height:14px;border-radius:50%;background:#e5322d;flex:none}}
.jpy{{font-size:31px;font-weight:800;color:var(--blue);font-variant-numeric:tabular-nums;letter-spacing:-.01em}}
.badge{{width:30px;height:30px;border-radius:50%;background:var(--orange);color:#fff;display:inline-flex;align-items:center;justify-content:center;font-size:15px;flex:none}}
.cny{{font-size:27px;font-weight:800;color:var(--orange);font-variant-numeric:tabular-nums}}
.metrics{{display:flex;align-items:baseline;gap:26px;padding-top:16px;flex-wrap:wrap}}
.big{{font-size:44px;font-weight:800;letter-spacing:-.02em}}
.week{{font-size:22px;font-weight:800}}
.mlabel{{font-size:12px;color:var(--muted);font-weight:500;margin-left:8px}}
h2{{font-size:17px;margin:0 0 12px;font-weight:700}}
.note{{font-size:13px;color:var(--muted);margin-top:8px;line-height:1.6}}
table{{width:100%;border-collapse:collapse;font-size:14px;margin-top:10px}}
th,td{{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left}}
th{{color:var(--muted);font-weight:500;font-size:12px}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}
.muted{{color:var(--muted)}}
a{{color:var(--blue);text-decoration:none}}
.foot{{font-size:12px;color:var(--muted);margin-top:26px;line-height:1.7}}
</style></head><body><div class="wrap">
<div class="hero">
  <div class="left">{hero_img}<div class="pnum">{c["productNumber"] or c["id"]}</div></div>
  <div class="right">
    <div class="pblock">
      <div class="plabel">Raw A</div>
      <div class="prow"><span class="dot"></span><span class="jpy">{a_num}</span>
        <span class="badge">★</span><span class="cny">{a_yuan}</span></div>
    </div>
    <div class="pblock">
      <div class="plabel">PSA 10</div>
      <div class="prow"><span class="dot"></span><span class="jpy">{p_num}</span>
        <span class="badge">★</span><span class="cny">{p_yuan}</span></div>
    </div>
    <div class="metrics">
      <div><span class="big" style="color:{gy_color}">{gy_txt}</span><span class="mlabel">送评收益率 (PSA10−Raw A−{cost})/(Raw A+{cost})</span></div>
      <div class="week" style="color:{week_color}">{week_txt}<span class="mlabel">区间变动 (末−首)/首</span></div>
    </div>
  </div>
</div>
{cny_note}
<h2 style="margin-top:26px">{curve_title}</h2>
{_svg_chart(pts)}
<div class="note">起 {plain(st.get("first"))} · 高 {plain(st.get("high"))} · 低 {plain(st.get("low"))} · 现 {plain(st.get("last"))}（{st.get("count", 0)} 点）　区间变动 = (末值 − 首值) ÷ 首值</div>
<h2 style="margin-top:28px">{trade_title}</h2>
<table><thead><tr><th class="num">成交价</th><th>成交时间 (JST)</th><th>品相</th><th>数量</th></tr></thead>
<tbody>{trade_rows}</tbody></table>
<div class="foot">SNKRDUNK ID {c["id"]} · <a href="{c["url"]}" target="_blank">打开商品页</a> · 抓取于 {p["fetchedAt"]} (JST)<br>
价格为 SNKRDUNK 挂牌最低价 / 近期成交价，仅供参考。</div>
</div></body></html>'''


# --------------------------------------------------------------------- main


def load_card(client, cand):
    apparel = cand.get("apparel") or fetch_apparel(client, cand["id"])
    chips = cand.get("chips")
    if chips is None:
        chips = fetch_chips(client, cand["id"])
    return apparel, chips


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

    ap = argparse.ArgumentParser(description="Fetch SNKRDUNK card prices, PSA10 curve and recent trades")
    ap.add_argument("query", help="SNKRDUNK id (819292), product number (OP13-040) or product URL")
    ap.add_argument("--pick", type=int, help="1-based index when a product number matches several cards")
    ap.add_argument("--trades", type=int, default=5, help="how many recent trades (default 5)")
    ap.add_argument("--range", default="oneWeek", choices=["oneWeek", "oneMonth", "threeMonths", "all"])
    ap.add_argument("--cny", nargs="?", const="auto", default="auto", metavar="RATE",
                    help="JPY->CNY rate: 'auto' (default, fetch live rate), 'off' (disable), or a number e.g. 0.0414")
    ap.add_argument("--json", metavar="PATH", help="also write raw JSON here")
    ap.add_argument("--html", metavar="PATH", help="also write a standalone HTML report here")
    ap.add_argument("--proxy", help="proxy URL, e.g. http://127.0.0.1:7890")
    ap.add_argument("--insecure", action="store_true", help="skip TLS verification")
    args = ap.parse_args()

    client = Client(proxy=args.proxy, insecure=args.insecure)

    try:
        cands = resolve(client, args.query)
    except RuntimeError as e:
        print(f"查询失败：{e}", file=sys.stderr)
        return 1
    if not cands:
        print(f"没有找到匹配「{args.query}」的卡牌。请确认编号，或直接使用 SNKRDUNK 商品 ID / 商品链接。",
              file=sys.stderr)
        return 1

    target = None
    if len(cands) == 1 or args.pick:
        target = cands[(args.pick or 1) - 1] if len(cands) >= (args.pick or 1) else cands[0]
    else:
        # several printings share the number: auto-pick the most traded one that has PSA10 data
        best, best_score = None, -1
        for idx, cand in enumerate(cands, 1):
            cand["idx"] = idx
            try:
                apparel, chips = load_card(client, cand)
            except RuntimeError:
                continue
            cand["apparel"], cand["chips"] = apparel, chips
            score = 1000 if any(c["text"] == "PSA10" and c["price"] for c in chips) else 0
            score += min(int(apparel.get("usedListingCount") or apparel.get("listingCount") or 0), 999)
            cand["score"] = score
            if score > best_score:
                best, best_score = cand, score
        print(f"「{args.query}」匹配到 {len(cands)} 个版本，默认展示 "
              f"#{best['idx'] if best else 1}（可用 --pick N 指定）：\n")
        for cand in cands:
            apx = cand.get("apparel") or {}
            cps = cand.get("chips") or []
            a_p = next((c["price"] for c in cps if c["text"] == "A"), None)
            p_p = next((c["price"] for c in cps if c["text"] == "PSA10"), None)
            print(f"  [{cand['idx']}] id={cand['id']:<8} A={yen(a_p):<10} PSA10={yen(p_p):<10} "
                  f"{(apx.get('name') or '')[:64]}")
        print()
        target = best
        if not target:
            print("无法读取候选商品数据，请稍后重试。", file=sys.stderr)
            return 1

    apparel, chips = load_card(client, target)
    catalog_id = apparel.get("productCatalogId")
    if not catalog_id:
        print("商品数据缺少 productCatalogId，无法获取成交历史。", file=sys.stderr)
        return 1

    has_psa10 = any(c["text"] == "PSA10" and c["code"] for c in chips)
    scope = "psa10" if has_psa10 else "market"
    cond = PSA10 if has_psa10 else None

    history = fetch_history(client, catalog_id, cond, args.range)
    # 曲线取「1枚」口径（与官网一致，避开多枚打包造成的离群点）；成交记录仍用全量。
    variant_id = pick_single_variant(history)
    if variant_id:
        single = fetch_history(client, catalog_id, cond, args.range, variant_id)
        pts_single = normalize_points(single)
        points = pts_single if len(pts_single) >= 2 else normalize_points(history)
    else:
        points = normalize_points(history)
    trades = normalize_trades(history, args.trades, only_psa10=has_psa10)

    if has_psa10 and not trades and points:
        # condition filter dropped every trade -> chart is market-wide, not PSA10
        history = fetch_history(client, catalog_id, None, args.range)
        variant_id = pick_single_variant(history)
        if variant_id:
            single = fetch_history(client, catalog_id, None, args.range, variant_id)
            pts_single = normalize_points(single)
            points = pts_single if len(pts_single) >= 2 else normalize_points(history)
        else:
            points = normalize_points(history)
        trades = normalize_trades(history, args.trades, only_psa10=False)
        scope = "market"

    if args.range == "oneWeek" and len(points) < 2:
        more = fetch_history(client, catalog_id, cond if scope == "psa10" else None, "oneMonth",
                             pick_single_variant(history))
        cutoff = (_dt.datetime.now(_dt.timezone.utc).timestamp() - 7 * 86400) * 1000
        clipped = [p for p in normalize_points(more) if p["t"] >= cutoff]
        if len(clipped) >= 2:
            points = clipped
        if has_psa10 and not trades:
            tr2 = normalize_trades(more, args.trades, only_psa10=True)
            if tr2:
                trades = tr2

    # Resolve JPY->CNY rate: auto (default) / explicit number / off
    cny_rate, cny_source = None, None
    if args.cny != "off":
        if args.cny == "auto":
            cny_rate, cny_source = fetch_cny_rate(client)
            if cny_rate:
                print(f"[FX] 实时汇率 1 JPY = {cny_rate} CNY（{cny_source}）")
            else:
                print("[FX] 自动获取汇率失败，本次不换算人民币（可用 --cny 0.0414 手动指定）", file=sys.stderr)
        else:
            try:
                cny_rate = float(args.cny)
                cny_source = "user"
            except ValueError:
                print(f"[FX] 无效汇率 {args.cny!r}，本次不换算", file=sys.stderr)

    payload = build_payload(args.query, apparel, chips, points, trades, scope, args.range,
                            cny_rate, cny_source)
    print(render_markdown(payload))

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"\n[JSON] {os.path.abspath(args.json)}")
    if args.html:
        with open(args.html, "w", encoding="utf-8") as f:
            f.write(render_html(payload))
        print(f"[HTML] {os.path.abspath(args.html)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
