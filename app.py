# -*- coding: utf-8 -*-
"""市场监控台 Flask 服务

启动: /opt/homebrew/anaconda3/bin/python3 app.py
访问: http://127.0.0.1:8765
"""
import data_fetcher  # 侧效应：清代理环境变量，必须最先导入
import log_util
import v8_guard       # V8 并发保险丝：必须在任何线程起来之前装好，否则会随机猝死
v8_guard.install()

from flask import Flask, jsonify, render_template, request, redirect, url_for, send_file, g
from flask.json.provider import DefaultJSONProvider
from pathlib import Path
import os

import config
import workbench_auth as wauth   # 登录/放行纯逻辑（不 import 就无副作用）
import portfolio
import advisor
import review
import watchlist
import overseas_fetcher  # 多市场（M1 港股 / M2 美股：独立线程，错误隔离不阻塞 A股）
import futures_fetcher  # M3 期货/外盘（独立线程，错误隔离不阻塞 A股）
import futures_strategy  # M5 期货策略（K线缓存 + 四因子打分，ADR-0024）
import linkage  # M4 联动观察（无独立线程，前端 30s 轮询即时聚合）
import fut_advisor  # M6 期货超短顾问（T+0 日内信号，ADR-0026）
import sprite  # M7 短线精灵异动引擎（全局事件流，data_fetcher 直接喂数据）
import mood_engine  # 情绪周期（首板雷达的大盘/情绪闸门）
import board_rank  # M7 板块榜（腾讯官方 speed 涨速字段，替代失效的 THS 板块涨速）
import theme_board  # M10 细分题材引擎（东财概念成分股反向索引，2026-11-05）
import theme_picker  # 2026-11-05 v2：L0 题材趋势 + L1 低位挖掘（纯内存打分）
import news_catalyst  # 2026-11-05 v2：新闻/传闻催化（东财快讯真实源）
import dispatch_diag  # 2026-11-05 体检剩余项：零派单根因诊断（只读）
import strategy_router  # 2026-11-17 ADR-0051：多策略路由（大盘状态→打板/趋势/反转/防守）
import firstboard_setup  # 2026-11-23 ADR-0053：首板蓄势形态评分（涨停前趋势/资金/放量+封板质量）
import genzhuang_scan  # 2026-11-23 ADR-0054：跟庄建仓公式全市场扫描（低位刚拐头）
import resonance  # 2026-11-23 ADR-0055：交叉共振验证（双信号+回测+台账）
import bottom_radar  # M8 底部放量雷达（ADR-0033，缓存+后台刷新，扫描整轮 5~6s）
import board_watch   # 2026-12-01 排单打板监控：雷达扫封板首板 → 用户排单 → 盯封单抛压提醒撤单
import position_watch  # M9 持仓实时跟踪（ADR-0034，交易时段逐帧评估持仓 → 分层操作建议+异动）
import zt_board_stat  # 2026-11-06 开盘啦借鉴：板块强度榜 / 涨停晋级率 / 亏钱效应（纯现算）
import gjd_etf  # 2026-11-06 GJD 宽基 ETF 资金面（国家队是否放量买入 → 推票闸门修正项）
from datetime import datetime, timedelta
import json
import math
import secrets
import threading
import time
import traceback

app = Flask(__name__)
_REPORT_LIVE_CACHE = None   # /api/report_live 的 30 秒缓存（实时报告，2026-12-08）
# 防止浏览器/代理缓存模板（开发期频繁改动，老缓存会导致用户看不到新版）
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.jinja_env.auto_reload = True


# ---- JSON 安全：所有接口都不允许输出 NaN / Infinity 字面量 ----
# 根因（2026-11-06）：东财概念榜里的 pandas NaN 经 float(...) 仍是 nan，
# Python json.dumps 默认 allow_nan=True 会写成 NaN；浏览器 Response.json()
# 严格解析抛 "Unexpected token 'N'"，导致 L0/L1 区整块显示「取数失败」。
# 这里做全局兜底，任何来源的非有限浮点一律降级为 null，而不是让前端 JSON 解析崩掉。
def _json_safe(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in obj]
    return obj


class SafeJSONProvider(DefaultJSONProvider):
    def dumps(self, obj, **kwargs):
        return super().dumps(_json_safe(obj), **kwargs)


app.json = SafeJSONProvider(app)


# ---- 远程访问门禁（config.HOST=0.0.0.0，手机/LAN 需密钥，本机回环放行）----
ACCESS_KEY_FILE = Path(__file__).parent / "data" / "access_key.json"


def _load_access_key():
    """首启生成随机密钥并落盘 data/access_key.json；环境变量 WORKBENCH_KEY 可覆盖。"""
    env_key = os.environ.get("WORKBENCH_KEY", "").strip()
    if env_key:
        return env_key
    try:
        ACCESS_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        if ACCESS_KEY_FILE.exists():
            try:
                ACCESS_KEY_FILE.chmod(0o600)   # 体检 P3-1：密钥文件仅属主可读写
            except OSError as e:
                print(f"[access_key] 收紧权限失败: {e}")
            return json.loads(ACCESS_KEY_FILE.read_text(encoding="utf-8"))["key"]
        key = secrets.token_urlsafe(9)
        ACCESS_KEY_FILE.write_text(
            json.dumps({"key": key}, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            ACCESS_KEY_FILE.chmod(0o600)
        except OSError as e:
            print(f"[access_key] 收紧权限失败: {e}")
        return key
    except Exception as e:
        print(f"[access_key] 读取失败回退默认: {e}")
        return "wb4demo"


ACCESS_KEY = _load_access_key()
LOOPBACK_PREFIXES = ("127.0.0.1", "::1", "localhost")


def _is_loopback(addr):
    return addr.startswith(LOOPBACK_PREFIXES)


# ---- 登录（完整台公网化，2026-11-30）---------------------------------------
# WORKBENCH_PASSWORD_HASH 写 config/secrets.env（bcrypt 风格的 pbkdf2 串，
# 用 scripts/set_workbench_password.py 生成）。配了它就开启登录：
#   本机直连（无代理头）不用登；其余一律要登录后才能碰任何接口。
# 没配口令时保持旧行为：非本机访问要带 ?k=<访问密钥>。
_WB_USER = (os.environ.get("WORKBENCH_USER") or "admin").strip() or "admin"
_WB_PWHASH = (os.environ.get("WORKBENCH_PASSWORD_HASH") or "").strip()
if not _WB_PWHASH:
    _plain = os.environ.get("WORKBENCH_PASSWORD") or ""
    # 允许直接给明文口令（图省事），但只在内存里存哈希，绝不留原文
    _WB_PWHASH = wauth.hash_password(_plain) if _plain else ""
AUTH_ENABLED = bool(_WB_PWHASH)
_login_throttle = wauth.LoginThrottle(limit=5, base_delay=30, max_delay=900)

# ---- 公网只读模式（2026-11-30）--------------------------------------------
# 背景：要把工作台暴露到公网给人看。当前所有写操作都是 POST，但仍有
# 会写盘的 GET（/api/review_deep?archive=1 等）。没有这层，公网任何人可以
# 触发确认买入/卖出、改写账本。PUBLIC_MODE=1 → 只放行只读请求，其余一律 403。
PUBLIC_MODE = str(os.environ.get("PUBLIC_MODE", "")).lower() in ("1", "true", "yes", "on")
# 这些 GET 会落盘 / 改状态，公网模式下一律禁掉
_PUBLIC_DENY_PATHS = ("/api/confirm/", "/api/portfolio", "/api/watchlist",
                      "/api/review_deep", "/api/apply", "/api/manual")
_PUBLIC_DENY_PARAMS = ("archive", "force", "apply", "write", "gen", "refresh",
                       "reset", "rebuild", "sell", "buy")


def _public_readonly_block(path, args, method):
    """公网只读模式下，返回拒绝理由；放行则返回 None。"""
    if method != "GET":
        return "公网演示实例为只读：%s %s 不可用" % (method, path)
    if path.startswith(_PUBLIC_DENY_PATHS):
        return "该接口会改动模拟盘或闸门状态，公网实例已禁用：%s" % path
    hit = [k for k in args.keys() if k.lower() in _PUBLIC_DENY_PARAMS]
    if hit:
        return "该参数会触发写操作，公网实例已禁用：%s" % ",".join(hit)
    return None


def _page_or_json(reason):
    """接口回 JSON、页面回 HTML —— 前端 fetch 拿到 401 会自动跳登录页。"""
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "need_login": True, "error": reason}), 401
    return redirect("/login?next=" + (request.full_path if request.query_string
                                      else request.path))


@app.before_request
def access_gate():
    """三层门，顺序即安全边界：

    1. PUBLIC_MODE=1 → 公开只读演示：不用登录，但只放行只读请求。
    2. 本机直连（无代理头）→ 直接放行，本机运维不用登。
    3. 其余：有效会话 / 正确访问密钥 → 放行；
       没配口令 → 提示带 ?k=；配了口令 → 页面跳 /login、接口 401。

    注意 client_ip 的返回值：隧道会把公网流量伪装成 127.0.0.1，
    只要带了代理头就必须当远端看，不能按回环放行。
    """
    if PUBLIC_MODE:
        why = _public_readonly_block(request.path, request.args, request.method)
        if why:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "readonly": True, "error": why}), 403
            return ("<h3>只读演示实例</h3><p>%s</p>"
                    "<p>本实例仅展示行情与报表，不提供下单/确认等写操作。</p>" % why), 403
        return None

    ip, via_proxy = wauth.client_ip(request.remote_addr or "", request.headers)
    trusted_local = (not via_proxy) and wauth.is_loopback(ip)

    sess_user = None
    if AUTH_ENABLED:
        sess_user = wauth.check_session(request.cookies.get(wauth.COOKIE_SESSION) or "",
                                        _WB_PWHASH)
    q = request.args.get("k", "")
    has_key = bool(q) and secrets.compare_digest(q, ACCESS_KEY)
    if not has_key:
        ck = request.cookies.get("wb_k") or ""
        has_key = bool(ck) and secrets.compare_digest(ck, ACCESS_KEY)
    if has_key and request.args.get("k"):
        g.wb_set_cookie = True          # 首次带 ?k= 访问 → 种 wb_k cookie，后续免带

    verdict = wauth.decide(path=request.path, trusted_local=trusted_local,
                           auth_enabled=AUTH_ENABLED, has_session=bool(sess_user),
                           has_key=has_key, is_api=request.path.startswith("/api/"))
    if verdict == wauth.ALLOW:
        g.wb_user = sess_user
        if not trusted_local and request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
            if origin:
                host = (origin.split("://", 1)[-1]).split("/", 1)[0]
                if host != request.host:
                    return jsonify({"ok": False, "error": "跨站请求已被拒绝"}), 403
        return None
    if verdict == wauth.NEED_KEY:
        # 老行为：没配口令时靠访问密钥。403 页面不回显密钥（体检 P0-1）。
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "access denied: missing key"}), 403
        return ("<h3>访问受限</h3>"
                "<p>本实例尚未设置登录口令。请在地址后追加 "
                "<code>?k=&lt;访问密钥&gt;</code> 后重新打开，"
                "或在 <code>config/secrets.env</code> 配置 "
                "<code>WORKBENCH_PASSWORD_HASH</code> 启用登录。</p>"
                "<p>密钥可在服务本机 <code>data/access_key.json</code> 查看。</p>", 403)
    return _page_or_json("请先登录")


@app.after_request
def no_cache(resp):
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    if getattr(g, "wb_set_cookie", False):
        resp.set_cookie("wb_k", ACCESS_KEY, max_age=60 * 60 * 24 * 30,
                        httponly=True, samesite="Lax")
    sess = getattr(g, "wb_new_session", None)
    if sess:
        secure = request.is_secure or wauth.via_https(request.headers)
        resp.set_cookie(wauth.COOKIE_SESSION, sess, max_age=wauth.SESSION_TTL,
                        httponly=True, samesite="Strict", secure=secure, path="/")
    if getattr(g, "wb_clear_session", False):
        resp.delete_cookie(wauth.COOKIE_SESSION, path="/")
    # 公网可访问时的基础防护头（不需要额外依赖）
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


# ---- 登录路由（完整台公网化，2026-11-30）-----------------------------------
@app.route("/login", methods=["GET"])
def login_page():
    if not AUTH_ENABLED:
        return ("<h3>本实例未启用登录</h3>"
                "<p>只有本机直连可用；外部访问请改用访问密钥，"
                "或在 <code>config/secrets.env</code> 配置 "
                "<code>WORKBENCH_PASSWORD_HASH</code>。</p>"), 200
    nxt = request.args.get("next") or "/"
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    return render_template("login.html", next_url=nxt, username=_WB_USER)


@app.route("/api/login", methods=["POST"])
def api_login():
    if not AUTH_ENABLED:
        return jsonify({"ok": False, "error": "本实例未启用登录"}), 400
    ip, _via = wauth.client_ip(request.remote_addr or "", request.headers)
    wait = _login_throttle.retry_after(ip)
    if wait:
        return jsonify({"ok": False, "error": "尝试过于频繁，请 %d 秒后再试" % wait,
                        "retry_after": wait}), 429
    payload = request.get_json(silent=True) or request.form or {}
    user = (payload.get("user") or "").strip()
    pwd = payload.get("password") or ""
    user_ok = secrets.compare_digest(user.encode("utf-8"), _WB_USER.encode("utf-8"))
    if not (user_ok and wauth.verify_password(pwd, _WB_PWHASH)):
        locked = _login_throttle.note_failure(ip)
        msg = "用户名或口令不正确"
        if locked:
            msg += "；连续失败已锁定 %d 秒" % locked
        return jsonify({"ok": False, "error": msg}), (429 if locked else 401)
    _login_throttle.reset(ip)
    _login_throttle.prune()
    g.wb_new_session = wauth.make_session(_WB_USER, _WB_PWHASH)
    nxt = payload.get("next") or "/"
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    return jsonify({"ok": True, "redirect": nxt})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    g.wb_clear_session = True
    return jsonify({"ok": True})


@app.route("/logout")
def logout_page():
    g.wb_clear_session = True
    return redirect("/login")

md = data_fetcher.MarketData()
adv = advisor.Advisor(md)
hk = overseas_fetcher.HkData()   # 港股行情（独立线程，随服务启动）
us = overseas_fetcher.UsData()   # 美股隔夜行情（独立线程，随服务启动）
fut = futures_fetcher.FuturesData()  # 国内期货+外盘商品（M3，独立线程）
fut_strategy = futures_strategy.FuturesStrategy(fut)  # M5 期货策略（消费 fut 行情 + 日K缓存）
lk = linkage.LinkageData(md, hk, us, fut)  # M4 联动观察（无独立线程，聚合）
fadv = fut_advisor.instance(fs=fut_strategy)  # M6 超短顾问（消费 fut_strategy 主连日K算 ATR）
brank = board_rank.instance()  # M7 板块榜（腾讯官方涨速，喂 sprite）
tboard = theme_board.instance()  # M10 细分题材反向索引（缓存优先，失败降级行业兜底）

# M7 短线精灵：注入「关注股」来源（自选股池 + 持仓）→ 这些股的任何异动弹最高级提醒
def _sprite_focus():
    codes = set()
    try:
        codes |= {str(i.get("code")) for i in watchlist.list_items() if i.get("code")}

    except Exception as _e:
        log_util.quiet_warn("app.py:123", _e)

    try:
        codes |= {str(p.get("code")) for p in portfolio.list_positions() if p.get("code")}

    except Exception as _e:
        log_util.quiet_warn("app.py:127", _e)

    return codes


sprite.instance().set_focus_provider(_sprite_focus)


# M7 首板雷达·大盘/情绪闸门（根据大盘温度 + 情绪周期，决定首板预警是否发声）
def _sprite_market_gate():
    """返回 {"allow","reason","temp","stage"}：冰点/退潮/空仓防守 或 大盘温度过低时限制首板预警。"""
    try:
        b = md.snapshot().get("breadth") or {}
        up, down = b.get("up"), b.get("down")
        temp = round(float(up) / float(up + down) * 100.0, 1) if (up or down) else None
        stage = (mood_engine.cycle_judge(md) or {}).get("stage", "")
        # 限制条件：情绪处于防守阶段
        if stage in config.SPRITE_FB_GATE_STAGES:
            return {"allow": False, "reason": f"情绪处于【{stage}】防守段，限制首板接力",
                    "temp": temp, "stage": stage}
        # 限制条件：大盘温度过低（跌多涨少）
        if temp is not None and temp < config.SPRITE_FB_GATE_TEMP:
            return {"allow": False, "reason": f"大盘温度 {temp}% 偏低（<{config.SPRITE_FB_GATE_TEMP}%），限制首板接力",
                    "temp": temp, "stage": stage}
        return {"allow": True, "reason": f"大盘温度 {temp}% · 情绪【{stage}】· 允许首板预警",
                "temp": temp, "stage": stage}
    except Exception as e:
        print(f"[sprite-gate] 取数失败: {type(e).__name__}: {e}")
        return {"allow": True, "reason": "闸门取数异常，默认放行", "temp": None, "stage": None}


sprite.instance().set_market_gate_provider(_sprite_market_gate)

# ============================================================================
# 2026-11-05 首板雷达 v2：L0 / L1 策略依赖
# 全部走「低频后台刷新 + 内存只读」，绝不阻塞 20s 一轮的全A帧。
# ============================================================================
nc = news_catalyst.instance()          # 新闻 / 传闻催化（东财快讯真实源）
_trend_lock = threading.Lock()
_trend_names = []
_prev_zt_lock = threading.Lock()
_prev_zt_cache = {"date": "", "source_date": "", "codes": [], "items": []}
PREV_ZT_FILE = config.BASE_DIR / "data" / "prev_zt.json"


def _prev_zt_codes():
    """供 L2 排除连板接力：只读内存。取不到时返回空集（fail-open，不编造）。"""
    with _prev_zt_lock:
        return set(_prev_zt_cache["codes"])


def _prev_zt_items():
    """昨日涨停池分层明细（code + 连板数），供晋级率按层级统计。

    老缓存只有 codes 没有 items，此时返回空列表，晋级率退化为单一总口径并在
    payload 里标 prev_ladder_known=False —— 不拿总口径冒充「1板→2板」分层。
    """
    with _prev_zt_lock:
        return list(_prev_zt_cache.get("items") or [])


def _trend_names_provider():
    with _trend_lock:
        return list(_trend_names)


def _refresh_trend_names():
    """每 60s 重算 L0 趋势题材名，供 L2 事件打标签（不重算全A快照）。"""
    global _trend_names
    try:
        groups = _build_zt_theme_groups(md.snapshot(), brank.snapshot())
        names = [x["name"] for x in theme_picker.rank_trends(groups, heat=nc.heat())]
        with _trend_lock:
            _trend_names = names
    except Exception as e:
        print(f"[strategy] 趋势题材刷新失败: {type(e).__name__}: {e}")


def _refresh_prev_zt():
    """每日取上一交易日涨停池 → 排除「连板接力」（不是当天第一次涨停）。

    网络失败时保留旧缓存；完全没有则留空并在 /api/health 标注，绝不编造。
    """
    today = datetime.now().strftime("%Y%m%d")
    with _prev_zt_lock:
        if _prev_zt_cache["date"] == today and _prev_zt_cache["codes"]:
            return
    try:
        if PREV_ZT_FILE.exists():
            d = json.loads(PREV_ZT_FILE.read_text(encoding="utf-8"))
            # 必须带 items（分层明细）才算完整；老版本只写了 codes，
            # 缺 items 就走网络重取，否则当天的分层晋级率会一直是空。
            if d.get("date") == today and d.get("codes") and d.get("items"):
                with _prev_zt_lock:
                    _prev_zt_cache.update(d)
                return
    except Exception as e:
        print(f"[strategy] 读昨日涨停缓存失败: {type(e).__name__}: {e}")
    try:
        import akshare as ak
        day = datetime.now() - timedelta(days=1)
        for _ in range(8):
            if day.weekday() >= 5:
                day -= timedelta(days=1)
                continue
            ds = day.strftime("%Y%m%d")
            try:
                df = ak.stock_zt_pool_em(date=ds)
            except Exception as e:
                print(f"[strategy] 涨停池 {ds} 拉取失败: {type(e).__name__}: {e}")
                day -= timedelta(days=1)
                continue
            if df is not None and len(df):
                codes = sorted({str(c).strip().zfill(6)
                                for c in df["代码"].astype(str).tolist()})
                # 分层明细：晋级率要按「昨 N 板 → 今 N+1 板」统计，只存 codes 做不到
                items = []
                try:
                    lb_col = "连板数" if "连板数" in df.columns else None
                    for _, row in df.iterrows():
                        c = str(row.get("代码") or "").strip().zfill(6)
                        if not c:
                            continue
                        lb = row.get(lb_col) if lb_col else 1
                        try:
                            lb = int(float(lb))
                        except (TypeError, ValueError):
                            lb = 1
                        items.append({"code": c, "name": str(row.get("名称") or ""),
                                      "lianban": max(lb, 1)})
                except Exception as e:
                    print(f"[strategy] 昨日涨停分层解析失败: {type(e).__name__}: {e}")
                    items = []
                # akshare 涨停池偶发同股重复行（实测 84 行 / 82 只），按代码去重取最高连板，
                # 否则分层晋级率的分母会被虚增。
                if items:
                    best = {}
                    for it in items:
                        prev = best.get(it["code"])
                        if prev is None or it["lianban"] > prev["lianban"]:
                            best[it["code"]] = it
                    items = sorted(best.values(), key=lambda x: (-x["lianban"], x["code"]))
                data = {"date": today, "source_date": ds, "codes": codes, "items": items}
                with _prev_zt_lock:
                    _prev_zt_cache.update(data)
                PREV_ZT_FILE.parent.mkdir(parents=True, exist_ok=True)
                PREV_ZT_FILE.write_text(json.dumps(data, ensure_ascii=False),
                                        encoding="utf-8")
                print(f"[strategy] 昨日涨停基线 {ds}: {len(codes)} 只 / 分层 {len(items)} 条")
                return
            day -= timedelta(days=1)
        print("[strategy] 近 8 天未取到涨停池，首板基线暂空（fail-open，不编造）")
    except Exception as e:
        print(f"[strategy] 昨日涨停基线失败: {type(e).__name__}: {e}")


def _strategy_worker():
    # 启动首分钟每 10s 刷一次（此时板块榜/涨停池刚就绪，避免题材标签空窗），之后 60s
    tick = 0
    while True:
        _refresh_trend_names()
        _refresh_prev_zt()
        tick += 1
        time.sleep(10 if tick < 6 else 60)


def start_strategy():
    threading.Thread(target=_strategy_worker, name="strategy-v2", daemon=True).start()
    nc.start()


sprite.instance().set_prev_zt_provider(_prev_zt_codes)
sprite.instance().set_trend_provider(_trend_names_provider)

# M9 持仓实时跟踪（ADR-0034）：
#  ①持仓来源 = 50 万模拟盘 backtest_database.json（策略建议的短线持仓，只读）
#  ②大盘温度来源 = 复用已缓存的 dashboard 宽度（涨家数占比），零额外请求
pwatch = position_watch.instance()


def _pwatch_mkt_temp():
    """大盘温度代理：涨家数 / (涨+跌) × 100（与 advisor 情绪档同向，取已缓存的宽度数据）。"""
    try:
        b = md.snapshot().get("breadth") or {}
        up, down = b.get("up"), b.get("down")
        if not up and not down:
            return None
        return round(float(up) / float(up + down) * 100.0, 2)
    except Exception as e:
        print(f"[position_watch] 大盘温度取数失败: {type(e).__name__}: {e}")
        return None


pwatch.set_mkt_temp_provider(_pwatch_mkt_temp)

# GJD 宽基 ETF 资金面（2026-11-06）：独立线程 60s（非交易时段 5 分钟）刷新，
# 与大盘行情相互隔离——腾讯 ETF 取数失败只让本卡片降级，不影响其他 tab。
gjd = gjd_etf.instance()

# 构建戳（ADR-0023）— 每次进程启动变化，用于检测内置浏览器快照陈旧问题
BUILD_ID = datetime.now().strftime("%H%M%S") + "-" + secrets.token_hex(2).upper()
STARTED_AT = time.time()


# ---- 只读慢接口 TTL 缓存（体检 P1-1） ------------------------------------
# /api/review 与 /api/daily_review 原为同步直调，内部多次拉 K 线/实时行情，
# 实测稳定 11~13s 且无缓存无兜底。这里统一加 TTL + stale-on-error：
# 命中直接返回；生成失败时优先回吐上一次成功值并标注 _warning，前端不白屏。
_SLOW_CACHE = {}
_SLOW_LOCK = threading.Lock()


def _cached(key, ttl, producer, force=False):
    now = time.time()
    with _SLOW_LOCK:
        hit = _SLOW_CACHE.get(key)
        if not force and hit and (now - hit["at"]) < ttl:
            return {**hit["data"], "_cache": {"hit": True,
                                             "age_s": round(now - hit["at"], 1)}}, 200
    try:
        data = producer()
        if not isinstance(data, dict):
            data = {"data": data}
        with _SLOW_LOCK:
            _SLOW_CACHE[key] = {"at": time.time(), "data": data}
        return {**data, "_cache": {"hit": False, "age_s": 0}}, 200
    except Exception as e:
        print(f"[slow-cache] {key} 生成失败: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        with _SLOW_LOCK:
            old = (_SLOW_CACHE.get(key) or {}).get("data")
        if old:
            return {**old, "_cache": {"hit": True, "stale": True},
                    "_warning": f"{type(e).__name__}: {e}"}, 200
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}, 502


@app.route("/")
def index():
    # 监控台已融入工作台（左侧 Tab 切换），首页直接跳转
    return redirect(url_for("workbench"))


@app.route("/workbench")
def workbench():
    return render_template("workbench.html", build_id=BUILD_ID)


def _build_zt_board_groups(md_snap, brank_snap):
    """涨停池按板块分组聚合（M-涨停池优化）：
       每个板块 -> 涨停个数 / 最高连板数 / 板块当天净流入(亿) / 板块涨速(%) / 领涨股。
       板块行情（净流入/涨速）来自腾讯板块榜 board_rank，按「行业名」模糊匹配东财 industry。
    """
    zt = md_snap.get("zt_pool_all") or md_snap.get("zt_pool") or []
    boards = (brank_snap or {}).get("boards") or []
    # 板块榜按 name 建索引（hy 行业 / gn 概念）
    board_by_name = {}
    for b in boards:
        nm = (b.get("name") or "").strip()
        if nm:
            board_by_name.setdefault(nm, b)

    def match_board(industry):
        """返回 (板块, 匹配方式)。匹配方式供前端标注「近似」，不把映射结果伪装成精确值。

        2026-11-06：腾讯行业榜实测只返回 31 个板块，东财一级行业名与之并不一一对应
        （如「光伏设备」腾讯榜无此项 → 落到别名「电力设备」）。此前没暴露匹配方式，
        导致「光伏设备」与「电力」共用同一板块的净额/涨速/领涨，看起来像数据错乱。
        """
        if not industry:
            return {}, ""
        if industry in board_by_name:
            return board_by_name[industry], "exact"
        # 模糊匹配：一方包含另一方（东财「半导体」vs 腾讯概念「半导体」等）
        for nm, b in board_by_name.items():
            if nm and (nm in industry or industry in nm):
                return b, "fuzzy"
        # 回退：东财行业名 → 腾讯一级行业别名表（解决「工业金属→有色金属」等命名差异）
        alias_map = getattr(config, "ZT_INDUSTRY_TO_TENCENT_BOARD", {})
        alias = alias_map.get(industry)
        if not alias:
            # 前缀兜底：应对东财行业名被截断（如「家电零部」→「家电零部件」）
            for k, v in alias_map.items():
                if k and (industry.startswith(k) or k.startswith(industry)):
                    alias = v
                    break
        if alias and alias in board_by_name:
            return board_by_name[alias], "alias"
        return {}, ""

    groups = {}
    for s in zt:
        ind = (s.get("industry") or "").strip() or "未分类"
        g = groups.get(ind)
        if g is None:
            g = groups[ind] = {
                "industry": ind, "count": 0, "max_lianban": 0,
                "netflow_yi": None, "speed": None, "zdf": None,
                "lead": None, "lead_pct": None, "type": None, "stocks": [],
            }
        g["count"] += 1
        lb = s.get("lianban") or 1
        g["max_lianban"] = max(g["max_lianban"], lb)
        g["stocks"].append({
            "name": s.get("name"), "code": s.get("code"),
            "lianban": lb, "pct": s.get("pct"),
            "amount_yi": s.get("amount_yi"), "first_time": s.get("first_time"),
            # v2：行业维度下钻表格与题材维度共用列，字段补齐
            "fund_yi": s.get("fund_yi"), "industry": ind,
            "turnover": s.get("turnover"),
        })
    # 匹配板块行情指标
    for ind, g in groups.items():
        b, how = match_board(ind)
        if b:
            g["netflow_yi"] = b.get("netflow_yi")
            g["speed"] = b.get("speed")
            g["zdf"] = b.get("zdf")
            g["lead"] = b.get("lead")
            g["lead_pct"] = b.get("lead_pct")
            g["type"] = b.get("type")
            g["board_name"] = b.get("name")
            g["board_match"] = how       # exact / fuzzy / alias，前端非 exact 标 ~
    # 组内股票按连板数降序
    for g in groups.values():
        g["stocks"].sort(key=lambda x: (-(x.get("lianban") or 1), str(x.get("first_time") or "")))
    # 板块排序：最高连板降序 → 涨停个数降序（连板数从高往下排）
    return sorted(groups.values(), key=lambda x: (-x["max_lianban"], -x["count"]))


def _build_zt_theme_groups(md_snap, brank_snap):
    """细分题材涨停分布（2026-11-05 v2）：一股可属多个题材，按涨停家数降序。

    kind: concept=东财产业概念 / rule=显式规则 / name=字辈自动发现 / industry=行业兜底
    行业兜底保证「索引未就绪」时也不丢票；concept 组附带东财概念榜的今日涨跌幅、
    领涨股、涨跌家数，并用成分股主行业补上腾讯板块榜的净流入与涨速。
    """
    zt = md_snap.get("zt_pool_all") or md_snap.get("zt_pool") or []
    alias = getattr(config, "ZT_THEME_ALIASES", {})
    ind_meta = {g["industry"]: g for g in _build_zt_board_groups(md_snap, brank_snap)}

    rule_map = theme_board.rule_themes(zt)
    auto_map = theme_board.auto_name_themes(zt)
    # 预先算好每只票的题材名，避免 O(n²)
    tags = {}
    for s in zt:
        code = str(s.get("code") or "")
        names, kinds = [], {}
        for t in tboard.themes_for(code):
            # 双保险：旧缓存里可能残留风格/统计型伪概念，聚合层再挡一次
            if theme_board._is_pseudo(t):
                continue
            nm = alias.get(t, t)
            if nm not in names:
                names.append(nm)
                kinds[nm] = "concept"
        for nm, members in list(rule_map.items()) + list(auto_map.items()):
            if any(str(m.get("code") or "") == code for m in members) and nm not in names:
                names.append(nm)
                kinds[nm] = "rule" if nm in rule_map else "name"
        if not names:
            nm = (s.get("industry") or "未分类").strip() or "未分类"
            names, kinds = [nm], {nm: "industry"}
        tags[code] = [(nm, kinds[nm]) for nm in names]

    groups = {}
    for s in zt:
        code = str(s.get("code") or "")
        lb = s.get("lianban") or 1
        item = {
            "name": s.get("name"), "code": code, "lianban": lb,
            "pct": s.get("pct"), "amount_yi": s.get("amount_yi"),
            "fund_yi": s.get("fund_yi"), "first_time": s.get("first_time"),
            "industry": s.get("industry"), "break_count": s.get("break_count"),
            "turnover": s.get("turnover"),
        }
        for nm, kind in tags.get(code, []):
            g = groups.get(nm)
            if g is None:
                g = groups[nm] = {
                    "name": nm, "kind": kind, "count": 0, "max_lianban": 0,
                    "zdf": None, "lead": None, "lead_pct": None,
                    "up_count": None, "down_count": None,
                    "netflow_yi": None, "speed": None,
                    "stocks": [], "_codes": set(), "_ind": {},
                }
            if code in g["_codes"]:
                continue
            g["_codes"].add(code)
            g["count"] += 1
            g["max_lianban"] = max(g["max_lianban"], lb)
            g["stocks"].append(item)
            ind = (s.get("industry") or "").strip()
            if ind:
                g["_ind"][ind] = g["_ind"].get(ind, 0) + 1

    # 补行情：concept 用东财概念榜元信息（取组内 rank 最小者）；资金/涨速用主行业近似
    meta_cache = {}
    for nm, g in groups.items():
        if g["kind"] == "concept":
            # 反查该合并题材对应的原始概念名，取排名最靠前的行情
            cands = [nm] + [k for k, v in alias.items() if v == nm]
            best = None
            for c in cands:
                m = tboard.meta(c)
                if m and (best is None or m.get("rank", 9999) < best.get("rank", 9999)):
                    best = m
            meta_cache[nm] = best or {}
            if best:
                g["zdf"] = best.get("zdf")
                g["lead"] = best.get("lead") or None
                g["lead_pct"] = best.get("lead_pct")
                g["up_count"] = best.get("up_count")
                g["down_count"] = best.get("down_count")
        # 主行业 → 腾讯板块榜净流入/涨速；行业兜底组直接用行业行情
        if g["_ind"]:
            main_ind = max(g["_ind"].items(), key=lambda x: x[1])[0]
            im = ind_meta.get(main_ind, {})
            # 题材级没有权威资金流字段，用成分股「主行业」的腾讯板块榜数据近似，
            # 并在 payload 里标明 proxy_industry，前端 label 会带「近似」二字，不伪装。
            g["netflow_yi"] = im.get("netflow_yi")
            g["speed"] = im.get("speed")
            g["proxy_industry"] = main_ind if g["kind"] != "industry" else None
            # 透传行业→腾讯板块的匹配方式，前端据此标 ~（近似），不伪装精确
            g["board_name"] = im.get("board_name")
            g["board_match"] = im.get("board_match")
            if g["kind"] == "industry":
                g["zdf"] = im.get("zdf")
                g["lead"] = im.get("lead")
                g["up_count"] = None
                g["down_count"] = None
        g["stocks"].sort(key=lambda x: (-(x.get("lianban") or 1),
                                       str(x.get("first_time") or "")))
        del g["_codes"], g["_ind"]
    # 用户要求：涨停家数最多的板块排最前；同数再比最高连板、板块涨幅
    return sorted(groups.values(),
                  key=lambda x: (-x["count"], -x["max_lianban"], -(x["zdf"] or 0)))


@app.route("/api/dashboard")
def api_dashboard():
    snap = md.snapshot()
    try:
        import em_snapshot
        snap["sectors_meta"] = em_snapshot.snapshot_meta()
    except Exception:
        snap["sectors_meta"] = {"source": "none", "asof": 0, "stale": True}
    try:
        brank_snap = brank.snapshot()
        groups_ind = _build_zt_board_groups(snap, brank_snap)
        groups_theme = _build_zt_theme_groups(snap, brank_snap)
        # 2026-11-06 开盘啦借鉴：板块强度榜（本地口径，0-10000）+ 名次变化
        # 名次变化依赖 data/zt_strength_history.jsonl（5 分钟一档），无历史则 None
        st_theme = zt_board_stat.annotate(groups_theme, "theme")
        st_ind = zt_board_stat.annotate(groups_ind, "industry")
        snap["zt_theme_groups"] = st_theme["groups"]
        snap["zt_board_groups"] = st_ind["groups"]
        snap["zt_strength_meta"] = {
            "scale": "local",
            "max": zt_board_stat.STRENGTH_MAX,
            "has_history": bool(st_theme["has_history"] or st_ind["has_history"]),
            "bucket": st_theme["bucket"],
            # 腾讯板块榜实测可用条数：行业名对不上时靠近似映射，前端据此提示
            "board_total": len((brank_snap or {}).get("boards") or []),
            "note": ("强度为本地口径：涨停家数34% / 最高连板20% / 涨幅18% / 涨速12% / 净额16% "
                     "加权到 0-10000，缺失维度剔除后重归一（不补 0）。不是开盘啦官方数值。"),
        }
    except Exception as e:
        print(f"[dashboard] 涨停池板块分组失败: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        snap["zt_board_groups"] = []
        snap["zt_theme_groups"] = []
        snap["zt_strength_meta"] = {"scale": "local", "has_history": False,
                                   "note": "板块强度计算失败，仅展示原始分组"}
    try:
        snap["zt_promotion"] = zt_board_stat.promotion_stats(
            snap.get("zt_pool_all") or snap.get("zt_pool") or [],
            _prev_zt_codes(), prev_items=_prev_zt_items(),
            full_rows=md.get_full_rows()[0])
        snap["zt_zha_rate"] = zt_board_stat.zha_rate(snap.get("zt_count"), snap.get("zb_count"))
        snap["prev_zt"] = {"count": len(_prev_zt_codes()),
                           "source_date": _prev_zt_cache.get("source_date"),
                           "ladder_known": bool(_prev_zt_items())}
    except Exception as e:
        print(f"[dashboard] 晋级率计算失败: {type(e).__name__}: {e}")
        snap["zt_promotion"] = None
        snap["zt_zha_rate"] = None
    try:
        snap["theme_status"] = tboard.snapshot()
    except Exception as e:
        print(f"[dashboard] 题材状态读取失败: {type(e).__name__}: {e}")
        snap["theme_status"] = {"state": "degraded", "err": str(e)[:120]}
    # GJD 资金面摘要：只带 core 池关键字段，明细走 /api/gjd 独立接口
    try:
        g = gjd.snapshot()
        c = g.get("core") or {}
        snap["gjd"] = {
            "ok": bool(g.get("ok")),
            "reason": g.get("reason") or "",
            "asof": g.get("asof"),
            "session": g.get("session"),
            "ratio": c.get("ratio"),
            "net_buy_yi": c.get("net_buy_yi"),
            "amount_yi": c.get("amount_yi"),
            "pct": c.get("pct"),
            "level": c.get("level"),
            "level_code": c.get("level_code"),
            "score": c.get("score"),
            "count": c.get("count"),
            "net_cover": c.get("net_cover"),
            "base_stale": bool((g.get("base") or {}).get("stale")),
            "base_trade_date": (g.get("base") or {}).get("trade_date") or "",
        }
    except Exception as e:
        print(f"[dashboard] GJD 摘要读取失败: {type(e).__name__}: {e}")
        snap["gjd"] = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
    return jsonify(snap)


@app.route("/api/report_live")
def api_report_live():
    """【2026-12-08】实时报告：把原「定时定点」报告的骨架搬进工作台，随时可看。

    用户原话：报告很多内容工作台已经有了，而且定时生成天然滞后。这里直接用工作台同一份
    东财全市场快照（em_snapshot）现算，30 秒缓存，不再等 09:25/10:40/13:40/14:40 四个时点。
    覆盖：盘面宽度/涨停结构、行业资金榜、尾盘抢筹候选（次日涨停预期）。
    时段报告的 txt/html 归档仍保留，用于事后复盘追溯。
    """
    import em_snapshot
    global _REPORT_LIVE_CACHE
    now = time.time()
    if _REPORT_LIVE_CACHE and now - _REPORT_LIVE_CACHE["ts"] < 30:
        return jsonify(_REPORT_LIVE_CACHE["payload"])
    try:
        snap = md.snapshot()
        boards = em_snapshot.sector_board()
        picks = em_snapshot.tail_alpha_picks()
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500

    try:
        _meta = em_snapshot.snapshot_meta()
    except Exception:
        _meta = {"source": "none", "asof": 0, "stale": True}
    stale_note = ""
    if _meta.get("stale") and _meta.get("asof"):
        _lag = int((time.time() - float(_meta["asof"])) / 60)
        stale_note = (f"<div class='nl-stale'>⚠️ 东财实时接口当前不可用（限流/断连），"
                      f"以下为 {_lag} 分钟前的磁盘快照，仅供参考。</div>")
    elif _meta.get("stale"):
        stale_note = "<div class='nl-stale'>⚠️ 东财实时接口当前不可用，暂无快照可展示。</div>"

    b = snap.get("breadth") or {}
    up, down, flat = b.get("up") or 0, b.get("down") or 0, b.get("flat") or 0
    zt, zb, dt = snap.get("zt_count") or 0, snap.get("zb_count") or 0, snap.get("dt_count") or 0
    zb_rate = (zb / (zt + zb) * 100) if (zt + zb) else 0.0

    def yi(v):
        return f"{v/1e8:+.2f}亿"

    rows = "".join(
        f"<tr><td>{i+1}</td><td class='nl-name'>{bd['plate']}</td>"
        f"<td class='{'up' if bd['pct'] >= 0 else 'dn'}'>{bd['pct']:+.2f}%</td>"
        f"<td class='{'up' if bd['netin'] >= 0 else 'dn'}'>{yi(bd['netin'])}</td>"
        f"<td>{bd['zt']}</td><td class='dim'>{bd['up']}/{bd['n']}</td></tr>"
        for i, bd in enumerate(boards[:8]))

    cards = ""
    for i, x in enumerate(picks):
        cards += (
            f"<div class='nl-pick'><div class='nl-pick-hd'><b>{x['name']}</b>"
            f"<span class='dim'>{x['symbol']} · {x['plate']['plate']}</span></div>"
            f"<div class='nl-pick-mid'><span class='up'>{x['pct']:+.2f}%</span>"
            f"<span>主力净流入 <b class='{'up' if x['netin'] >= 0 else 'dn'}'>{yi(x['netin'])}</b>"
            f"（占比 {x['netin_pct']:.1f}%）</span>"
            f"<span>涨速 {x['speed']:+.2f}% · 换手 {x['turnover']:.1f}% · 成交 {x['amt']/1e8:.0f}亿</span>"
            f"<span class='score'>抢筹分 {x['score']:.0f}</span></div>"
            f"<div class='nl-pick-logic'>{em_snapshot.tail_thesis(x)}</div></div>")

    html = f"""
<div class="nl-wrap">
  {stale_note}
  <div class="nl-hd">数据时点 <b>{snap.get('time','--')}</b> · 东财全市场实时口径 · 30 秒刷新
    <span class="dim">（取代定时报告：不再等固定时点，盘中随时看）</span></div>
  <div class="nl-cards">
    <div class="nl-card"><span class="dim">涨跌家数</span><b>红 {up} / 绿 {down} / 平 {flat}</b></div>
    <div class="nl-card"><span class="dim">涨停 / 炸板</span><b>{zt} 家 · 炸板率 {zb_rate:.0f}%</b></div>
    <div class="nl-card"><span class="dim">跌停</span><b>{dt} 家</b></div>
    <div class="nl-card"><span class="dim">最强板块</span><b>{boards[0]['plate'] if boards else '--'}</b></div>
  </div>
  <h4>行业资金榜（主力净流入 + 涨停家数）</h4>
  <table class="nl-tbl"><thead><tr><th>#</th><th>板块</th><th>涨幅</th><th>主力净流入</th><th>涨停</th><th>上涨/成分</th></tr></thead>
  <tbody>{rows}</tbody></table>
  <h4>尾盘抢筹候选 · 次日涨停预期 <span class="dim">（实时，非 14:40 定点）</span></h4>
  {cards or '<div class="dim" style="padding:8px">当前无满足条件的抢筹票（需：涨幅 2.5%~9.5% 未封板 + 主力净流入≥0.3亿且占比≥2% + 成交≥8亿 + 换手 3%~40% + 尾盘涨速≥0）</div>'}
</div>"""
    payload = {"ok": True, "time": snap.get("time"), "html": html,
               "picks": [{"symbol": x["symbol"], "name": x["name"], "plate": x["plate"]["plate"],
                          "pct": x["pct"], "score": x["score"]} for x in picks]}
    _REPORT_LIVE_CACHE = {"ts": now, "payload": payload}
    return jsonify(payload)


@app.route("/api/gjd")
def api_gjd():
    """GJD（国家队/汇金系）宽基 ETF 资金面：放量倍数 + 主动净买入 + 梯队。

    数据来源自建（不依赖第三方站点可用性）：
      · 基准：第三方每日快照（20 日均额 + 日内成交额分布曲线），本地缓存
      · 实时：腾讯行情（与全 A 同源）
    指标口径见 gjd_etf.py 顶部注释；「放量但净卖出」判为出货，这是相对第三方的额外区分。
    """
    snap = gjd.snapshot()
    if request.args.get("refresh") == "1":
        try:
            snap = gjd.refresh()
        except Exception as e:
            print(f"[gjd] 手动刷新失败: {type(e).__name__}: {e}")
    return jsonify(snap)


@app.route("/api/global")
def api_global():
    """多市场行情：hk=M1 港股 / us=M2 美股隔夜 / fut=M3 国内期货+外盘商品。"""
    mk = (request.args.get("mk") or "hk").lower()
    if mk == "hk":
        return jsonify(hk.snapshot())
    if mk == "us":
        return jsonify(us.snapshot())
    if mk == "fut":
        return jsonify(fut.snapshot())
    return jsonify({"ok": False, "error": f"market '{mk}' 尚未接入"})


@app.route("/api/linkage")
def api_linkage():
    """M4 联动观察（A 股第 14 tab）：聚合 md/hk/us/fut + 映射表 → 三区块数据。"""
    return jsonify(lk.build())


@app.route("/api/dragon")
def api_dragon():
    return jsonify(md.dragon_radar())


@app.route("/api/theme_arb")
def api_theme_arb():
    """题材联动·短线套利（M1）：题材库龙头触发(≥2板) → 同题材成分股实时扫描。
    竞价倍数列 M1 降级(无竞价归档)，以高开幅度/量比/距涨停代理抢筹。"""
    import theme_arb
    try:
        return jsonify(theme_arb.scan(md))
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/api/advisor")
def api_advisor():
    return jsonify(adv.advise())


@app.route("/api/sprite")
def api_sprite():
    """M7 短线精灵：异动事件流（游标增量拉取）+ 4 组榜单 + 板块涨速榜。

    前端以 ?since=<seq> 拉增量用于弹窗提醒，首次不带 since 拉最近 200 条。
    """
    try:
        since = int(request.args.get("since") or 0)
    except (TypeError, ValueError):
        since = 0
    try:
        limit = min(int(request.args.get("limit") or 200), 400)
    except (TypeError, ValueError):
        limit = 200
    snap = sprite.instance().snapshot(since=since, limit=limit)
    snap["board_rank_at"] = brank.snapshot().get("last_update")
    snap["board_total"] = len(brank.snapshot().get("boards") or [])
    # 盘前/收盘没有全 A 帧喂入时，sprite 内部基线尚未刷新。用 app 层权威缓存覆盖，
    # 避免前端把「昨日涨停基线」显示成 0 只（真实 84 只）造成误导。
    fb = snap.setdefault("fb", {})
    fb["prev_zt_count"] = len(_prev_zt_codes())
    fb["prev_zt_day"] = _prev_zt_cache.get("source_date", "")
    fb["trends"] = _trend_names_provider()[:12] or fb.get("trends") or []
    return jsonify(snap)


@app.route("/api/dispatch_diag")
def api_dispatch_diag():
    """体检剩余项：把「报告 ready 但零派单」从黑盒变成逐时段可自查的结论。只读。"""
    payload, code = _cached("dispatch_diag", 60, dispatch_diag.diagnose)
    return jsonify(payload), code


@app.route("/api/strategy_router")
def api_strategy_router():
    """ADR-0051 策略罗盘：当前大盘状态→该用哪种策略（纯展示，只读）。
    温度取最新 order_plan（派单引擎权威口径），情绪/涨跌停取实时快照。
    """
    def produce():
        temp = None
        try:
            import glob as _glob
            plans = sorted(_glob.glob(str(config.REPORTS_DIR / "order_plan_*.json")))
            if plans:
                with open(plans[-1], encoding="utf-8") as _f:
                    _d = json.load(_f)
                temp = _d.get("market_temp")
        except Exception as _e:
            print("[strategy_router] 读温度失败: %s" % _e)
        snap = md.snapshot() or {}
        stage = ""
        try:
            _cy = mood_engine.cycle_judge(snap)
            stage = (_cy or {}).get("stage", "")
        except Exception as _e:
            print("[strategy_router] 情绪阶段失败: %s" % _e)
        route = strategy_router.judge_mode(
            temp=temp, stage=stage,
            broken_ratio=snap.get("broken_ratio"),
            limit_down=snap.get("limit_down"),
            up=snap.get("up_count", snap.get("rise_count")),
            down=snap.get("down_count", snap.get("fall_count")),
        )
        # 今日派单/确认单状态（2026-11-17）：让「为什么没弹确认框」在第一屏可见。
        # 弹窗只认 pending_buy_confirm_*.json，而它由 buy_candidates 落地；两者都可能为 0。
        dispatch = {"buys": 0, "stages": [], "pending": 0, "verdict": "", "reason": ""}
        try:
            import glob as _g2
            today_tag = datetime.now().strftime("%Y%m%d")
            _notes = []
            for pf in sorted(_g2.glob(str(config.REPORTS_DIR / "order_plan_*.json"))):
                pd = json.load(open(pf, encoding="utf-8"))
                nb = len(pd.get("buy_candidates") or [])
                dispatch["buys"] += nb
                for _a in (pd.get("actions") or []):
                    if isinstance(_a, dict) and _a.get("note"):
                        _notes.append(str(_a["note"]))
                dispatch["stages"].append({"stage": Path(pf).stem.replace("order_plan_", ""),
                                           "buys": nb, "temp": pd.get("market_temp")})
            pending = _g2.glob(str(config.REPORTS_DIR / ("pending_buy_confirm_*_%s.json" % today_tag)))
            pending = [p for p in pending if not p.endswith(".confirmed.json")]
            dispatch["pending"] = len(pending)
            _joined = " ".join(_notes)
            _ice = ("冰点" in _joined) or ("系统性风险" in _joined) or ("不支持开新仓" in _joined)
            if route.get("gate_open") is False or _ice:
                dispatch["verdict"] = "空仓（冰点/系统性风险）"
                dispatch["reason"] = "今日大盘处冰点或触发系统性风险闸门，按纪律不买，" \
                                     "故无买入候选、无确认单、无弹窗 —— 这是保护，不是故障。"
            elif dispatch["buys"] == 0:
                dispatch["verdict"] = "今日零派单"
                dispatch["reason"] = "各时段均无达标买入候选（弱市或共识不足），" \
                                     "因此没有确认单可弹。宁可错过，不可乱做。"
            else:
                dispatch["verdict"] = "已派单 %d 只" % dispatch["buys"]
                dispatch["reason"] = "今日有买入候选，确认单应出现在右下角「待确认」入口；" \
                                     "若被关掉可点该入口重新打开。"
        except Exception as _e:
            print("[strategy_router] 派单状态取数失败: %s" % _e)
        result = {**route, "sources": sorted(route["sources"]),
                  "temp": temp, "stage": stage, "dispatch": dispatch,
                  "seven_factors": [{"name": n, "desc": d} for n, d in strategy_router.SEVEN_FACTORS]}
        return {"ok": True, **result}
    payload, code = _cached("strategy_router", 60, produce)
    return jsonify(payload), code


@app.route("/api/firstboard_setup")
def api_firstboard_setup():
    """ADR-0053 首板蓄势雷达：今日首板按「涨停前形态 + 今日封板质量」评分排序。

    只读；形态取腾讯日K（剔除涨停当日），资金用 CMF/OBV 量价推导（不用失效的第三方资金流接口）。
    首次调用需逐只拉 40 根日K（25 只约数秒），用 _cached 缓存 5 分钟。
    """
    def produce():
        import re as _re
        snap = md.snapshot() or {}
        # 【2026-11-26 修 P0-口径】zt_pool 是展示截断版（[:60]），zt_pool_all 才是全量。
        # 用截断版会把晚封的首板（11-26 实测漏掉 5 只首板）整只漏出首板雷达。
        zt = snap.get("zt_pool_all") or snap.get("zt_pool") or []
        # 【2026-12-07 口径透明化】炸板池单独取出，只做风险提示，绝不并入评分排序：
        # 炸板 = 封不住 = 买盘不足的反向信号，混进「推荐做哪一只」会污染结论
        #（当日实例：万科A 14:17 封上 3.16 后炸板，用户以为雷达漏抓）。
        zb = snap.get("zb_pool_all") or snap.get("zb_pool") or []
        first, relay = [], []
        for x in zt:
            st = str(x.get("stat", ""))
            lb = x.get("lianban") or 1
            m = _re.match(r"^(\d+)\s*/\s*(\d+)$", st)
            boards = int(m.group(2)) if m else lb
            if boards <= 1:                       # 只看首板，排除连板/接力
                first.append(x)
            else:
                relay.append(x)
        import bottom_surge as _bs
        ranked = firstboard_setup.rank(first, lambda c: _bs.daily_k(c, n=40))
        strong = [r for r in ranked if r.get("verdict") == "强候选"]
        pick = strong[0] if strong else (ranked[0] if ranked else None)
        broken = [{
            "code": x.get("code"), "name": x.get("name"),
            "pct": x.get("pct"), "break_count": x.get("break_count"),
            "first_time": x.get("first_time"), "industry": x.get("industry"),
            "amount_yi": x.get("amount_yi"),
        } for x in zb]
        broken.sort(key=lambda b: -(b.get("pct") or 0))
        return {
            "ok": True,
            "asof": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            # counts 是「口径对账」，解决「我明明看见涨停了却没显示」的疑问：
            # 涨停 N 只里，首板 first 参与评分，连板 relay 归连板模块，炸板 broken 不评分
            "counts": {"zt": len(zt), "first": len(first),
                       "relay": len(relay), "broken": len(zb)},
            "zt_count": len(zt), "first_count": len(first),
            "pick": pick, "ranked": ranked[:60], "ranked_total": len(ranked),
            "broken": broken[:20], "broken_total": len(broken),
            "weights": {"trend": firstboard_setup.W_TREND, "flow": firstboard_setup.W_FLOW,
                        "volume": firstboard_setup.W_VOL, "setup": firstboard_setup.W_SETUP,
                        "seal": firstboard_setup.W_SEAL},
            "method": ("涨停前K线(剔除今日) 趋势35%+资金35%+量能30% = 形态分；"
                       "形态65%+今日封板质量35% = 综合分。资金用 CMF20/OBV/红肥绿瘦真实量价推导，"
                       "不依赖已失效的第三方资金流接口。"),
        }
    payload, code = _cached("firstboard_setup", 300, produce)
    return jsonify(payload), code


@app.route("/api/resonance")
def api_resonance():
    """ADR-0055 交叉共振验证：今日双信号交集 + 历史回测统计 + 信号台账。

    ?view=today 仅今日交叉（快）；?view=backtest 含回测（首次约70s，之后缓存秒回）；
    ?view=ledger 台账；?refresh=1 强制重算回测。
    """
    view = request.args.get("view", "today")
    try:
        if view == "backtest":
            refresh = request.args.get("refresh") == "1"
            d = resonance.backtest(lookback=int(request.args.get("days", 240)), refresh=refresh)
            return jsonify(d)
        if view == "ledger":
            return jsonify({"ok": True, "ledger": resonance.load_ledger()[-50:],
                            "verify": resonance.verify_ledger()})
        if view == "record":
            # 记录今日交叉信号到台账
            t = resonance.today_cross()
            sigs = t.get("cross") or t.get("near") or []
            added = resonance.append_ledger(sigs, source="today_cross")
            return jsonify({"ok": True, "added": added, "today": t})
        t = resonance.today_cross()
        # 顺带附上回测统计（走缓存，秒回）
        try:
            bt = resonance.backtest(lookback=240)
            t["backtest_stats"] = bt.get("stats")
            t["backtest_signals"] = bt.get("signals", [])[:8]
            t["backtest_count"] = bt.get("signal_count")
            t["backtest_asof"] = bt.get("asof")
        except Exception as e:
            t["backtest_error"] = f"{type(e).__name__}: {e}"
        return jsonify(t)
    except Exception as e:
        print(f"[resonance] API失败: {type(e).__name__}: {e}")
        import traceback as _tb
        _tb.print_exc()
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/genzhuang_scan")
def api_genzhuang_scan():
    """ADR-0054 跟庄建仓公式全市场扫描（只读）。

    公式原文来自用户提供的通达信截图。全A帧粗筛 → 并发日K → 逐只跑 XG 公式。
    首次约 8s（5224只粗筛到300只拉日K），缓存 5 分钟；force=1 强制重扫。
    """
    try:
        d = genzhuang_scan.scan()
        return jsonify(d)
    except Exception as e:
        print(f"[genzhuang_scan] 扫描失败: {type(e).__name__}: {e}")
        import traceback as _tb
        _tb.print_exc()
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


# ---- 2026-11-19 行业成分股 THS 兜底源 ----
# 背景：东财 push2.eastmoney.com clist 接口本机被远端断连（RemoteDisconnected，机器级封锁），
# EM 行业/概念成分股均不可用。THS（q.10jqka.com.cn）与板块涨幅 tab 同源且可用，
# 故行业下钻在 EM 失败/无匹配时改走 THS 行业详情页（成分股表格，20 只/页，翻页拉全量）。
_THS_V_COOKIE = {"v": None, "ts": 0.0}
_THS_HY_NAME_MAP = {"map": None, "ts": 0.0}
# V8（py_mini_racer）踩过的坑：每次调用都 new 一个 MiniRacer，多线程同时进
# 就会撞 V8 的 address_pool_manager 断言 ——「Check failed: !pool->IsInitialized()」
# 直接 FATAL 把整个进程带走（launchd 看到的是 exit -5，然后崩溃重启循环）。
# 所以：**全局只建一个上下文，所有调用串行**，建失败就永久降级不再重试。
_THS_V8_LOCK = threading.Lock()
_THS_V8 = {"ctx": None, "dead": False}


def _ths_v8_ctx():
    """进程内唯一的 MiniRacer 上下文；不可用返回 None（调用方走降级）。"""
    if _THS_V8["ctx"] is not None or _THS_V8["dead"]:
        return _THS_V8["ctx"]
    try:
        import py_mini_racer
        from akshare.datasets import get_ths_js
        js = open(get_ths_js("ths.js"), encoding="utf-8").read()
        ctx = py_mini_racer.MiniRacer()
        ctx.eval(js)
        _THS_V8["ctx"] = ctx
        return ctx
    except Exception as _e:
        _THS_V8["dead"] = True
        print("[WARN] THS v cookie 计算不可用，行业下钻将跳过 THS 兜底：%s" % _e)
        return None


def _ths_v_cookie():
    """生成并缓存同花顺 v cookie（ths.js 经 py_mini_racer 计算，缓存 4h）。"""
    import time as _t
    now = _t.time()
    if _THS_V_COOKIE["v"] and now - _THS_V_COOKIE["ts"] < 4 * 3600:
        return _THS_V_COOKIE["v"]
    with _THS_V8_LOCK:                 # V8 上下文不可并发，串行算
        if _THS_V_COOKIE["v"] and _t.time() - _THS_V_COOKIE["ts"] < 4 * 3600:
            return _THS_V_COOKIE["v"]  # 等锁期间别人算完了
        ctx = _ths_v8_ctx()
        if ctx is None:
            return None
        try:
            v = ctx.call("v")
        except Exception as _e:
            print("[WARN] THS v cookie 计算失败：%s" % _e)
            return None
        _THS_V_COOKIE["v"] = v
        _THS_V_COOKIE["ts"] = _t.time()
        return v


def _ths_industry_name_map():
    """同花顺行业名 -> 行业代码映射（缓存 6h）。"""
    import time as _t
    now = _t.time()
    if _THS_HY_NAME_MAP["map"] and now - _THS_HY_NAME_MAP["ts"] < 6 * 3600:
        return _THS_HY_NAME_MAP["map"]
    import akshare as _ak
    _df = _ak.stock_board_industry_name_ths()
    m = {str(r["name"]).strip(): str(r["code"]) for _, r in _df.iterrows()}
    _THS_HY_NAME_MAP["map"] = m
    _THS_HY_NAME_MAP["ts"] = now
    return m


def _ths_industry_cons(name):
    """THS 行业成分股全量代码（q.10jqka.com.cn 行业详情页翻页）。失败抛异常。

    页 1 = detail/code/{code}/，页 n>=2 = detail/code/{code}/order/desc/page/{n}/ajax/1/，
    总页数取 changePage 分页器最大 page 值；成分股代码取 stockpage 链接去重。
    """
    import re as _re2
    import requests as _rq
    m = _ths_industry_name_map()
    code = m.get(name)
    if not code:
        _norm = lambda s: _re2.sub(r"[ⅠⅡⅢⅣⅤ]", "", str(s)).strip()
        key = _norm(name)
        code = next((c for n, c in m.items() if _norm(n) == key), None) \
            or next((c for n, c in m.items() if key and (key in n or n in key)), None)
    if not code:
        raise LookupError(f"同花顺行业分类中无「{name}」")
    _v = _ths_v_cookie()
    if not _v:
        # 算不出 v cookie 就别硬发请求 —— 让调用方走别的兜底源，别把异常甩到页面上
        raise RuntimeError("THS v cookie 不可用，跳过同花顺兜底")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/89.0.4389.90 Safari/537.36",
        "Cookie": f"v={_v}",
    }
    base = f"https://q.10jqka.com.cn/thshy/detail/code/{code}/"
    seen = set()
    max_page = 1
    for page in range(1, 26):  # 每页 20 只，安全上限 25 页(500 只)
        url = base if page == 1 else f"{base}order/desc/page/{page}/ajax/1/"
        r = _rq.get(url, headers=headers, timeout=8)
        if r.status_code != 200:
            break
        html = r.text
        new = [c for c in _re2.findall(r"stockpage\.10jqka\.com\.cn/(\d{6})/", html) if c not in seen]
        if not new and page > 1:
            break
        seen.update(new)
        pages = [int(x) for x in _re2.findall(r'class="changePage" page="(\d+)"', html)]
        if pages:
            max_page = max(max_page, max(pages))
        if page >= max_page:
            break
    if not seen:
        raise RuntimeError(f"THS 行业「{name}」成分股为空")
    return sorted(seen)


@app.route("/api/theme_constituents")
def api_theme_constituents():
    """题材/板块下钻（2026-11-17）：点题材名→列出该题材全部成分股，按涨幅从高到低。

    数据源：题材用 theme_board.codes_for(name)（东财概念反向索引），
    行业用东财行业成分股（2026-11-19 起失败时兜底走同花顺行业详情页）；
    涨幅/现价/量比/成交额取全A实时帧 md.get_full_rows()。
    纯只读，TTL 30s 缓存（name 维度），缺口不臆造。
    """
    name = (request.args.get("name") or "").strip()
    dim = (request.args.get("dim") or "theme").strip()
    if not name:
        return jsonify({"ok": False, "error": "缺少 name 参数"}), 400

    def produce():
        codes = []
        src = "theme_board"
        if dim == "industry":
            # 【2026-11-17 修】板块涨幅 tab 用的是同花顺行业名（ak.stock_board_industry_summary_ths），
            # 但 akshare 无「同花顺行业成分股」接口，只能用东财行业成分。两套分类名不完全一致：
            #   · 86/90 可精确或去罗马数字后缀匹配（电子化学品→电子化学品Ⅲ、小家电→小家电）
            #   · 4 个需显式别名（军工装备→国防军工、饮料制造→软饮料…）
            # 原实现还有 pandas 陷阱：`(_df.get("代码") or [])` 对 Series 求 bool 抛 ValueError。
            import re as _re
            _THS_EM_ALIAS = {
                "军工装备": "国防军工", "饮料制造": "软饮料",
                "油气开采及服务": "油气开采Ⅱ", "石油加工贸易": "石油石化",
            }
            try:
                import akshare as ak
                _em_name = _THS_EM_ALIAS.get(name, name)
                # 精确名取不到时，去罗马数字后缀（Ⅱ/Ⅲ）再找一次
                _df = None
                try:
                    _df = ak.stock_board_industry_cons_em(symbol=_em_name)
                except Exception:
                    _df = None
                if _df is None or _df.empty:
                    _norm = lambda s: _re.sub(r"[ⅠⅡⅢⅣⅤ]", "", str(s)).strip()
                    try:
                        _names = [str(x) for x in ak.stock_board_industry_name_em()["板块名称"].tolist()]
                    except Exception:
                        _names = []
                    _key = _norm(_em_name)
                    _cand = next((x for x in _names if _norm(x) == _key), None) \
                        or next((x for x in _names if _key and (_key in x or x in _key)), None)
                    if _cand:
                        try:
                            _df = ak.stock_board_industry_cons_em(symbol=_cand)
                        except Exception:
                            _df = None
                if _df is not None and not _df.empty:
                    # 关键：不能用 `or []`（pandas Series 求 bool 抛 ValueError）
                    _col = _df.get("代码")
                    codes = [str(x).zfill(6) for x in (_col.tolist() if _col is not None else [])]
                    src = "eastmoney_industry"
            except Exception as _e:
                # EM 不可用（2026-11-19 push2 全线断连）→ 走 THS 兜底
                log_util.quiet_warn("app.py:990 industry_em", _e)
            if not codes:
                # 【2026-11-19 兜底】东财 push2 clist 接口本机被远端断连，
                # 改走同花顺行业详情页（与板块涨幅 tab 同源，q.10jqka.com.cn 可用）
                try:
                    codes = _ths_industry_cons(name)
                    src = "ths_industry"
                except Exception as _e2:
                    return {"ok": False, "error": f"行业成分股取数失败（EM 断连 + THS 兜底失败）: {type(_e2).__name__}: {_e2}",
                            "name": name, "dim": dim}
        else:
            try:
                codes = tboard.codes_for(name)
            except Exception as _e:
                return {"ok": False, "error": f"题材索引取数失败: {type(_e).__name__}: {_e}",
                        "name": name, "dim": dim}
        rows, rows_at = md.get_full_rows()
        by_code = {}
        for r in rows or []:
            c = str(r.get("code") or "").zfill(6)
            if c:
                by_code[c] = r
        out = []
        for c in codes:
            c = str(c).split(".")[0].zfill(6)
            rec = by_code.get(c)
            if not rec:
                continue  # 停下牌/退市/无行情的不列，不臆造
            out.append({
                "code": c,
                "name": rec.get("name") or "",
                "pct": rec.get("pct"),
                "price": rec.get("price"),
                "amount_yi": rec.get("amount_yi"),
                "vol_ratio": rec.get("vol_ratio"),
                "turnover": rec.get("turnover"),
            })
        out.sort(key=lambda x: (x.get("pct") if x.get("pct") is not None else -1e9), reverse=True)
        return {"ok": True, "name": name, "dim": dim, "source": src,
                "theme_count": len(codes), "quoted": len(out),
                "rows_at": str(rows_at or ""), "members": out}

    payload, code = _cached("theme_cons:%s:%s" % (dim, name), 30, produce)
    return jsonify(payload), code


@app.route("/api/theme_pick")
def api_theme_pick():
    """首板雷达 v2：L0 趋势题材榜 + L1 低位挖掘观察池。

    全部复用已缓存数据（涨停池分组 / 全A帧 / 题材成分股 / 快讯催化），
    纯内存打分零额外行情请求；TTL 30s，?refresh=1 强制重算。
    """
    force = request.args.get("refresh") in ("1", "true", "yes")

    def produce():
        snap = md.snapshot()
        groups = _build_zt_theme_groups(snap, brank.snapshot())
        rows, rows_at = md.get_full_rows()
        zt_codes = {str(s.get("code") or "").strip().zfill(6)
                    for s in (snap.get("zt_pool_all") or []) if s.get("code")}
        zb_codes = {str(s.get("code") or "").strip().zfill(6)
                    for s in (snap.get("zb_pool") or []) if s.get("code")}
        avoid = zt_codes | zb_codes | _prev_zt_codes()
        payload = theme_picker.pick(
            groups, rows, tboard, heat=nc.heat(),
            avoid_codes=avoid, zt_codes=zt_codes,
            news_state=nc.snapshot(), theme_state=tboard.snapshot(), rows_at=rows_at)
        # 盘前/盘后当日涨停池为空 → L0 全空，用户打开看不到方向。
        # 用「昨日涨停成分股所属题材 + 真实快讯」给隔夜方向榜，明确标注口径，
        # 不冒充当日 L0 趋势、不编造数据；开盘产生涨停后自动切回实时榜。
        # 「当日涨停池为空」的整个窗口（盘前、竞价、开盘初期尚未有涨停）都保留隔夜方向，
        # 口径由 trend_source / trend_note 与前端「昨涨停」列头明确标注，不会冒充当日趋势。
        # 出现真实涨停 → groups 非空 → 自动切回实时 L0，无需按会话态硬切。
        if not (payload.get("trends") or []) and not groups:
            try:
                ov = theme_picker.overnight_trends(_prev_zt_codes(), tboard, heat=nc.heat())
            except Exception as e:
                ov = []
                print(f"[theme_pick] 隔夜榜失败: {type(e).__name__}: {e}")
            if ov:
                payload["trends"] = ov
                meta = payload.setdefault("meta", {})
                meta["trend_count"] = len(ov)
                meta["trend_source"] = "overnight"
                meta["trend_note"] = ("当日尚无涨停池数据，方向来自「昨日涨停成分股所属题材 + 近 4 小时真实快讯」，"
                                      "不是当日 L0 趋势；出现真实涨停后自动切换为实时榜")
        return payload

    payload, code = _cached("theme_pick", 30, produce, force=force)
    return jsonify(payload), code


@app.route("/api/bottom_surge")
def api_bottom_surge():
    """M8 底部放量雷达（ADR-0033）：全A实时扫描「底部 + 放量 + 未涨停 + 可成交」标的。

    整轮扫描 5~6s，故走缓存（TTL 90s + 后台刷新）：请求永远秒回，过期时返回旧快照
    并带 stale=true / age_sec 供前端标注。?force=1 强制同步刷新（用户点「立即刷新」）。
    """
    force = request.args.get("force") in ("1", "true", "yes")
    try:
        return jsonify(bottom_radar.instance().snapshot(force=force))
    except Exception as e:
        # 兜底：雷达故障绝不允许 500 拖垮工作台其它 tab
        return jsonify({"mk": "bottom_surge", "state": "error", "error": f"{type(e).__name__}: {e}",
                        "stale": True, "age_sec": None, "meta": {}, "rows": []})


@app.route("/api/board_orders", methods=["GET", "POST"])
def api_board_orders():
    """【2026-12-01】排单打板：加入/撤销/查看。

    排单 = 用户自己在券商挂涨停排单，本系统只做盯盘提醒（DRY_RUN）。
    POST {action:"add", code, name, zt_price} / {action:"cancel", id}。"""
    bw = board_watch.instance()
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        action = str(d.get("action") or "")
        try:
            if action == "add":
                code = str(d.get("code") or "").strip()
                name = str(d.get("name") or "").strip()
                zt_price = float(d.get("zt_price") or 0)
                if not code or zt_price <= 0:
                    return jsonify({"ok": False, "error": "缺 code / zt_price"})
                order, created = bw.add(code, name, zt_price,
                                        source=str(d.get("source") or "底部突围首板"))
                return jsonify({"ok": True, "created": created, "order": order})
            if action == "cancel":
                return jsonify({"ok": bw.cancel(str(d.get("id") or ""))})
            return jsonify({"ok": False, "error": f"未知 action: {action}"})
        except Exception as e:
            return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"})
    return jsonify(bw.snapshot())


@app.route("/api/position_watch")
def api_position_watch():
    """M9 持仓实时跟踪（ADR-0034）：50 万模拟盘持仓的分层操作建议 + 异动事件流。

    由后台线程每 PW_INTERVAL 秒刷新，本接口只读缓存，永不阻塞。
    ?since=<seq> 增量取事件（前端游标）；?force=1 强制立刻评估一轮（诊断用）。
    """
    try:
        since = int(request.args.get("since") or 0)
    except (TypeError, ValueError):
        since = 0
    force = request.args.get("force") in ("1", "true", "yes")
    try:
        return jsonify(pwatch.snapshot(since=since, force=force))
    except Exception as e:
        # 兜底：盯盘故障绝不允许 500 拖垮工作台其它 tab
        return jsonify({"mk": "position_watch", "state": "error",
                        "error": f"{type(e).__name__}: {e}", "rows": [], "events": [],
                        "seq": 0, "account": {}, "stats": {}})


@app.route("/api/review")
def api_review():
    payload, code = _cached("review", 120, lambda: review.review(),
                            force=request.args.get("refresh") in ("1", "true"))
    return jsonify(payload), code


@app.route("/api/fut_strategy")
def api_fut_strategy():
    """期货策略（M5，ADR-0024）：热点板块 → 强势/弱势品种 → 多空建议+止损止盈。"""
    if fut_strategy.result is None:
        return jsonify({"mk": "fut_strategy", "state": "init",
                        "generated_at": None, "blocks": [], "long_top": [],
                        "short_top": [], "total": 0,
                        "disclaimer": "策略引擎初始化中（K线首轮拉取 ~40s）…"})
    return jsonify(fut_strategy.result)


@app.route("/api/fut_advisor", methods=["GET", "POST"])
def api_fut_advisor():
    """期货超短顾问（M6，ADR-0026）：GET=盯盘快照（行情+信号+快讯+当日进度）；
    POST：action=profile 改资金参数 / action=pnl 记一笔已实现盈亏 / action=watch 增删品种。"""
    if request.method == "GET":
        return jsonify(fadv.snapshot())
    d = request.get_json(silent=True) or {}
    action = d.get("action")
    try:
        if action == "profile":
            return jsonify({"ok": True,
                            "profile": fadv.set_profile(capital=d.get("capital"),
                                                        daily_goal=d.get("daily_goal"),
                                                        per_trade_risk=d.get("per_trade_risk"))})
        elif action == "pnl":
            return jsonify({"ok": True, **fadv.record_pnl(d.get("amount", 0))})
        elif action == "watch":
            n = fadv.set_watch(d.get("op"), str(d.get("kind", "")).upper())
            return jsonify({"ok": True, "count": n})
        return jsonify({"ok": False, "error": "action 须为 profile/pnl/watch"})
    except (KeyError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)})
    except Exception as e:
        return jsonify({"ok": False, "error": f"系统错误: {e}"})


@app.route("/api/daily_review")
def api_daily_review():
    """当日综合复盘：市场复盘 + 账户操作复盘 + 建议准确率（TTL 120s 缓存）。"""
    payload, code = _cached("daily_review", 120, lambda: review.daily_review(md, adv),
                            force=request.args.get("refresh") in ("1", "true"))
    return jsonify(payload), code


@app.route("/api/review_deep")
def api_review_deep():
    """复盘模式（ADR-0039）：六引擎 + 次日交易预案 + 仓位闸门建议。

    只读接口：不改动任何买卖通道。?noarch=1 跳过当日归档（诊断用）。
    六引擎各自 try/except 兜底，单引擎异常不影响其余部分。
    """
    try:
        import review_deep
        do_arch = request.args.get("noarch") not in ("1", "true", "yes")
        return jsonify(review_deep.review_deep(md, adv, do_archive=do_arch))
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}",
                        "cycle": {}, "verify": {}, "loss": {}, "main": {},
                        "wind": [], "discipline": {}, "plan": {},
                        "errors": [f"{type(e).__name__}: {e}"]})


@app.route("/api/review_gate", methods=["GET", "POST"])
def api_review_gate():
    """复盘闸门（ADR-0040）：查看 / 切换强度。

    GET  → {gate, gate_active, inactive_reason, summary, applied, effectiveness}
    POST → {"mode": "enforce"|"shadow"|"toggle"}，只改 trade_gate.json 的 mode 字段。

    这是「复盘结论 → 次日操作约束」闭环的可见化入口；不修改任何策略代码/回测库。
    """
    try:
        import review_gate
    except Exception as e:
        return jsonify({"ok": False, "error": f"review_gate 不可用: {e}"})
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        g = review_gate.load_gate(strict=False)
        if not g:
            return jsonify({"ok": False, "error": "无闸门文件可切换（请先在交易日盘后运行复盘模式）"})
        want = str(body.get("mode") or "toggle")
        if want == "toggle":
            want = "shadow" if g.get("mode") == "enforce" else "enforce"
        if want not in ("enforce", "shadow"):
            return jsonify({"ok": False, "error": "mode 须为 enforce / shadow / toggle"})
        g["mode"] = want
        review_gate._write_json(review_gate.GATE_FILE, g)
        return jsonify({"ok": True, "mode": want, "gate": g})
    try:
        st = review_gate.status()
        st["ok"] = True
        st["summary_text"] = review_gate.summary_text(st.get("gate"))
        return jsonify(st)
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"})


@app.route("/api/gate_health")
def api_gate_health():
    """闸门健康度（2026-10-19 新增）：工作台红条告警的数据源。

    断裂期间 scheduler 只在日志里打 fail-open，界面完全无感 —— 复盘报告里
    连续 7 天写「闸门链断裂」，用户却要靠读报告才知道。本接口把状态提到界面。
    """
    try:
        import review_gate
        h = review_gate.gate_health()
        h["ok"] = True
        return jsonify(h)
    except Exception as e:
        return jsonify({"ok": False, "level": "error",
                        "message": "闸门健康度检测失败: %s" % e})


@app.route("/api/suggestions", methods=["GET", "POST"])
def api_suggestions():
    """复盘建议台账（2026-10-19 新增）：建议的落地入口。

    GET  → {ok, stats, items:[{id, level, title, detail, status, occurrences,
                                first_date, last_date}]}
           可选 query：level=P0 / status=pending
    POST → {"id": "<id>", "status": "accepted"|"implemented"|"dismissed"|"pending",
            "note": "..."} 更新单条状态

    【设计边界】本接口只读写建议状态台账，**绝不触碰任何策略代码/回测库**。
    「是否实施」仍由人拍板，这里只解决「哪条还没处理、什么时候提的、复现几次」。
    """
    try:
        import suggestion_ledger as sl
    except Exception as e:
        return jsonify({"ok": False, "error": "suggestion_ledger 不可用: %s" % e})

    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        sid = str(body.get("id") or "").strip()
        status = str(body.get("status") or "").strip()
        note = str(body.get("note") or "")
        if not sid:
            return jsonify({"ok": False, "error": "缺少 id"})
        if status not in sl.STATUSES:
            return jsonify({"ok": False,
                            "error": "status 须为 %s" % "/".join(sl.STATUSES)})
        if sl.set_status(sid, status, note):
            return jsonify({"ok": True, "id": sid, "status": status,
                            "status_label": sl.STATUS_LABEL.get(status, status)})
        return jsonify({"ok": False, "error": "状态写入失败"})

    try:
        # 【2026-10-21 修】先取**完整**结果用于清理幽灵状态，再做过滤。
        # 旧代码在过滤后调用 purge_status(过滤后的 id 集) → 把未显示的建议状态全删了
        # （实测 27 条状态被删到 18 条，待评估从 0 反弹到 9）。
        all_rows = sl.scan()
        dropped = sl.purge_status({r["id"] for r in all_rows})
        rows = all_rows
        lv = (request.args.get("level") or "").strip()
        stt = (request.args.get("status") or "").strip()
        if lv:
            rows = [r for r in rows if r["level"] == lv]
        if stt:
            rows = [r for r in rows if r["status"] == stt]

        stats = {"total": len(rows)}
        for r in rows:
            stats[r["level"]] = stats.get(r["level"], 0) + 1
            stats[r["status"]] = stats.get(r["status"], 0) + 1

        items = [{
            "id": r["id"], "level": r["level"], "title": r["title"],
            "detail": r["detail"], "status": r["status"],
            "status_label": sl.STATUS_LABEL.get(r["status"], r["status"]),
            "occurrences": r.get("occurrences", 1),
            "first_date": r.get("first_date"), "last_date": r.get("last_date"),
            "source": r.get("source"), "note": r.get("note", ""),
        } for r in rows]
        return jsonify({"ok": True, "stats": stats, "items": items,
                        "pruned": dropped})
    except Exception as e:
        return jsonify({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})


@app.route("/api/mind")
def api_mind():
    """操盘心法：情绪周期阶段 + 7阶段进度 + 操作要点 + 拒绝追高 + 防守三维
       + 赚钱效应CM结构 + 沪深300vs国证2000 + 心法8律 + 涨停基因榜。"""
    import mood_engine
    cycle = mood_engine.cycle_judge(md)
    indices = {i["name"]: i for i in md.indices if i.get("name")}
    defense = mood_engine.defense_dimensions(indices, md.breadth)
    gene, gene_days = mood_engine.sector_gene(md)
    # 跌停数（已有 dt_pool）
    dt_count = len(getattr(md, "dt_pool", None) or [])
    # 7 阶段进度
    progress = mood_engine.stage_progress(cycle.get("stage", "观察"))
    # 操作要点
    points = mood_engine.operation_points(cycle.get("stage", "观察"))
    # 拒绝追高
    alert = mood_engine.risk_alert(cycle.get("stage", "观察"), cycle.get("max_board", 0))
    # 涨停 CM 结构（按板分类）
    cm_bars, cm_total = mood_engine.cm_structure(md.zt_pool)
    # 沪深300 vs 国证2000
    breadth = mood_engine.breadth_indices(md.indices)
    # 板块反包
    rebound = mood_engine.sector_rebound(md)
    # 赚钱效应 5 维
    money = mood_engine.money_effect(md.zt_pool, md.breadth)
    return jsonify({
        "cycle": cycle,
        "progress": progress,
        "points": points,
        "alert": alert,
        "defense": defense,
        "cm_bars": cm_bars,
        "cm_total": cm_total,
        "breadth": breadth,
        "rebound": rebound,
        "money": money,
        "dt_count": dt_count,
        "laws": mood_engine.mind_laws(),
        "gene": gene,
        "gene_days": gene_days,
        "generated_at": datetime.now().strftime("%H:%M:%S"),
    })


# ---- 时段报告（market-advisor 每日 4 段 pro_report，只读展示） ----
REPORTS_DIR = config.REPORTS_DIR


@app.route("/api/reports")
def api_reports():
    """扫描 reports 目录，返回最近几天的时段报告列表。"""
    import re
    out = []
    try:
        for f in sorted(REPORTS_DIR.glob("pro_report_*.html"), reverse=True):
            m = re.match(r"pro_report_(\d{8})_(\d{4})_(\d{4})\.html", f.name)
            if not m:
                continue
            date_s, gen_hm, window = m.groups()
            # 报告时段名称映射
            window_name = {
                "0925": "早盘 · 强者恒强", "1040": "持仓处理 · 卖出决策",
                "1140": "午盘 · 盘中研判", "1340": "午后 · 补涨挖掘", "1440": "尾盘 · 确认台",
            }.get(window, f"时段 {window}")
            out.append({
                "date": date_s,
                "window": window,
                "window_name": window_name,
                "file": f.name,
                "url": f"/reports/{f.name}",
                "gen_time": f"{gen_hm[:2]}:{gen_hm[2:]}",
            })
            if len(out) >= 20:
                break
    except Exception as e:
        return jsonify({"error": str(e)})
    return jsonify(out)


@app.route("/api/reports/today_status")
def api_reports_today_status():
    """【2026-10-19 新增】今日时段报告的未读/派单状态（badge 数据源）。

    解决的问题：用户反馈「三个时段有推票但工作台没弹」。查证后发现两层原因 ——
      ① 界面层：时段报告区没有任何未读提示，新报告产出后侧栏毫无变化；
      ② 数据层：报告【九】章节的 Top3 是**操作池排序候选**，而真正的派单是
         order_plan_<时段>.json 的 buy_candidates（当日可能为 0）。
         两者不同源 → 看上去"有票"，实际零派单，自然也没有确认单可弹。
    本接口把两者**显式分开**返回，让界面能诚实展示：
      · ready       报告是否已生成
      · dispatched  该时段是否真的产生了买入派单（buy_candidates > 0）
    """
    import re as _re
    from datetime import date as _date
    today = _date.today().strftime("%Y%m%d")
    windows = ["0925", "1040", "1140", "1340", "1440"]
    slots, no_dispatch = {}, []
    for w in windows:
        try:
            files = sorted(REPORTS_DIR.glob("pro_report_%s_*_%s.html" % (today, w)))
        except Exception:
            files = []
        rep = {"ready": bool(files), "gen_time": "", "dispatched": False,
               "candidates": 0, "gate_active": None}
        if files:
            m = _re.search(r"_(\d{4})_%s\.html$" % w, files[-1].name)
            if m:
                hm = m.group(1)
                rep["gen_time"] = "%s:%s" % (hm[:2], hm[2:])
        op = REPORTS_DIR / ("order_plan_%s.json" % w)
        if op.exists():
            try:
                d = json.loads(op.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    cands = d.get("buy_candidates")
                    if isinstance(cands, list):
                        rep["candidates"] = len(cands)
                        rep["dispatched"] = len(cands) > 0
                    rg = d.get("review_gate")
                    if isinstance(rg, dict):
                        rep["gate_active"] = bool(rg.get("active"))

            except Exception as _e:
                log_util.quiet_warn("app.py:837", _e)

        slots[w] = rep
        if rep["ready"] and not rep["dispatched"]:
            no_dispatch.append(w)

    return jsonify({
        "ok": True,
        "date": today,
        "slots": slots,
        "ready_count": sum(1 for w in windows if slots[w]["ready"]),
        "total_windows": len(windows),
        "dispatch_count": sum(1 for w in windows if slots[w]["dispatched"]),
        "no_dispatch_windows": no_dispatch,
    })
    return jsonify(out)


@app.route("/reports/<path:filename>")
def serve_report(filename):
    """服务报告 HTML（iframe 嵌入需同源）。"""
    f = (REPORTS_DIR / filename).resolve()
    if not str(f).startswith(str(REPORTS_DIR.resolve())) or not f.exists():
        return "not found", 404
    return send_file(f)


# ---- 操作确认台（market-advisor pending_buy_confirm / pending_sell_confirm） ----
# ADR-0032：确认入口收敛到工作台后，这里补齐了原桌面确认台(confirm_gui.py)的三项能力：
#   ① 卖出确认  ② 确认完立即写库  ③ 现金/持仓校验
BACKTEST_DB = REPORTS_DIR / "backtest_database.json"
SCHEDULER_PY = Path(os.environ.get(
    "MARKET_SCHEDULER",
    str(config.MARKET_ADVISOR_SCRIPT)))
SCHEDULER_PYTHON = os.environ.get("MARKET_SCHEDULER_PYTHON", "/opt/homebrew/anaconda3/bin/python3")
# 买入费用口径必须与 market_scheduler.record_buys_to_db 一致：0.03% 佣金 + 0.1% 滑点
BUY_FEE_RATE = 0.0013
# 卖出费用口径与 confirm_pending_sell 一致：0.03% 佣金 + 0.05% 印花 + 0.01% 过户
SELL_FEE_RATE = 0.0009


def _load_backtest_db():
    """只读回测库（50万模拟盘），仅用于可用现金/持仓校验，绝不写。"""
    try:
        return json.loads(BACKTEST_DB.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[confirm] 读取回测库失败: {e}")
        return {}


def _pending_paths(kind):
    """kind='buy'/'sell'。必须排除 .confirmed.json：
    scheduler 写库后会把它改名，但文件内 status 仍是 pending，
    不排除就会让确认台把"已写库"的单子反复弹出来。"""
    today = datetime.now().strftime("%Y-%m-%d")
    pat = (f"pending_buy_confirm_*_{today}*.json" if kind == "buy"
           else f"pending_sell_confirm_{today}*.json")
    out = []
    try:
        for f in sorted(REPORTS_DIR.glob(pat), reverse=True):
            if not f.name.endswith(".confirmed.json"):
                out.append(f)

    except Exception as _e:
        log_util.quiet_warn("app.py:899", _e)

    return out


def _read_pending(kind):
    """今日最新一份、status=pending 且仍有 items 的确认单（附 _file/_kind）。"""
    for f in _pending_paths(kind):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("status") == "pending" and d.get("items"):
            d["_file"] = f.name
            d["_kind"] = kind
            return d
    return None


@app.route("/api/confirm/pending")
def api_confirm_pending():
    """返回今日待处理确认单：{buy: {...}|null, sell: {...}|null, cash: {...}}。
    为兼容可能被内置浏览器缓存的旧前端，存在买入单时同时把其字段平铺到顶层。"""
    try:
        buy = _read_pending("buy")
        sell = _read_pending("sell")
        payload = {
            "buy": buy,
            "sell": sell,
            "cash": {
                "available": round(float(_load_backtest_db().get("available_cash", 0) or 0), 2),
                "sell_inflow": round(_sell_inflow_estimate(), 2),
            },
        }
        if buy:
            payload.update(buy)
        return jsonify(payload)
    except Exception as e:
        return jsonify({"error": str(e), "buy": None, "sell": None, "cash": None})


def _lot_size_for(symbol):
    """最小交易单位（股）：科创板 688 为 200 股/手，其余 100 股/手。"""
    return 200 if str(symbol).split(".")[0].startswith("688") else 100


def _run_confirm_now(target):
    """触发 market_scheduler 定向写库，返回 (ok, detail)。
    target='sell' 或买入时段('13:40')。与桌面确认台 confirm --now 语义一致：
    同步执行 + 超时保护，避免"点了确认但账户没动"的静默失败。"""
    import subprocess
    args = [SCHEDULER_PYTHON, str(SCHEDULER_PY), "confirm", "--now"]
    args += ["--sell"] if target == "sell" else ["--session", str(target)]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=90,
                           cwd=str(SCHEDULER_PY.parent))
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        return (p.returncode == 0, out[-800:])
    except Exception as e:
        return (False, f"调用写库失败: {e}")


def _sell_inflow_estimate():
    """今日已确认卖出可回笼的现金（保守：只算已点确认 actual_sell=true 的）。"""
    d = _read_pending("sell")
    if not d:
        return 0.0
    total = 0.0
    for it in d.get("items", []):
        if it.get("actual_sell"):
            px = float(it.get("actual_sell_price") or it.get("price") or 0)
            total += px * int(it.get("actual_shares") or 0) * (1 - SELL_FEE_RATE)
    return total


@app.route("/api/confirm/buy", methods=["POST"])
def api_confirm_buy():
    """确认买入 / 不买。语义与桌面确认台(confirm_gui.py)对齐：
      · buy  → 记录 actual_lots/actual_shares（可手改手数，默认建议手数）
               + actual_price（可改成交价，默认建议价；±30% 偏离拦截，2026-09-22 新增）
      · skip → 从 items 中删除该项
      · 本单全部处理完 → 立即触发定向写库 confirm --now --session <时段>

    ⚠️ 这里**不写 status=confirmed**。status 是 scheduler 的"是否已写库"标记，
    由 confirm 流程处理完把文件改名(.confirmed.json)来体现。
    历史 bug（2026-09-22 查明）：这里抢先置 confirmed → 写库流程判定"已确认"，
    只改名不写库 → 用户在工作台确认的买入**永远进不了回测库**，
    与"50万库连续多日 0 持仓"现象吻合。

    ⚠️ 也不再写 portfolio.json（真实持仓）。理由：用户目标态是
    "真实持仓与操作建议解耦"（模拟盘归 backtest_database.json，
    portfolio.json 只放真实持仓）。旧实现会把模拟买入写进真实持仓，属数据污染。
    """
    d = request.get_json(silent=True) or {}
    file_name = d.get("file")
    symbol = d.get("symbol")
    action = d.get("action")
    if not file_name or not symbol or action not in ("buy", "skip"):
        return jsonify({"ok": False, "error": "参数缺失或 action 非法"})
    f = (REPORTS_DIR / file_name).resolve()
    if not str(f).startswith(str(REPORTS_DIR.resolve())) or not f.exists():
        return jsonify({"ok": False, "error": "confirm 文件不存在"})
    if f.name.endswith(".confirmed.json"):
        return jsonify({"ok": False, "error": "该确认单已写库完成，无需重复确认"})
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        items = data.get("items", [])
        if action == "buy":
            item = next((i for i in items if i["symbol"] == symbol), None)
            if not item:
                return jsonify({"ok": False, "error": "symbol 不在 confirm 列表"})
            lot_size = _lot_size_for(symbol)
            # 手数：前端可传 actual_lots（手）；缺省用建议手数
            try:
                lots = int(d.get("actual_lots") or 0)
            except Exception:
                lots = 0
            if lots <= 0:
                lots = int(item.get("suggest_lots") or 0)
            if lots <= 0:
                lots = int(item.get("suggest_shares") or 0) // lot_size
            if lots <= 0:
                return jsonify({"ok": False, "error": "手数为 0，无法确认买入"})
            shares = lots * lot_size
            # 成交价（2026-09-22 新增）：前端可传 actual_price；缺省回退建议价。
            # 合法性：>0 且相对建议价偏离 ≤±30%（拦手滑 ×10/÷10；极端行情可改 JSON 兜底）
            suggest = float(item.get("suggest_price") or 0)
            try:
                px = float(d.get("actual_price") or 0)
            except Exception:
                px = 0.0
            if px <= 0:
                px = suggest
            if px <= 0:
                return jsonify({"ok": False, "error": "买入价无效（建议价为 0 且未填成交价）"})
            if suggest > 0 and not (0.7 <= px / suggest <= 1.3):
                return jsonify({"ok": False, "kind": "price_out_of_range",
                                "suggest_price": suggest,
                                "error": (f"成交价 ¥{px:g} 与建议价 ¥{suggest:g} 偏离超过 30%，"
                                          "疑似输错。请核对后重填；确属极端行情请改 JSON 文件里的 suggest_price")})
            price = px
            # ③ 买入超额现金校验（与 confirm_gui.py 同口径，含已确认卖出回笼）
            db = _load_backtest_db()
            cash = float(db.get("available_cash", 0) or 0) + _sell_inflow_estimate()
            committed = 0.0
            for i in items:
                if i["symbol"] == symbol:
                    continue
                if int(i.get("actual_lots") or 0) > 0:
                    committed += (float(i.get("actual_price") or i.get("suggest_price") or 0)
                                  * int(i.get("actual_shares") or 0) * (1 + BUY_FEE_RATE))
            need = price * shares * (1 + BUY_FEE_RATE)
            if need + committed > cash:
                return jsonify({
                    "ok": False, "kind": "insufficient_cash",
                    "available_cash": round(cash, 2),
                    "required": round(need + committed, 2),
                    "error": (f"可用现金不足：本笔需 ¥{need:,.0f}"
                              + (f"，本单其他已确认项占 ¥{committed:,.0f}" if committed else "")
                              + f"，可用 ¥{cash:,.0f}（含已确认卖出回笼）。"
                                f"可减少手数，或先到「待确认卖出」确认卖出后再买。")})
            for i in items:
                if i["symbol"] == symbol:
                    i["actual_lots"] = lots
                    i["actual_shares"] = shares
                    i["actual_price"] = round(price, 3)
                    break
        else:   # skip：删除该项，等价于"这只不买"
            items = [i for i in items if i["symbol"] != symbol]
            data["items"] = items
        # 本单是否已全部处理完（skip 已删项，故剩下的都是已确认买入）
        all_done = (not items) or all(i.get("actual_lots", 0) > 0 for i in items)
        f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        # ② 立即写库：只在全单处理完时触发一次（避免每次点击都全量扫描）
        db_ok, db_msg, db_detail = None, "", ""
        if all_done and data.get("session"):
            db_ok, db_detail = _run_confirm_now(data["session"])
            db_msg = ("✅ 已立即写入 50万模拟盘账户" if db_ok
                      else "⚠️ 立即写库未完成，15:00 兜底流程会再试一次")
        return jsonify({
            "ok": True, "status": data.get("status"),
            "remaining": len(items), "items": items, "all_done": all_done,
            "db_written": db_ok, "db_message": db_msg,
            "db_detail": (db_detail or "")[-300:],
            "date": data.get("date"), "session": data.get("session"),
            "deadline": data.get("deadline"),
        })
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)})
    except Exception as e:
        return jsonify({"ok": False, "error": f"系统错误: {e}"})


@app.route("/api/confirm/sell", methods=["POST"])
def api_confirm_sell():
    """确认卖出 / 不卖（ADR-0032 新增，补齐桌面确认台的卖出确认能力）。
      · sell → actual_sell=true + actual_lots/actual_shares/actual_sell_price
      · skip → actual_sell=false，并标 resolved
      · 全部 resolved → 立即触发定向写库 confirm --now --sell

    与买入的"删除该项"语义不同：卖出单是当日唯一一份、且会被 10:40 重写，
    删除后会被重新提出，故这里用 resolved 标记而保留记录。
    校验与 confirm_gui.py 对齐：手数 >0 且不超过持仓手数；填满即视为全清
    （scheduler 侧会连带清掉历史零股）。"""
    d = request.get_json(silent=True) or {}
    file_name = d.get("file")
    symbol = d.get("symbol")
    action = d.get("action")
    if not file_name or not symbol or action not in ("sell", "skip"):
        return jsonify({"ok": False, "error": "参数缺失或 action 非法"})
    f = (REPORTS_DIR / file_name).resolve()
    if not str(f).startswith(str(REPORTS_DIR.resolve())) or not f.exists():
        return jsonify({"ok": False, "error": "confirm 文件不存在"})
    if f.name.endswith(".confirmed.json"):
        return jsonify({"ok": False, "error": "该确认单已写库完成，无需重复确认"})
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        items = data.get("items", [])
        item = next((i for i in items if i["symbol"] == symbol), None)
        if not item:
            return jsonify({"ok": False, "error": "symbol 不在 confirm 列表"})
        lot_size = _lot_size_for(symbol)
        held_lots = int(item.get("held_lots") or 0)
        if held_lots <= 0:
            held_lots = int(item.get("held_shares") or 0) // lot_size
        if action == "sell":
            try:
                lots = int(d.get("actual_lots") or 0)
            except Exception:
                lots = 0
            if lots <= 0:
                lots = int(item.get("recommend_sell_lots") or 0)
            if lots <= 0:
                return jsonify({"ok": False,
                                "error": "卖出 0 手无意义；若不卖出请点「不卖」"})
            # 卖出超持仓校验
            if held_lots > 0 and lots > held_lots:
                return jsonify({"ok": False, "kind": "over_hold",
                                "held_lots": held_lots, "error":
                                f"卖出 {lots} 手超过持仓 {held_lots} 手"})
            # 手数填满持仓 = 全清（连带零股）
            if held_lots > 0 and lots >= held_lots:
                shares = int(item.get("held_shares") or (lots * lot_size))
            else:
                shares = lots * lot_size
            price = float(d.get("actual_sell_price") or 0) or float(item.get("price") or 0)
            item["actual_sell"] = True
            item["actual_lots"] = lots
            item["actual_shares"] = shares
            item["actual_sell_price"] = price
            item["resolved"] = True
        else:
            item["actual_sell"] = False
            item["actual_lots"] = 0
            item["actual_shares"] = 0
            item["resolved"] = True
        all_done = (not items) or all(i.get("resolved") for i in items)
        f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        db_ok, db_msg, db_detail = None, "", ""
        if all_done:
            db_ok, db_detail = _run_confirm_now("sell")
            db_msg = ("✅ 已立即写入 50万模拟盘账户" if db_ok
                      else "⚠️ 立即写库未完成，15:00 兜底流程会再试一次")
        return jsonify({
            "ok": True, "status": data.get("status"),
            "remaining": sum(1 for i in items if not i.get("resolved")),
            "items": items, "all_done": all_done,
            "db_written": db_ok, "db_message": db_msg,
            "db_detail": (db_detail or "")[-300:],
            "date": data.get("date"), "deadline": data.get("deadline"),
        })
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)})
    except Exception as e:
        return jsonify({"ok": False, "error": f"系统错误: {e}"})


# ---- 持仓（手动录入，只读行情估值，不碰券商账号） ----
@app.route("/api/portfolio", methods=["GET"])
def api_portfolio_get():
    d = portfolio.valuation()
    # ADR-0052：真实持仓附「只读操作建议参考层」——不改 d.summary/positions 任何估值口径，
    # 也不写确认单/回测库/派单；前端以独立列展示，明确标注"不自动执行"。
    try:
        d["advice"] = portfolio.advise(d.get("positions") or [], lite=(request.args.get("lite") == "1"))
        d["advice_scope"] = "真实持仓参考建议 · 不进模拟盘账户 · 不自动执行"
    except Exception as e:
        d["advice"] = {}
        d["advice_error"] = f"{type(e).__name__}: {e}"
        print(f"[api/portfolio] advice 降级: {d['advice_error']}")
        traceback.print_exc()
    return jsonify(d)


@app.route("/api/portfolio", methods=["POST"])
def api_portfolio_post():
    d = request.get_json(silent=True) or {}
    action = d.get("action")
    try:
        if action == "add":
            positions = portfolio.add_position(
                d["code"], d.get("name", ""), d["cost"], d["shares"],
                d.get("note", ""))
        elif action == "update":
            positions = portfolio.update_position(
                d["code"], d["cost"], d["shares"],
                name=d.get("name"), note=d.get("note"))
        elif action == "remove":
            positions = portfolio.remove_position(d["code"])
        else:
            return jsonify({"ok": False, "error": "action 须为 add/update/remove"})
        return jsonify({"ok": True, "positions": positions})
    except (KeyError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/health")
def api_health():
    """体检 P2-4：可读的健康快照 —— 线程存活 / 数据新鲜度 / 错误 / 缓存 / 题材索引。
    纯内存读取，不做任何网络调用，可作为监控探活端点。"""
    out = {
        "ok": True,
        "time": data_fetcher.datetime.now().strftime("%H:%M:%S"),
        "build_id": BUILD_ID,
        "uptime_s": int(time.time() - STARTED_AT),
    }
    try:
        threads = [t.name for t in threading.enumerate() if t.is_alive()]
        out["threads"] = {"alive_count": len(threads), "names": sorted(set(threads))}
    except Exception as e:
        out["threads"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        snap = md.snapshot()
        out["data"] = {
            "last_update": snap.get("last_update") or {},
            "zt_count": snap.get("zt_count"),
            "errors_recent": (snap.get("errors") or [])[-3:],
        }
    except Exception as e:
        out["data"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        out["theme"] = tboard.snapshot()
    except Exception as e:
        out["theme"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        with _SLOW_LOCK:
            out["slow_cache"] = {
                k: {"age_s": round(time.time() - v["at"], 1)}
                for k, v in _SLOW_CACHE.items()
            }
    except Exception as e:
        out["slow_cache"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        out["suppressed_exceptions"] = log_util.stats()
    except Exception as e:
        out["suppressed_exceptions"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        import review_gate
        out["gate"] = review_gate.health() if hasattr(review_gate, "health") else "n/a"
    except Exception as e:
        out["gate"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        out["first_board"] = {
            "v2": getattr(config, "FB_V2_ENABLED", False),
            "news": nc.snapshot(),
            "sprite": sprite.instance().snapshot(limit=1).get("fb") or {},
            "prev_zt": {"count": len(_prev_zt_codes()),
                        "source_date": _prev_zt_cache.get("source_date")},
            "trends": _trend_names_provider()[:8],
        }
    except Exception as e:
        out["first_board"] = {"error": f"{type(e).__name__}: {e}"}
    return jsonify(out)


# ---- 自选股池（DK点操盘线） ----
@app.route("/api/watchlist", methods=["GET"])
def api_watchlist_get():
    """自选股列表 + 实时行情 + DK 指标（D/K拐点·当前红/蓝线·信号后涨幅）。"""
    return jsonify(watchlist.evaluate())


@app.route("/api/watchlist", methods=["POST"])
def api_watchlist_post():
    """自选股 CRUD：action=add|remove|set_scope|clear_cache。

    scope 分账铁律（用户 2026-11-06）：题材和权重是两套逻辑，不能混淆。
    - short：短线/题材票，进 13:40/14:40 派单供票源；
    - trend：权重/趋势核心票（如中芯国际/宁德时代），被隔离在短线供票源之外，
      买卖判定只走中线趋势池（trend_research）。
    """
    d = request.get_json(silent=True) or {}
    action = d.get("action")
    try:
        if action == "add":
            items = watchlist.add(d["code"], d.get("name", ""), d.get("scope", "short"))
            return jsonify({"ok": True, "items": items})
        elif action == "remove":
            items = watchlist.remove(d["code"])
            return jsonify({"ok": True, "items": items})
        elif action == "set_scope":
            if d.get("scope") not in ("short", "trend"):
                return jsonify({"ok": False, "error": "scope 须为 short/trend"})
            items = watchlist.set_scope(d["code"], d["scope"])
            if items is None:
                return jsonify({"ok": False, "error": f"{d.get('code')} 不在自选池"})
            return jsonify({"ok": True, "items": items})
        elif action == "clear_cache":
            # 强制重拉 K 线（盘中调过 K 线历史时用）
            import shutil
            cache = watchlist.CACHE_DIR
            if cache.exists():
                shutil.rmtree(cache)
            return jsonify({"ok": True, "cleared": True})
        else:
            return jsonify({"ok": False, "error": "action 须为 add/remove/set_scope/clear_cache"})
    except (KeyError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)})
    except Exception as e:
        return jsonify({"ok": False, "error": f"系统错误: {e}"})


if __name__ == "__main__":
    print("=" * 56)
    print("  A股市场监控台 · 通达信风格实时看板")
    print(f"  访问: http://{config.HOST}:{config.PORT}")
    print(f"  构建戳: {BUILD_ID}   ← 重启后会变，前端据此检测新版")
    print("  Ctrl+C 退出")
    print("=" * 56)
    md.start()
    adv.start()   # ADR-0020：盘中自动跑 advisor（窗口不依赖用户打开工作台触发）
    hk.start()
    us.start()
    fut.start()
    fut_strategy.start()   # M5：期货策略（K线缓存线程）
    lk.start()
    fadv.start()   # M6：期货超短顾问（主力探测+实时/分时+快讯线程）
    brank.start()  # M7：板块榜（腾讯官方涨速 → 短线精灵板块/概念涨速事件）
    board_watch.instance().start()  # 2026-12-01：排单打板盯盘线程（无排单时空转，零开销）
    tboard.start()  # M10：细分题材反向索引（缓存命中则跳过，失败降级行业兜底）
    start_strategy()  # 首板雷达 v2：趋势题材 / 昨日涨停基线 / 快讯催化（后台低频）
    bottom_radar.instance().warm()  # 体检剩余项：预热慢接口，首个请求不再阻塞 13s
    pwatch.start() # M9：持仓实时跟踪（交易时段逐帧评估 50 万模拟盘持仓 → 分层建议+异动）
    gjd.start()    # 2026-11-06：GJD 宽基 ETF 资金面（国家队是否放量买入）
    app.run(host=config.HOST, port=config.PORT,
            debug=False, threaded=True, use_reloader=False)
