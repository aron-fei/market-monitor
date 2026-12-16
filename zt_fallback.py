# -*- coding: utf-8 -*-
"""涨停池备用通道：同花顺涨停池（东财 push2ex 断时的接续）。

2026-12-16 实测：东财 `push2ex` 的涨停池 32 只，同花顺 `limit_up_pool` 同日
`data.page.total=32`、代码集合完全一致，且字段比东财更全（带涨停原因 reason_type）。

字段映射（严格按接口实返，不猜）：
  code/name        代码/名称
  latest           最新价 = 当日涨停价（东财「最新价」同义）
  change_rate      涨跌幅 %
  turnover_rate    换手率 %
  first_limit_up_time  首封时间（unix 秒）→ HHMMSS
  order_amount     封单额（元）→ 亿
  currency_value   流通市值（元）→ 亿
  high_days        连板文本（"首板"/"2连板"…）→ lianban 数字
  open_num         炸板次数（None→0）
  reason_type      涨停原因（东财「所属行业」这里没有，用原因顶上并标 degraded）

成交额接口不给，用腾讯行情批量补（32 只一条请求），失败就给 0 并留 degraded 标记，
绝不拿别的字段冒充。
"""
import json
import re
import time
import urllib.request

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_THS = ("https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
        "?page=1&limit=200&field=199112,10,9001,9002,9004,133971,133970,1968584,"
        "3475914,330323,330324,330325,330329"
        "&filter=HS,GEM2STAR&order_field=330324&order_type=0&date=%s")


def _get(url, referer="https://data.10jqka.com.cn/", timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _lianban(text):
    """'首板'→1，'2连板'→2，'3天2板'→2（取连板数），解析不出来给 1。"""
    s = str(text or "")
    m = re.search(r"(\d+)\s*连板", s)
    if m:
        return int(m.group(1))
    m = re.search(r"\d+\s*天\s*(\d+)\s*板", s)
    if m:
        return int(m.group(1))
    return 1


def _hhmmss(ts):
    try:
        return time.strftime("%H%M%S", time.localtime(int(ts)))
    except Exception:
        return ""


def ths_limit_up(date_compact, with_amount=True):
    """同花顺涨停池 → 东财兼容行（dict）。date_compact 形如 20261216。"""
    raw = json.loads(_get(_THS % date_compact) or "{}")
    data = raw.get("data") or {}
    infos = data.get("info") or []
    if not infos:
        raise RuntimeError("同花顺涨停池返回空（date=%s）" % date_compact)
    rows = []
    for x in infos:
        rows.append({
            "code": str(x.get("code") or "").zfill(6),
            "name": str(x.get("name") or "").strip(),
            "pct": round(float(x.get("change_rate") or 0), 2),
            "lianban": _lianban(x.get("high_days")),
            "stat": str(x.get("high_days") or ""),
            "first_time": _hhmmss(x.get("first_limit_up_time")),
            "break_count": int(x.get("open_num") or 0),
            "amount_yi": 0.0,
            "industry": str(x.get("reason_type") or "").strip(),
            "fund_yi": round(float(x.get("order_amount") or 0) / 1e8, 2),
            "mv_yi": round(float(x.get("currency_value") or 0) / 1e8, 2),
            "turnover": round(float(x.get("turnover_rate") or 0), 2),
            "price": round(float(x.get("latest") or 0), 2) or None,
            "degraded": True,
            "src": "ths",
        })
    if with_amount:
        _fill_amount(rows)
    return rows


def _fill_amount(rows):
    """腾讯批量行情补成交额（[37] 单位万）。失败不抛，留 0。"""
    if not rows:
        return
    codes = [(_sec(r["code"])) for r in rows]
    try:
        txt = _get("https://qt.gtimg.cn/q=" + ",".join(codes),
                   referer="https://gu.qq.com/", timeout=8)
    except Exception:
        return
    got = {}
    for line in txt.split(";"):
        if "~" not in line:
            continue
        f = line.split("~")
        if len(f) < 38:
            continue
        try:
            got[f[2]] = round(float(f[37]) / 1e4, 2)   # 万 → 亿
        except (ValueError, IndexError):
            continue
    for r in rows:
        if r["code"] in got:
            r["amount_yi"] = got[r["code"]]


def _sec(code6):
    c = str(code6).zfill(6)
    return ("sh" if c.startswith(("6", "9")) else "sz") + c


# ---- 注册进通道池：zt_rows（东财优先，同花顺接续）----
try:
    import channel_pool as _cp

    @_cp.register("zt_rows", "east", priority=10)
    def _zt_east(date):
        import akshare as ak
        df = ak.stock_zt_pool_em(date=date)
        rows = []
        for _, r in df.iterrows():
            rows.append({
                "code": str(r["代码"]), "name": str(r["名称"]),
                "pct": round(float(r["涨跌幅"]), 2),
                "lianban": int(r["连板数"]), "stat": str(r["涨停统计"]),
                "first_time": str(r["首次封板时间"]),
                "break_count": int(r["炸板次数"]),
                "amount_yi": round(float(r["成交额"]) / 1e8, 2),
                "industry": str(r["所属行业"]),
                "fund_yi": round(float(r["封板资金"]) / 1e8, 2),
                "mv_yi": round(float(r["流通市值"]) / 1e8, 2),
                "turnover": round(float(r["换手率"]), 2),
                "price": round(float(r["最新价"]), 2) if r.get("最新价") is not None else None,
                "src": "east",
            })
        if not rows:
            raise RuntimeError("东财涨停池返回空")
        return rows

    @_cp.register("zt_rows", "ths", priority=20)
    def _zt_ths(date):
        return ths_limit_up(date)

    def fetch_zt_rows(date):
        """统一入口：返回 (rows, channel)。全挂抛 PoolExhausted，调用方按原样降级。"""
        return _cp.call("zt_rows", date=date)
except Exception as _e:   # channel_pool 缺失时不影响本模块单独使用
    def fetch_zt_rows(date):
        return ths_limit_up(date), "ths"
