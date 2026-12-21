# -*- coding: utf-8 -*-
"""purge_cdn.py —— 云端数据发布后刷新 jsDelivr @main 缓存（带限流重试 + 校验）。

背景：purge.jsdelivr.net 只覆盖 CF/FY 节点（cdn.jsdelivr.net 等），频繁调用会
返回 throttled:true；quantil.jsdelivr.net 是独立缓存，purge 不到，板子靠
cardex.txt 头部的「更新:」时间戳挑最新节点，所以只要 cdn 节点及时刷新即可。

只清洗两个板子会频繁拉取的索引文件：cardex.txt / cards.json。
art/<code>.bin 是新增的不可变文件，不存在旧缓存命中问题，无需清洗。

流程：
  1) 等 cdn 节点源拿到新 commit（push 后上游有延迟，避免洗到旧提交）
  2) 统一 purge 索引文件，throttled 时按提示等待重试（全局等待，不逐文件串行）
  3) 校验 cdn 时间戳，仍旧则再洗（最多 3 轮）
  4) 打印 quantil 状态（仅供参考，不影响结果）

用法：python cardex/purge_cdn.py    （在仓库根目录执行，或任意目录均可）
"""
import json
import re
import time
import urllib.request
from pathlib import Path

REPO = "kingllywan503-stack/cardticker-prices"
BRANCH = "main"
BASE = f"https://cdn.jsdelivr.net/gh/{REPO}@{BRANCH}/cardex/"
PURGE = f"https://purge.jsdelivr.net/gh/{REPO}@{BRANCH}/cardex/"
PURGE_KEY = f"/gh/{REPO}@{BRANCH}/cardex/"
RELS = ("cardex.txt", "cards.json")


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "Cache-Control": "no-cache",
        "User-Agent": "cardex-purge/1.0",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def stamp(txt):
    """'# ... 更新: 2026-12-21 21:43 JST ...' -> '12-21 21:43'"""
    m = re.search(r"更新:\s*(\d{4})-(\d{2})-(\d{2})\s+(\d{2}:\d{2})", txt)
    return f"{m.group(2)}-{m.group(3)} {m.group(4)}" if m else ""


def cdn_stamp():
    try:
        return stamp(fetch(BASE + "cardex.txt?v=" + str(int(time.time() * 1000))).decode("utf-8", "replace"))
    except Exception as e:
        print("  [warn] cdn read:", e)
        return ""


def purge_rel(rel):
    """返回 None=成功 / 0=网络失败 / >0=限流等待秒数。"""
    try:
        body = json.loads(fetch(PURGE + rel, timeout=25).decode("utf-8", "replace"))
        node = body.get("paths", {}).get(PURGE_KEY + rel, {})
        if node.get("throttled"):
            return int(node.get("throttlingReset") or 45)
        return None
    except Exception as e:
        print(f"  [warn] purge {rel}: {e}")
        return 0


def purge_all():
    pending = list(RELS)
    for rnd in range(3):
        wait = 0
        for rel in list(pending):
            res = purge_rel(rel)
            if res is None:
                print("purge", rel, "OK")
                pending.remove(rel)
            elif res > 0:
                wait = max(wait, res)
                print("purge", rel, "throttled, wait", res)
            else:
                print("purge", rel, "network error, retry")
            time.sleep(1)
        if not pending:
            return True
        if wait > 120:
            # 限流重置太久就不等了：板子会按「更新:」时间戳自动挑到新节点
            print(f"  throttling reset {wait}s too long, skip; board falls back to timestamp selection")
            return False
        time.sleep(min(50, max(8, wait + 2)))
    return False


def main():
    here = Path(__file__).resolve().parent
    want = stamp((here / "cardex.txt").read_text(encoding="utf-8"))
    print("local stamp:", want or "-")

    # 1) 等 jsDelivr 源同步到新 commit
    for i in range(8):
        cur = cdn_stamp()
        if cur and cur >= want:
            print("cdn source ready:", cur)
            break
        print(f"  waiting cdn source ({cur or '-'}), {i + 1}/8")
        time.sleep(15)
    else:
        print("cdn source not ready after 120s, purge anyway")

    # 2) purge + 校验（必要时重洗）
    for rnd in range(3):
        purge_all()
        cur = cdn_stamp()
        if cur and cur >= want:
            print("verified cdn stamp:", cur)
            break
        print(f"  stale cdn ({cur or '-'}), re-purge round {rnd + 1}")
        time.sleep(8)
    else:
        # 板子会按「更新:」时间戳挑最新节点，cdn 旧只是慢一点，不算失败
        print("WARNING: cdn still stale after 3 rounds; board will pick fresh node by timestamp")

    # 3) quantil 独立缓存仅记录
    try:
        q = fetch("https://quantil.jsdelivr.net/gh/" + REPO + "@" + BRANCH +
                  "/cardex/cardex.txt?v=" + str(int(time.time() * 1000))).decode("utf-8", "replace")
        print("quantil stamp:", stamp(q), "(独立缓存，purge 不到；板子按时间戳选新节点)")
    except Exception as e:
        print("quantil read:", e)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
