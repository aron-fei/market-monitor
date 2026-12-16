# -*- coding: utf-8 -*-
"""资金流备用数据源（东财 push2 被封时的降级层）。

2026-12-16 晚实测定位（tools/data_source_probe.py 可复现）：
  · push2.eastmoney.com 根路径正常返回 404，但 /api/qt/* 全部在 TLS 握手后
    直接 0 字节断连 —— 三个边缘节点、HTTP/1.1 与 h2、原生 requests / curl CLI /
    curl_cffi、带全浏览器头，结论完全一致；
  · 同属东财的 push2ex（涨停池）、datacenter-web、data.eastmoney.com 全部 200。
  判定：东财 WAF 对本机公网出口 IP 在 push2 的行情 API 上限流封禁（盘中高频轮询触发），
  不是本地网络/DNS/代理/指纹问题。封禁期用新浪（板块）与同花顺（个股）顶上。

口径说明（换源必须写清，不能让读者以为是东财数）：
  · 新浪板块资金 netamount = 该板块当日净流入（元），口径与东财「主力净流入」不同，
    东财只算大单，新浪算全单净额，数值会偏大，排序方向一致。
  · 同花顺个股「净额」= 流入资金 − 流出资金（全单），同样比东财主力口径偏大。
"""
import json
import re
import urllib.parse
import urllib.request

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _get(url, referer="https://finance.sina.com.cn", timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


# ---------------------------------------------------------------- 新浪：板块资金
_SINA_FENLEI = {"industry": 0, "concept": 1, "region": 2}


def sector_flow_sina(kind="industry", num=60, timeout=10):
    """返回 [{name, pct, main_yi, lead}]，按净流入降序。"""
    f = _SINA_FENLEI.get(kind, 0)
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "MoneyFlow.ssl_bkzj_bk?page=1&num=%d&sort=netamount&asc=0&fenlei=%d" % (num, f))
    raw = _get(url, timeout=timeout)
    rows = json.loads(raw or "[]")
    out = []
    for r in rows:
        try:
            net = float(r.get("netamount") or 0) / 1e8
            pct = float(r.get("avg_changeratio") or 0) * 100
        except (TypeError, ValueError):
            continue
        out.append({"name": (r.get("name") or "").strip(),
                    "pct": round(pct, 2),
                    "main_yi": round(net, 2),
                    # 新浪板块接口不给领涨股，用成交换手最高的代表股兜底
                    "lead": (r.get("ts_name") or "").strip()})
    out.sort(key=lambda x: -x["main_yi"])
    return out


# ---------------------------------------------------------------- 同花顺：个股资金
def stock_flow_ths(ak, timeout=60):
    """返回 [{code,name,close,pct,main_yi,main_pct,turnover}]，按净额降序。

    同花顺全市场一次性给 5000+ 行，一次抓完，不做逐股请求。
    单位：接口给「亿/万」字符串，统一换亿。
    """
    df = ak.stock_fund_flow_individual(symbol="即时")
    out = []
    for _, r in df.iterrows():
        try:
            net_yi = _yi(r.get("净额"))
            amt_yi = _yi(r.get("成交额"))
        except Exception:
            continue
        code = str(r.get("股票代码") or "").zfill(6)
        pct = _pct(r.get("涨跌幅"))
        out.append({"code": code,
                    "name": str(r.get("股票简称") or "").strip(),
                    "close": _num(r.get("最新价")),
                    "pct": pct,
                    "turnover": _pct(r.get("换手率")),
                    "main_yi": net_yi,
                    "main_pct": round(net_yi / amt_yi * 100, 2) if amt_yi else 0.0})
    out.sort(key=lambda x: -x["main_yi"])
    return out


def _num(v):
    try:
        return round(float(str(v).replace("%", "").strip()), 2)
    except (TypeError, ValueError):
        return 0.0


def _pct(v):
    return _num(str(v).replace("%", ""))


def _yi(v):
    """'4.35亿' → 4.35；'-2126.20万' → -0.21262；纯数字按元处理。"""
    if v is None:
        return 0.0
    s = str(v).strip()
    if s in ("", "-", "--"):
        return 0.0
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*(亿|万)?$", s)
    if not m:
        raise ValueError("bad amount: %r" % v)
    x = float(m.group(1))
    unit = m.group(2)
    if unit == "亿":
        return round(x, 4)
    if unit == "万":
        return round(x / 1e4, 4)
    return round(x / 1e8, 4)
