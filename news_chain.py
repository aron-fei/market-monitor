# -*- coding: utf-8 -*-
"""消息 → 受益链条 → 今日是否被交易（2026-12-16）。

对标「别人复盘」的「今日盘中热议信息回顾」：他们把一条消息外推成链条
（NDAA 否了 → 半导体设备零件；FCC 放松 → 光模块），然后看市场买不买。

我们做同一件事，但每一步都可核：
  消息     : 东财/财联社/同花顺全球快讯（akshare），按今日时段归档到 data/news_archive_<date>.json
  题材归类 : config.FB_THEME_KEYWORDS（人工维护的关键词表，不靠模型猜）
  受益链条 : data/theme_library.json 的题材成员（带龙头标注），没有成员就留空
  是否交易 : 今日涨停池的「涨停原因/所属行业」文本里是否命中该题材关键词
             → 命中即「已被交易（N 只涨停）」，否则「今日未交易（可能次日发酵）」

限制（写在代码里，避免自我欺骗）：
* 快讯接口每次只回最近约 200 条，单源覆盖不到全天；所以三源合并 + 当日归档累积，
  今天第一次跑只能拿到接口当时能给的条数，从次日起才是完整全天窗口。
* 关键词命中是字面匹配，可能误命中（如「AI」）。命中数与题材涨停数一起看，不单看消息条数。
"""
import json
import re
from datetime import datetime, time as dtime
from pathlib import Path

import config

DATA = Path(__file__).parent / "data"
ARCHIVE = DATA / "news_archive"

_THEME_KWS = getattr(config, "FB_THEME_KEYWORDS", {})


def _archive_path(date_str):
    return ARCHIVE / ("news_%s.json" % date_str.replace("-", ""))


def _norm_time(s):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(str(s).strip(), fmt)
        except (ValueError, TypeError):
            continue
    return None


def _fetch_sources():
    """三源合并去重。任一源失败不影响其他源；全失败返回 []。"""
    import akshare as ak
    out, errs = [], []
    for fn_name in ("stock_info_global_em", "stock_info_global_cls",
                    "stock_info_global_ths"):
        fn = getattr(ak, fn_name, None)
        if fn is None:
            continue
        try:
            df = fn()
            if df is None or not len(df):
                continue
            for _, r in df.iterrows():
                title = str(r.get("标题") or "").strip()
                summary = str(r.get("摘要") or "").strip()
                if not title and not summary:
                    continue
                out.append({
                    "title": (title or summary)[:120],
                    "summary": summary[:200],
                    "time": str(r.get("发布时间") or ""),
                    "url": str(r.get("链接") or ""),
                    "src": fn_name.replace("stock_info_global_", ""),
                })
        except Exception as e:
            errs.append("%s:%s" % (fn_name, type(e).__name__))
    if errs:
        print("[news_chain] 部分源失败：%s" % "、".join(errs))
    # 去重（同标题只留一条）
    seen, uniq = set(), []
    for x in out:
        k = x["title"]
        if k in seen:
            continue
        seen.add(k)
        uniq.append(x)
    return uniq


def _load_archive(date_str):
    p = _archive_path(date_str)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("items") or []
    except Exception:
        return []


def archive(items, date_str):
    """当日累积归档：按标题去重，只留当日的条目。"""
    try:
        day = date_str
        merged, seen = [], set()
        for x in _load_archive(date_str) + items:
            t = _norm_time(x.get("time"))
            if t and t.strftime("%Y-%m-%d") != day:
                continue
            if x.get("title") in seen:
                continue
            seen.add(x.get("title"))
            merged.append(x)
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        _archive_path(date_str).write_text(
            json.dumps({"updated": datetime.now().isoformat(timespec="seconds"),
                        "items": merged}, ensure_ascii=False), encoding="utf-8")
        return merged
    except Exception as e:
        print("[news_chain] 归档失败：%s" % str(e)[:80])
        return items


# 这些词太泛，出现在任何行业稿里都算命中（"组件""电池""医药"…），
# 只允许它们命中【标题】才计入，避免把「华菱线缆收购FPC」算成光伏催化。
_WEAK = {"组件", "电池", "医药", "芯片", "AI", "IP", "算法", "服务器", "存储",
         "数据中心", "游戏", "大飞机", "电网", "航天"}


def _hit(kw, text, weak_ok=True):
    if kw.isascii():
        return re.search(r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?![A-Za-z0-9])",
                         text, re.I) is not None
    return kw in text


def match_themes(text, title=None):
    if not text:
        return []
    text = str(text or "")
    ttl = str(title if title is not None else text)
    hit = []
    for theme, kws in _THEME_KWS.items():
        for kw in kws:
            if kw in _WEAK:
                ok = _hit(kw, ttl)          # 弱词必须在标题里才算
            else:
                ok = _hit(kw, text)
            if ok:
                hit.append(theme)
                break
    return hit


def _chain_members(theme, limit=6):
    """从题材库取该题材的成员（龙头优先），题材库没有就返回空，不编个股。"""
    try:
        lib = json.loads((DATA / "theme_library.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    kws = _THEME_KWS.get(theme, ())
    out = []
    for th in lib.get("themes") or []:
        name = str(th.get("name") or "") + str(th.get("group") or "")
        if not any(k in name for k in kws):
            continue
        for s in th.get("stocks") or []:
            out.append({"code": str(s.get("code") or ""), "name": s.get("name"),
                        "role": s.get("role") or ""})
    out.sort(key=lambda x: 0 if x["role"] == "龙头" else 1)
    return out[:limit]


def _bucket(items, zt_rows):
    """按题材聚一篮：消息 + 今日该题材涨停。"""
    buckets = {}
    for x in items:
        for th in match_themes(x["title"] + " " + x["summary"], title=x["title"]):
            buckets.setdefault(th, {"news": [], "zt": []})["news"].append(x)
    for th, b in buckets.items():
        kws = _THEME_KWS.get(th, ())
        for r in zt_rows or []:
            txt = " ".join(str(r.get(k) or "") for k in ("name", "industry", "reason", "reason_ths", "stat"))
            if any((k.lower() in txt.lower()) if k.isascii() else (k in txt) for k in kws):
                b["zt"].append(r.get("name"))
    rows = []
    for th, b in buckets.items():
        kws = _THEME_KWS.get(th, ())
        # 代表标题优先「标题里就点了这条线」的，别拿一条宏观稿糊弄读者
        titled = [x for x in b["news"] if any(_hit(k, x["title"]) for k in kws)]
        pick = (titled or b["news"])[:2]
        rows.append({
            "theme": th,
            "n_news": len(b["news"]),
            "titles": [x["title"] for x in pick],
            "chain": _chain_members(th),
            "zt_n": len(b["zt"]),
            "zt_names": b["zt"][:8],
            "traded": bool(b["zt"]),
        })
    rows.sort(key=lambda x: (-x["zt_n"], -x["n_news"]))
    return rows


def build(date_str, zt_rows=None, top=8):
    """盘中窗口（09:15-15:10）与盘后窗口（15:10 之后）分开给。

    盘中窗口回答「今天消息有没有被市场买单」；盘后窗口回答「今晚消息落在哪条线上、
    这条线今天有没有已经走强」——别人复盘的第一栏就是这个。
    """
    items = archive(_fetch_sources(), date_str)
    t0, t1 = dtime(9, 15), dtime(15, 10)
    intraday, after = [], []
    for x in items:
        t = _norm_time(x.get("time"))
        if not t:
            continue                  # 无发布时间的不进任何窗口（可能是旧闻）
        (intraday if t0 <= t.time() <= t1 else after).append(x)
    return {
        "intraday": _bucket(intraday, zt_rows)[:top],
        "after": _bucket(after, zt_rows)[:top],
        "meta": {"intraday_items": len(intraday), "after_items": len(after),
                 "total_items": len(items)},
    }
