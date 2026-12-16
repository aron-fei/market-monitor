#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据源体检：一条命令回答「今天为啥断、断在哪一层」。

2026-12-16 晚被问「再试一遍为啥断」时的排查路径固化。逐个数据源打印：
  通道 / 结果 / 耗时 / 失败原因，最后给结论。

用法：
  .venv/bin/python3 tools/data_source_probe.py
"""
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

for _k in list(os.environ):
    if "proxy" in _k.lower():
        os.environ.pop(_k, None)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

PROBES = [
    ("东财 push2ex 涨停池", "https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt&Pageindex=0&pagesize=3&sort=fbt%3Aasc&date=20261216", "https://quote.eastmoney.com/"),
    ("东财 push2 行情API", "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=3&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:90+t:2&fields=f12,f14,f3", "https://quote.eastmoney.com/"),
    ("东财 push2 根路径", "https://push2.eastmoney.com/", "https://quote.eastmoney.com/"),
    ("东财 datacenter", "https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_X&columns=ALL&pageSize=1", "https://data.eastmoney.com/"),
    ("东方财富 行情页", "https://quote.eastmoney.com/center/gridlist.html", "https://quote.eastmoney.com/"),
    ("新浪 板块资金", "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_bkzj_bk?page=1&num=2&sort=netamount&asc=0&fenlei=0", "https://finance.sina.com.cn"),
    ("新浪 行情", "https://hq.sinajs.cn/list=sh600000", "https://finance.sina.com.cn"),
    ("同花顺 行情", "https://d.10jqka.com.cn/v6/line/hs_600000/01/last.js", "https://www.10jqka.com.cn"),
    ("腾讯 行情", "https://qt.gtimg.cn/q=sh600000", "https://gu.qq.com"),
]


def fetch(url, referer, ipv4_only=True, timeout=8):
    if ipv4_only:
        orig = socket.getaddrinfo
        socket.getaddrinfo = lambda h, p, f=0, t=0, pr=0, fl=0: orig(
            h, p, socket.AF_INET, t, pr, fl)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return True, r.status, len(body), time.time() - t0, ""
    except urllib.error.HTTPError as e:
        # 404/403 也是「连上了」：能收到 HTTP 状态码就说明 TCP+TLS 通道是通的
        return True, e.code, 0, time.time() - t0, "HTTP %d（通道可连）" % e.code
    except Exception as e:
        return False, 0, 0, time.time() - t0 if "t0" in dir() else 0, "%s: %s" % (
            type(e).__name__, str(e)[:70])
    finally:
        if ipv4_only:
            socket.getaddrinfo = orig


def main():
    print("数据源体检 %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    print("-" * 78)
    rows = []
    for name, url, ref in PROBES:
        ok, code, n, dt, err = fetch(url, ref)
        rows.append((name, ok, code, n, dt, err))
        print("%-18s %-4s http=%-4d %6d B %5.2fs %s" % (
            name, "OK" if ok else "FAIL", code, n, dt, err))
    print("-" * 78)

    # 结论：把「东财 push2 挂、同家其他域名正常」单独点出来
    d = {r[0]: r for r in rows}
    push2 = d.get("东财 push2 行情API")
    root = d.get("东财 push2 根路径")
    pex = d.get("东财 push2ex 涨停池")
    if push2 and not push2[1]:
        if root and root[1]:
            print("判定：push2 域名本身可连（根路径通），仅 /api 行情接口被断")
            print("      → 东财 WAF 对本机出口 IP 的 API 级限流封禁，非网络/DNS/代理问题")
        elif pex and pex[1]:
            print("判定：同属东财的 push2ex 正常，push2 整域名不通 → 该域名对本机封锁")
        else:
            print("判定：东财全线不通 → 检查本机网络出口")
        print("      → 板块/个股资金已降级新浪 + 同花顺（fund_flow_src），报告会标注数据源")
    return 0 if all(r[1] for r in rows[:1]) else 1


if __name__ == "__main__":
    sys.exit(main())
