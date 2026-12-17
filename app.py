# -*- coding: utf-8 -*-
"""市场监控台 Flask 服务

启动: /opt/homebrew/anaconda3/bin/python3 app.py
访问: http://127.0.0.1:8765
"""
import data_fetcher  # 侧效应：清代理环境变量，必须最先导入
import log_util
import v8_guard       # V8 并发保险丝：必须在任何线程起来之前装好，否则会随机猝死
v8_guard.install()

from flask import Flask, make_response, jsonify, render_template, request, redirect, url_for, send_file, g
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
import evo  # 进化环：信号留痕 → 次日结算 → 阈值建议（只建议不改值）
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
import pulse  # 2026-12-12 盘中指令台：涨停→归因（题材/消息/资金/地位）→决策
import theme_index  # 2026-12-12 题材索引（东财数据中心全市场「个股↔概念」双向索引）
import intel_sentinel  # 2026-12-12 情报哨兵：消息→题材→关注池→加速→待确认买入单
import timeline  # 2026-12-16 确认台卡片里的当日分时 + 5 日线位置
import gjd_etf  # 2026-11-06 GJD 宽基 ETF 资金面（国家队是否放量买入 → 推票闸门修正项）
from datetime import datetime, timedelta
import json
import math
import secrets
import threading
import time
import traceback

app = Flask(__name__)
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

def _current_review_plan():
    """返回当前该执行/准备的三池计划：盘中看今日，收盘后看下一交易日。"""
    import review_core as rc
    now = datetime.now()
    today = now.strftime("%Y%m%d")
    plan_today = rc.load_plan(today)
    if now.hour * 60 + now.minute < 15 * 60 + 5:
        return plan_today
    plan_next = rc.load_plan(rc.next_trade_date(today))
    return plan_next or plan_today or {}


def _gate_for_plan(plan):
    """只返回与计划生效日一致的闸门，避免把昨日约束贴到明日计划上。"""
    import review_gate as rg
    target = str((plan or {}).get("for_date") or "")
    if len(target) != 8:
        # 三池生成失败时仍可使用当日/次日有效闸门的风向标，绝不回退到旧日期。
        gate = rg.load_gate(strict=False)
        asof = str((gate or {}).get("asof") or "").replace("-", "")
        return gate if len(asof) == 8 and asof >= datetime.now().strftime("%Y%m%d") else None
    try:
        day = datetime.strptime(target, "%Y%m%d").date()
        return rg.load_gate(day)
    except Exception:
        return None


def _review_watch_items(plan, gate):
    """三池交易观察 + 闸门情绪风向，按代码去重；只读，不产生交易指令。"""
    out, by_code = [], {}
    for pool in ("A", "B", "C"):
        for x in (((plan or {}).get("pools") or {}).get(pool) or []):
            code = "".join(ch for ch in str(x.get("code") or "") if ch.isdigit())
            if not code or code in by_code:
                continue
            row = {k: x.get(k) for k in
                   ("code", "name", "pool", "tag", "thesis", "trigger_price",
                    "trigger_note", "buy_method", "stop_price", "size_pct", "invalidate")}
            row.update({"code": code, "role": "交易观察", "wind_tag": "",
                        "excluded_reason": ""})
            by_code[code] = row
            out.append(row)
    focus_rows = list((gate or {}).get("focus") or [])
    focus_rows += list((gate or {}).get("focus_excluded") or [])
    for f in focus_rows:
        code = "".join(ch for ch in str(f.get("code") or f.get("symbol") or "") if ch.isdigit())
        if not code:
            continue
        excluded = str(f.get("excluded_reason") or "")
        if code in by_code:
            row = by_code[code]
            row["wind_tag"] = f.get("kind_label") or "情绪风向"
            row["excluded_reason"] = excluded
            row["role"] = "计划＋风向"
            continue
        row = {
            "code": code, "name": f.get("name") or "", "pool": "W",
            "tag": f.get("kind_label") or "情绪风向", "thesis": f.get("why") or "",
            "trigger_price": None, "trigger_note": "",
            "buy_method": "只看竞价强弱和板块联动，不作为独立买入信号",
            "stop_price": None, "size_pct": 0,
            "invalidate": excluded or "竞价或板块走弱时，作为市场降仓信号",
            "role": "情绪风向", "wind_tag": f.get("kind_label") or "情绪风向",
            "excluded_reason": excluded,
        }
        by_code[code] = row
        out.append(row)
    return out


# M7 短线精灵：自选 + 持仓 + 复盘观察标的均进入重点监控。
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

    try:
        plan = _current_review_plan()
        gate = _gate_for_plan(plan)
        codes |= {w["code"] for w in _review_watch_items(plan, gate) if w.get("code")}
    except Exception as _e:
        log_util.quiet_warn("app.py:review_focus", _e)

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


def _rotate_logs(max_mb=8):
    """启动时给 flask 日志做截断式轮转（2026-12-12）。

    launchd 用 StandardOutPath 追加写，没有轮转 → 实测 out 12MB / err 15MB 还在涨。
    必须「先复制再 truncate」而不是 rename：rename 后 launchd 的 fd 仍指向旧 inode，
    新文件永远不增长，等于把日志写丢。
    """
    import shutil
    d = Path(__file__).parent / "reports" / "logs"
    if not d.exists():
        return
    for name in ("flask.out.log", "flask.err.log"):
        f = d / name
        try:
            if not f.exists() or f.stat().st_size <= max_mb * 1024 * 1024:
                continue
            bak = f.with_name(name + ".1")
            shutil.copy2(f, bak)
            with open(f, "r+") as fh:
                fh.truncate(0)
            print(f"[boot] 日志轮转 {name} -> {bak.name}（保留一份历史）")
        except Exception as e:
            print(f"[boot] 日志轮转失败 {name}: {type(e).__name__}: {e}")


def _strategy_worker():
    """首板雷达的题材标签 + 昨日涨停基线刷新。

    2026-12-12 降频：原来无脑 60s 一次（每次都要打东财涨停池 + 题材榜）。
    实际这两样数据一天只变几十次，60s 纯属白打。改成：
    启动首分钟 10s×6 次暖机 → 盘中 180s → 非交易时段 900s。
    """
    tick = 0
    while True:
        _refresh_trend_names()
        _refresh_prev_zt()
        tick += 1
        if tick < 6:
            time.sleep(10)
            continue
        now = datetime.now()
        in_session = (now.weekday() < 5 and
                      (9, 15) <= (now.hour, now.minute) <= (15, 10))
        time.sleep(180 if in_session else 900)


def _evo_close_worker():
    """每天 15:05 落盘 + 结算 + 扫描一次（按日期打点，幂等）。"""
    mark = os.path.join(evo.DATA, "evo_last.json")
    while True:
        try:
            now = datetime.now()
            stamp = now.strftime("%Y%m%d")
            last = evo._load_json(mark, {}).get("date", "")
            if now.weekday() < 5 and now.strftime("%H:%M") >= "15:05" and last != stamp:
                rows = sprite.instance().day_rows()
                evo.save_day_snapshot(stamp, rows)
                evo.tracker().flush()
                st = evo.settle()
                evo.build_report()
                evo._atomic_write(mark, json.dumps(
                    {"date": stamp, "at": now.strftime("%H:%M:%S"), **st}, ensure_ascii=False))
                print("[evo] 收盘结算 %s rows=%d %s" % (stamp, len(rows), st))
        except Exception as e:
            print("[evo] 收盘任务失败: %s: %s" % (type(e).__name__, e))
        time.sleep(300)


def _news_archive_worker():
    """盘中每 10 分钟把当日快讯归档一次（2026-12-16）。

    为什么必须有：快讯接口每次只回最近约 200 条，盘后 23 点再拉，全天盘中消息
    早就被挤掉了 —— 复盘的「今日盘中热议」就会是空的。归档下来才能次日对照「消息
    有没有被市场买单」。只写 data/news_archive/，不碰任何交易通道。
    """
    import time as _t
    from datetime import datetime as _dtm
    while True:
        try:
            h = _dtm.now()
            if h.weekday() < 5 and (9, 10) <= (h.hour, h.minute) <= (15, 20):
                import news_chain
                day = h.strftime("%Y-%m-%d")
                news_chain.archive(news_chain._fetch_sources(), day)
            _t.sleep(600)
        except Exception as e:
            log_util.quiet_warn("app.py:news_archive", e)
            _t.sleep(300)


def start_strategy():
    threading.Thread(target=_strategy_worker, name="strategy-v2", daemon=True).start()
    nc.start()
    threading.Thread(target=_news_archive_worker, name="news-archive", daemon=True).start()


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
    # 2026-12-17：页面被浏览器缓存会看到旧卡片（旧价/旧手数，与接口数据对不上）。
    # 确认台上是"照着数字下单"的地方，宁可每帧重取，也不让缓存糊弄人。
    r = make_response(render_template("workbench.html", build_id=BUILD_ID))
    r.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    r.headers["Pragma"] = "no-cache"
    return r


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


@app.route("/api/review_brief")
def api_review_brief():
    """明日作战唯一数据源：操作结论 + 盘前观察 + 最近对账，纯读本地账与行情缓存。"""
    import review_core as rc
    try:
        now = datetime.now()
        today = now.strftime("%Y%m%d")
        plan = _current_review_plan() or {}
        gate = _gate_for_plan(plan) or {}
        posture = plan.get("posture") or {}
        summary = rc.series_summary(20)
        last = summary.get("last") or {}
        target = str(plan.get("for_date") or (gate.get("asof") or "").replace("-", "")
                     or rc.next_trade_date(today))

        plan_cap = posture.get("position_cap_pct")
        gate_cap = gate.get("position_cap_pct")
        hard = bool(gate.get("hard_block")) or plan_cap == 0
        if not plan or hard:
            new_cap = 0
        elif plan_cap is not None:
            new_cap = plan_cap
        else:
            new_cap = gate_cap
        stage = gate.get("stage") or posture.get("stage") or last.get("stage") or "观察"
        if not plan:
            action = "等待复盘计划"
            reason = "尚未生成可执行的三池计划，不根据旧名单操作。"
        elif hard:
            action = "不开新仓，只观察"
            reason = gate.get("reason") or posture.get("note") or "退潮防守，等待下一轮信号。"
        else:
            action = "等待触发，不提前抢跑"
            reason = gate.get("reason") or posture.get("note") or "只按预设触发条件执行。"
        if hard:
            avoid = ["不接力、不低吸、不抄底；观察标的触及触发价也不开仓",
                     "只执行持仓风控；总仓硬顶不等于可用买入额度"]
        else:
            avoid = list(gate.get("avoid") or [])

        watch = _review_watch_items(plan, gate)
        rows, rows_at = md.get_full_rows()
        quotes = {str(r.get("code")): r for r in (rows or []) if r.get("code")}
        for w in watch:
            q = quotes.get(w["code"]) or {}
            w["quote"] = {k: q.get(k) for k in
                          ("price", "pct", "open", "prev_close", "amount_yi", "vol_ratio")}
            if hard or (w.get("size_pct") or 0) <= 0 or w.get("excluded_reason"):
                w["action"] = "只观察"
            elif w.get("pool") == "W":
                w["action"] = "看情绪"
            else:
                w["action"] = "等触发"

        hm = now.hour * 100 + now.minute
        if not watch:
            monitor_text = "暂无观察标的"
        elif target > today:
            monitor_text = "已纳入次日 09:15 竞价监控"
        elif hm < 915:
            monitor_text = "待 09:15 开始竞价监控"
        elif hm < 930:
            monitor_text = "竞价监控中"
        elif hm <= 1500:
            monitor_text = "盘中重点异动监控中"
        else:
            monitor_text = "今日监控已结束"
        quote_at = (datetime.fromtimestamp(rows_at).strftime("%Y-%m-%d %H:%M:%S")
                    if rows_at else "")
        return jsonify({
            "ok": True, "today": today, "target_date": target,
            "is_next": target > today, "generated_at": now.strftime("%F %T"),
            "decision": {
                "stage": stage, "action": action, "reason": reason,
                "hard_block": hard, "new_position_cap_pct": new_cap,
                "total_position_cap_pct": gate_cap if gate_cap is not None else new_cap,
                "single_pos_cap_pct": 0 if hard else gate.get("single_pos_cap_pct"),
                "max_picks": 0 if hard else gate.get("max_picks"),
                "max_board_days": gate.get("max_board_days"),
                "mode": gate.get("mode") or "missing", "gate_ready": bool(gate),
                "avoid": avoid, "pending_sell": gate.get("pending_sell") or [],
            },
            "plan": {"for_date": plan.get("for_date"), "source_date": plan.get("source_date"),
                     "counts": plan.get("counts") or {}, "exit_rules": plan.get("exit_rules") or []},
            "watch": watch,
            "monitor": {"text": monitor_text, "count": len(watch),
                        "window": "09:15–09:30 竞价观察；09:30 后重点异动提醒",
                        "quote_at": quote_at,
                        "quote_label": "竞价/现价" if target <= today else "最近收盘参考"},
            "summary": summary,
            "ledger": rc.ledger(3), "ledger_summary": rc.ledger_summary(20),
            "report_url": (f"/reports/review_daily_{last.get('date')}.md" if last.get("date") else ""),
        })
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"})


@app.route("/api/review_core")
def api_review_core():
    """复盘闭环：情绪六件套时序 + 次日三池(if-then) + 计划对账。

    纯读本地文件（data/emotion_history.jsonl / data/review_plans / data/review_ledger.jsonl），
    不做实时取数 —— 保证前端轮询不会拖慢工作台。
    """
    import datetime as _dt
    import review_core as rc
    today = _dt.datetime.now().strftime("%Y%m%d")
    try:
        summary = rc.series_summary(20)
    except Exception as e:
        summary = {"error": f"{type(e).__name__}: {e}"}
    # 盘中最该看的是"今天这张计划"（昨天定的），收盘后才有明天那张。
    # 所以：今天 → 明天 → latest 依次回落，并在 next 里带上明日预览。
    plan, plan_next = {}, {}
    try:
        nxt = rc.next_trade_date(today)
        plan_next = rc.load_plan(nxt)
        plan = rc.load_plan(today) or plan_next or rc.load_plan("latest")
        if plan and plan.get("for_date") and plan["for_date"] != today:
            plan["stale"] = True          # 展示的不是今天该执行的那份
        if plan_next and plan_next.get("for_date") != plan.get("for_date"):
            plan = dict(plan)
            plan["next"] = plan_next
    except Exception as e:
        plan = {"error": f"{type(e).__name__}: {e}"}
    try:
        led = rc.ledger(10)
        led_sum = rc.ledger_summary(20)
    except Exception:
        led, led_sum = [], {}
    # 信号体检：首板雷达封板事件的次日表现（只读缓存，不在这里打行情请求）
    sig = {}
    try:
        import os as _os
        _p = _os.path.join(rc.DATA, "signal_perf.json")
        if _os.path.exists(_p):
            with open(_p, encoding="utf-8") as _f:
                _d = json.load(_f)
            _items = list((_d.get("items") or {}).values())
            _ds = sorted({v.get("date") for v in _items if v.get("date")})[-10:]
            _items = [v for v in _items if v.get("date") in _ds]   # 与日报同窗口
            sig = {"updated_at": _d.get("updated_at"),
                   "n": len(_items),
                   "summary": rc._sig_agg(_items) if _items else None}
    except Exception:
        sig = {}
    return jsonify({"today": today, "summary": summary, "plan": plan,
                    "ledger": led, "ledger_summary": led_sum, "signal": sig,
                    "series": rc.series(20) if True else []})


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
        first = []
        for x in zt:
            st = str(x.get("stat", ""))
            lb = x.get("lianban") or 1
            m = _re.match(r"^(\d+)\s*/\s*(\d+)$", st)
            boards = int(m.group(2)) if m else lb
            if boards <= 1:                       # 只看首板，排除连板/接力
                first.append(x)
        import bottom_surge as _bs
        ranked = firstboard_setup.rank(first, lambda c: _bs.daily_k(c, n=40))
        strong = [r for r in ranked if r.get("verdict") == "强候选"]
        pick = strong[0] if strong else (ranked[0] if ranked else None)
        return {
            "ok": True,
            "asof": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "zt_count": len(zt), "first_count": len(first),
            "pick": pick, "ranked": ranked[:12],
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


_PULSE_AUTO_SEEN = {}   # {(date, code)} 今日已自动生成过确认单的票（进程内幂等）


def _pulse_auto_confirm(payload):
    """「可打」→ 直接生成待确认买入单（用户口径 2026-12-12：不再止步排单池）。

    纯逻辑在 pulse.auto_confirm（可单测），这里只注入落盘函数。
    只在交易时段写（09:25–11:35 / 12:55–15:05，工作日），打板价 = trigger_price；
    同一票每天只自动写一次；写库仍要人工在确认台点「买入」。
    """
    # 2026-12-17：退潮硬阻断期间"可打"单也要落闸门口径（只登记 0 手 + 写明禁止开仓），
    # 不能闸门说禁止开仓、确认台还递 30 手买单。
    _g = {}
    try:
        _g = intel_sentinel.load_gate() or {}
    except Exception:
        _g = {}
    _block = bool(_g.get("hard_block"))

    def _build(**kw):
        if _block:
            kw["why"] = f"{kw.get('why','')}【闸门·{_g.get('stage') or '退潮'}·禁止开仓】"
            kw["lots"] = 0
        return intel_sentinel.build_confirm_items(**kw)

    return pulse.auto_confirm(payload, build=_build, seen=_PULSE_AUTO_SEEN)


@app.route("/api/evo")
def api_evo():
    """进化环看板：事件样本 / 阈值建议 / 漏报解剖 / 因子区隔度。"""
    try:
        rep = json.loads(open(evo.REPORT, encoding="utf-8").read())
    except Exception:
        try:
            rep = evo.build_report()
        except Exception as e:
            return jsonify({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})
    rep["ok"] = True
    rep["params"] = evo._load_json(evo.PARAMS, {}).get("params", {})
    return jsonify(rep)


@app.route("/api/evo/scan", methods=["POST"])
def api_evo_scan():
    """手动触发一次收盘结算 + 扫描（不改任何参数值）。"""
    try:
        n = sprite.instance().day_rows()
        evo.save_day_snapshot(datetime.now().strftime("%Y%m%d"), n)
        evo.tracker().flush()
        st = evo.settle()
        rep = evo.build_report()
        return jsonify({"ok": True, "rows": len(n), "settle": st,
                        "events": rep.get("events"), "advice": rep.get("advice")})
    except Exception as e:
        return jsonify({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})


# 账本索引（2026-12-12 界面收敛）：界面只留盯盘/复盘，后台模块的账必须可查。
_LEDGERS = [
    ("signal_events.jsonl", "冲刺候选峰值留痕（进化燃料）", "sprite → evo"),
    ("evo_report.json", "进化扫描：阈值建议/漏报解剖/因子区隔", "evo"),
    ("evo_params.json", "可调参数当前值 + 建议值", "evo"),
    ("emotion_history.jsonl", "情绪六件套日线（涨停/跌停/炸板/封板率/高度/分布）", "review_core"),
    ("review_ledger.jsonl", "次日三池对账（命中率/错误类型）", "review_core.settle"),
    ("signal_perf.json", "首板封板事件次日表现", "review_core"),
    ("gene_board.json", "行业涨停家数历史", "review_core"),
    ("intel_state.json", "情报池/关注池（情报哨兵转后台后的账）", "intel_sentinel"),
    ("zt_strength_history.jsonl", "板块强度时序快照", "zt_board_stat"),
    ("gate_history", "每日闸门快照（仓位/只数/连板上限）", "review_gate"),
    ("review_plans", "次日三池计划（A/B/C + if-then）", "review_core.build_plan"),
    ("reviews", "每日复盘稿", "review_core"),
]


def _ledger_row(name, desc, src):
    rel = name
    path = os.path.join(evo.DATA, rel)
    if not os.path.exists(path):
        return {"name": rel, "desc": desc, "src": src, "count": 0,
                "updated": "", "kb": 0, "missing": True}
    try:
        if os.path.isdir(path):
            fs = [f for f in os.listdir(path) if not f.startswith(".")]
            count = len(fs)
            mt = max([os.path.getmtime(os.path.join(path, f)) for f in fs] or [os.path.getmtime(path)])
            kb = round(sum(os.path.getsize(os.path.join(path, f)) for f in fs) / 1024.0, 1)
        elif path.endswith(".jsonl"):
            count = 0
            with open(path, encoding="utf-8") as f:
                for _ in f:
                    count += 1
            mt = os.path.getmtime(path)
            kb = round(os.path.getsize(path) / 1024.0, 1)
        else:
            data = json.loads(open(path, encoding="utf-8").read() or "{}")
            if isinstance(data, dict):
                inner = data.get("items") or data.get("codes") or data.get("params")
                count = len(inner) if isinstance(inner, (dict, list)) else 1
            elif isinstance(data, list):
                count = len(data)
            else:
                count = 1
            mt = os.path.getmtime(path)
            kb = round(os.path.getsize(path) / 1024.0, 1)
        return {"name": rel, "desc": desc, "src": src, "count": count,
                "updated": datetime.fromtimestamp(mt).strftime("%m-%d %H:%M"),
                "kb": kb, "missing": False}
    except Exception as e:
        return {"name": rel, "desc": desc, "src": src, "count": -1,
                "updated": "", "kb": 0, "error": "%s: %s" % (type(e).__name__, e)}


@app.route("/api/ledgers")
def api_ledgers():
    rows = [_ledger_row(*x) for x in _LEDGERS]
    return jsonify({"ok": True, "rows": rows,
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "data_dir": evo.DATA})


_PAN_INDEX = [("sh000001", "上证指数"), ("sz399001", "深证成指"), ("sz399006", "创业板指"),
              ("sh000688", "科创50"), ("sh000300", "沪深300"), ("sh000852", "中证1000")]


def _pan_index_rows():
    """指数走新浪（东财 push2 在本机会被限频断连，实测 5 分钟内 3 次即 RemoteDisconnected）。

    新浪一次返回沪深京全部指数，本地挑 6 条，带今开/昨收/最高/最低，
    据此算分时强弱标签，给盯盘的人一句话定位今天环境。
    """
    import akshare as ak
    d = ak.stock_zh_index_spot_sina()
    m = {str(r["代码"]): r for _, r in d.iterrows()}
    rows = []
    for code, name in _PAN_INDEX:
        r = m.get(code)
        if r is None:
            continue
        price = float(r["最新价"]); prev = float(r["昨收"])
        op = float(r["今开"]); hi = float(r["最高"]); lo = float(r["最低"])
        pct = float(r["涨跌幅"])
        open_gap = (op - prev) / prev * 100 if prev else 0
        rng = (hi - lo) or 1e-9
        pos = (price - lo) / rng
        if pct >= 0.5 and open_gap <= 0.2 and pos > 0.6:
            tag = "低开走强"
        elif pct >= 0.5 and open_gap >= 0.3:
            tag = "高开走强"
        elif pct <= -0.5 and open_gap >= 0.2:
            tag = "高开走弱"
        elif pct <= -0.5 and pos < 0.4:
            tag = "低开走弱"
        elif abs(pct) < 0.3:
            tag = "窄幅震荡"
        else:
            tag = "冲高回落" if pos < 0.45 else ("震荡走强" if price >= prev else "震荡走弱")
        rows.append({"code": code, "name": name, "price": round(price, 2),
                     "prev": round(prev, 2),
                     "pct": round(pct, 2), "amount_yi": round(float(r["成交额"]) / 1e8),
                     "open_gap": round(open_gap, 2), "pos": round(pos, 2), "tag": tag})
    return rows


def _pan_sector_rank(kind, n_top=6, n_bot=5):
    """板块资金走同花顺即时榜（净额已是亿元），按净额排序取流入/流出两端。"""
    import akshare as ak
    fn = ak.stock_fund_flow_industry if kind == "hy" else ak.stock_fund_flow_concept
    d = fn(symbol="即时")
    rows = []
    for _, r in d.iterrows():
        try:
            net = float(r["净额"])
        except Exception:
            continue
        if net != net:
            continue
        try:
            pct = round(float(r["行业-涨跌幅"]), 2)
        except Exception:
            pct = None
        rows.append({"name": str(r["行业"]), "pct": pct, "net_yi": round(net, 2),
                     "lead": str(r["领涨股"]) if r.get("领涨股") is not None else "",
                     "lead_pct": round(float(r["领涨股-涨跌幅"]), 2)
                                 if str(r.get("领涨股-涨跌幅")) not in ("None", "nan", "") else None})
    rows.sort(key=lambda x: x["net_yi"], reverse=True)
    return {"top": rows[:n_top], "bottom": rows[-n_bot:][::-1], "total": len(rows)}


# ---- 指数迷你分时（2026-12-12） --------------------------------------------
# sparkline 要的是「今天怎么走的」，所以必须在服务端持续采样：前端不打开页面也得有曲线。
_PAN_HIST = {}
_PAN_HIST_DAY = {"d": ""}


def _pan_hist_push(rows):
    today = datetime.now().strftime("%Y%m%d")
    if _PAN_HIST_DAY["d"] != today:
        _PAN_HIST.clear()
        _PAN_HIST_DAY["d"] = today
    mkey = datetime.now().strftime("%H%M")
    for r in rows:
        h = _PAN_HIST.setdefault(r["code"], [])
        # 按分钟去重：前端轮询和 worker 采样可能撞在同一分钟，只保留该分钟最后价，避免锯齿
        px = round(float(r["price"]), 2)
        if h and h[-1][0] == mkey:
            h[-1] = (mkey, px)
        else:
            h.append((mkey, px))
        if len(h) > 700:
            del h[:len(h) - 700]


def _pan_index_block():
    rows = _pan_index_rows()
    _pan_hist_push(rows)
    for r in rows:
        # 全天曲线（每分钟 1 点，一天约 240 点）：要能看出「低开走强」的全程，不只最后一段
        r["spark"] = [v for _, v in _PAN_HIST.get(r["code"], [])]
    return rows


_PAN_IDX_CACHE = {"at": 0.0, "rows": None}
_PAN_SEC_CACHE = {}


def _pan_index_cached():
    """指数块缓存 25s：worker 采样与前端轮询共用，失败直接抛（要的是「这次没取到」，不是旧值）。"""
    now = time.time()
    if _PAN_IDX_CACHE["rows"] is not None and now - _PAN_IDX_CACHE["at"] < 25:
        return _PAN_IDX_CACHE["rows"]
    rows = _pan_index_block()
    _PAN_IDX_CACHE["at"] = now
    _PAN_IDX_CACHE["rows"] = rows
    return rows


def _pan_sector_cached(kind):
    """板块资金缓存 180s：同花顺两个榜一次拉几百行，20s 刷一次纯属浪费。"""
    now = time.time()
    hit = _PAN_SEC_CACHE.get(kind)
    if hit and now - hit["at"] < 180:
        return hit["data"]
    blk = _pan_sector_rank(kind)
    _PAN_SEC_CACHE[kind] = {"at": now, "data": blk}
    return blk


def _pan_hist_save():
    """采样落盘：重启 flask 不该丢掉当天的曲线（一天 240 点 × 6 指数，几十 KB）。"""
    try:
        d = Path(__file__).parent / "data" / "pan_hist"
        d.mkdir(parents=True, exist_ok=True)
        f = d / (_PAN_HIST_DAY["d"] + ".json")
        f.write_text(json.dumps(_PAN_HIST, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        print(f"[pan] 落盘失败: {e}")


def _pan_hist_load():
    try:
        d = Path(__file__).parent / "data" / "pan_hist"
        today = datetime.now().strftime("%Y%m%d")
        f = d / (today + ".json")
        if not f.exists():
            return
        raw = json.loads(f.read_text(encoding="utf-8"))
        _PAN_HIST.clear()
        for k, v in raw.items():
            _PAN_HIST[k] = [(str(a), float(b)) for a, b in v]
        _PAN_HIST_DAY["d"] = today
        print(f"[pan] 恢复当日曲线 {len(_PAN_HIST)} 条（{today}）")
    except Exception as e:
        print(f"[pan] 恢复曲线失败: {e}")


def _hk_core_worker():
    """每天算一次港股核心资产位置（52 周高低 / 20 日线）。

    10 只 × 5000 行日线 ≈ 7s，绝不能挂在请求路径上；写完文件接口只读缓存。
    周末也跑（数据是上一个交易日，标签照样有参考价值）。
    """
    while True:
        try:
            today = datetime.now().strftime("%Y-%m-%d")
            f = Path(__file__).parent / "data" / "hk_core_pos.json"
            need = True
            if f.exists():
                try:
                    if json.loads(f.read_text(encoding="utf-8")).get("date") == today:
                        need = False
                except Exception as e:
                    print(f"[hk_core] 位置缓存解析失败，重算: {type(e).__name__}: {e}")
            if need:
                pos = overseas_fetcher.hk_core_positions()
                if pos:
                    f.write_text(json.dumps({"date": today, "rows": pos}, ensure_ascii=False),
                                 encoding="utf-8")
                    print(f"[hk_core] 位置已更新 {len(pos)} 只（{today}）")
        except Exception as e:
            print(f"[hk_core] 位置更新失败: {type(e).__name__}: {e}")
        time.sleep(1800)


def _pan_sample_worker():
    """交易时段 30s 采一帧，其余时段 10 分钟一帧（只为了不断档，不空转）。"""
    while True:
        try:
            now = datetime.now()
            hm = now.hour * 60 + now.minute
            in_sess = bool(now.weekday() < 5 and ((570 <= hm <= 690) or (780 <= hm <= 900)))
            _PAN_IDX_CACHE["rows"] = None   # 强制这一帧真取一次
            _pan_index_cached()
            _pan_hist_save()
        except Exception as e:
            print(f"[pan] 采样失败: {type(e).__name__}: {e}")
        time.sleep(30 if in_sess else 600)


def _auction_worker():
    """09:25 竞价撮合结束后抓一帧全 A，落盘 data/auction/YYYYMMDD.json。

    【为什么必须留档】一只票今天能不能封住，09:25 竞价基本就定了：
    浙大网新 600797 / 九安医疗 002432 竞价一字（开=涨停，换手 1.35%/0.67%）→ 全天没打开；
    五洲新春 603667 竞价高开 +8.15%、冲板后炸板、换手 9% → 负反馈。
    盘中「5 分钟涨幅」看不出这个差别，竞价快照是唯一证据，也是次日回测的输入。
    """
    while True:
        try:
            now = datetime.now()
            hm = now.hour * 60 + now.minute + now.second / 60.0
            d = Path(__file__).parent / "data" / "auction"
            f = d / f"{now:%Y%m%d}.json"
            if now.weekday() < 5 and 566 <= hm <= 578 and not f.exists():
                rows, _at = md.get_full_rows()
                out = {}
                for r in (rows or []):
                    pc = float(r.get("prev_close") or 0)
                    op = float(r.get("open") or 0)
                    if pc <= 0 or op <= 0:
                        continue
                    out[r["code"]] = {
                        "name": r.get("name"), "open": op, "prev_close": pc,
                        "open_pct": round((op - pc) / pc * 100, 2),
                        "amount_yi": r.get("amount_yi"), "turnover": r.get("turnover"),
                        "vol_ratio": r.get("vol_ratio"), "bid1_vol": r.get("bid1_vol"),
                        "zt_price": r.get("zt_price"),
                        "limit_open": bool(r.get("zt_price")) and abs(op - float(r["zt_price"])) < 0.011,
                    }
                if out:
                    d.mkdir(exist_ok=True)
                    f.write_text(json.dumps({"date": now.strftime("%Y-%m-%d"),
                                             "at": now.strftime("%H:%M:%S"),
                                             "rows": out}, ensure_ascii=False), encoding="utf-8")
                    one = sum(1 for v in out.values() if v["limit_open"])
                    print(f"[auction] 竞价快照已落盘 {len(out)} 只（一字/准一字 {one} 只）")
        except Exception as e:
            print(f"[auction] 快照失败: {type(e).__name__}: {e}")
        time.sleep(15)


def _pan_build():
    """盯盘页「大盘 · 板块资金」：指数 6 条 + 行业/概念资金流入流出榜。

    板块资金比涨幅有用：涨幅是结果，资金是过程。净流入持续为正而涨幅落后的板块，
    是第二天接力候选；净流出但涨幅居前的，是出货。
    """
    out = {"ts": datetime.now().strftime("%H:%M:%S"), "index": [], "sector": {}}
    try:
        out["index"] = _pan_index_cached()
    except Exception as e:
        out["index_err"] = f"{type(e).__name__}: {e}"
    for k in ("hy", "gn"):
        try:
            out["sector"][k] = _pan_sector_cached(k)
        except Exception as e:
            out["sector"][k] = {"top": [], "bottom": [], "err": f"{type(e).__name__}: {e}"}
    return out


@app.route("/api/market_pan")
def api_market_pan():
    """盯盘页顶部：大盘指数 + 板块资金流。60s 缓存，失败回吐上一次。"""
    return _cached("market_pan", 20, _pan_build)


_OVERSEAS_NOISE = ("辞职", "大选", "竞选", "约谈", "表态", "称将", "民调", "枪击", "坠机", "地震")


@app.route("/api/us_overnight")
def api_us_overnight():
    """隔夜美股：板块 ETF + 龙头 + A 股映射。一天只变一次（美股收盘后），5 分钟缓存足够。"""
    return _cached("us_overnight", 300, overseas_fetcher.us_overnight)


def _intel_pool():
    """情报哨兵的全量快讯池。

    snapshot() 只给最近 40 条（self._items[:40]），而「阿里平头哥」「港股 IPO」这类
    隔夜/盘后的关键消息，到第二天开盘早被挤出 40 条了。所以这里合并落盘文件
    data/intel_state.json（全量 200+），按正文去重。
    """
    pool, seen = [], set()
    try:
        for it in (intel_sentinel.instance().snapshot().get("items") or []):
            k = str(it.get("title") or it.get("text") or "")[:60]
            if k and k not in seen:
                seen.add(k)
                pool.append(it)
    except Exception as e:
        print(f"[hk_core] 内存快讯池不可用: {type(e).__name__}: {e}")
    try:
        d = json.loads((Path(__file__).parent / "data" / "intel_state.json").read_text(encoding="utf-8"))
        for it in (d.get("items") or []):
            k = str(it.get("title") or it.get("text") or "")[:60]
            if k and k not in seen:
                seen.add(k)
                pool.append(it)
    except Exception as e:
        print(f"[hk_core] 落盘快讯池不可用: {type(e).__name__}: {e}")
    return pool


def _hk_core_news(n=3):
    """港股核心资产相关快讯：阿里/腾讯/平头哥/通义/混元…（复用情报哨兵，不新开源）。"""
    kws = getattr(config, "HK_CORE_NEWS_KEYWORDS", [])
    out = []
    for it in _intel_pool():
        t = str(it.get("title") or "") + " " + str(it.get("text") or "")
        hit = [k for k in kws if k in t]
        if not hit:
            continue
        out.append({"text": (it.get("title") or it.get("text") or "")[:80],
                    "hit": hit[0], "level": int(it.get("level") or 1),
                    "at": it.get("first_seen") or it.get("time") or ""})
    # 只留最近两天的：老新闻挂在「核心资产」下面会误导成今天有催化
    d0 = datetime.now()
    ok_days = {d0.strftime("%m-%d"), (d0 - timedelta(days=1)).strftime("%m-%d")}
    keep = [x for x in out if not x.get("at") or str(x["at"])[:5] in ok_days]
    keep.sort(key=lambda x: (-x["level"], x["at"]))
    return keep[:n]


def _hk_core_build():
    d = overseas_fetcher.hk_core()
    d["news"] = _hk_core_news()
    return d


@app.route("/api/hk_core")
def api_hk_core():
    """港股核心资产（腾讯/阿里/小米…）：实时涨跌 + 52 周回撤 + 20 日线位置。60s 缓存。"""
    return _cached("hk_core", 60, _hk_core_build)


@app.route("/api/hk_solo")
def api_hk_solo():
    """港股独立标的：A 股买不到的新经济票，无涨跌停。与 A 股同开，60s 缓存。"""
    return _cached("hk_solo", 60, overseas_fetcher.hk_solo)


@app.route("/api/overseas")
def api_overseas():
    """隔夜外盘「消息」→ A股开盘策略线索（2026-12-12）。

    港美股实时行情模块已撤：实时报价对打板没用，有用的是「隔夜发生了什么」——
    纳指/费半怎么收的、美联储说什么、有没有新一轮制裁或出口管制、港股中概怎么走。
    这里不新开数据源，直接复用情报哨兵的快讯池，按 geo==us 或外盘关键词筛，
    再按 level 降序给 6 条 + 题材映射，给指令台当开盘前的策略背景。
    """
    if not getattr(config, "OVERSEAS_NEWS_ENABLED", False):
        return jsonify({"ok": True, "enabled": False, "items": [], "themes": [], "count": 0})
    try:
        snap = intel_sentinel.instance().snapshot()
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}",
                        "items": [], "themes": [], "count": 0})
    kws = getattr(config, "OVERSEAS_NEWS_KEYWORDS", [])
    picked = []
    for it in (snap.get("items") or []):
        text = str(it.get("text") or "") + " " + str(it.get("title") or "")
        # 只认「命中策略关键词」这条，不认 geo==us：geo 判的是"提到美国"，
        # 会把"以驻美大使辞职""鲁比奥将离职"这类纯政治八卦全带进来（实测 4/6 是噪音）。
        if not any(k in text for k in kws):
            continue
        if any(k in text for k in _OVERSEAS_NOISE):
            continue
        picked.append({
            "text": (it.get("title") or it.get("text") or "")[:90],
            "themes": it.get("themes") or [],
            "level": int(it.get("level") or 1),
            "direction": it.get("direction") or "",
            "at": it.get("first_seen") or it.get("time") or "",
            "source": it.get("source_name") or "",
        })
    picked.sort(key=lambda x: (-x["level"], x["at"]), reverse=False)
    top = picked[:6]
    counter = {}
    for x in top:
        for t in x["themes"]:
            counter[t] = counter.get(t, 0) + 1
    themes = [{"name": k, "n": v}
              for k, v in sorted(counter.items(), key=lambda kv: -kv[1])[:6]]
    return jsonify({"ok": True, "enabled": True, "count": len(picked), "items": top,
                    "themes": themes,
                    "ts": datetime.now().strftime("%H:%M:%S")})


@app.route("/api/zt_events")
def api_zt_events():
    """短线精灵事件流（2026-12-15）：首封 / 炸板 / 回封 + 确认台打分结论。

    与 /api/pulse 的区别：pulse 是"当前所有涨停票的横截面打分"（每票一条、会覆盖），
    这里是"事件流"（只记状态迁移，因此能看出巨轮第一次封、炸了、又回封的三段过程）。
    """
    try:
        day = datetime.now().strftime("%Y-%m-%d")
        p = config.BASE_DIR / "data" / f"zt_events_{day}.json"
        if not p.exists():
            return jsonify({"ok": False, "events": [],
                            "message": "事件流尚未启动（盘中每 30s 扫一轮）"})
        d = json.loads(p.read_text(encoding="utf-8"))
        d["ok"] = True
        return jsonify(d)
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}", "events": []})


@app.route("/api/channels")
def api_channels():
    """数据通道池健康（2026-12-16）：一条断了立刻切下一条，恢复后自动切回。

    页面/复盘都能直接看到「当前用的是哪条通道、谁在熔断、上次失败原因」，
    不用再猜数据到底来自东财还是备用源。
    """
    try:
        import channel_pool as cp
        return jsonify({"ok": True, "status": cp.status(),
                        "events": cp.events()[-20:]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)[:200]}), 500


@app.route("/api/shadow")
def api_shadow():
    """影子账本（2026-12-15 支线）：确认台弹过的每一单都按 50 万虚拟成交，次日结算，给确认台打分。

    回答两个问题：① 这套推票到底是正期望还是负期望；② 哪一段分数可信、哪一段是噪音。
    """
    try:
        import shadow_book as sb
        day = datetime.now().strftime("%Y-%m-%d")
        book_p = config.BASE_DIR / "data" / "shadow_book.json"
        book = {}
        if book_p.exists():
            try:
                book = json.loads(book_p.read_text(encoding="utf-8")) or {}
            except Exception:
                book = {}
        trades = book.get("trades") or []
        closed = [t for t in trades if t.get("status") == "closed"]
        opened = [t for t in trades if t.get("status") == "open"]
        control = [t for t in trades if t.get("status") == "control"]
        pnl = sum(float(t.get("pnl") or 0) for t in closed)
        wins = len([t for t in closed if float(t.get("pnl") or 0) > 0])
        stats = {
            "cash_init": book.get("cash_init") or sb.CASH_INIT,
            "closed": len(closed), "open": len(opened), "control": len(control),
            "pnl": round(pnl, 2),
            "win_rate": round(wins / len(closed), 4) if closed else None,
            "avg_pct": round(sum(float(t.get("pnl_pct") or 0) for t in closed) / len(closed), 2) if closed else None,
            "expectancy": round(pnl / len(closed), 2) if closed else None,
        }
        bands = []
        for label, lo, hi in sb.BANDS:
            grp = [t for t in closed if lo <= float(t.get("score") or 0) < hi]
            if not grp:
                continue
            w = len([t for t in grp if float(t.get("pnl") or 0) > 0])
            bands.append({
                "band": label, "n": len(grp), "win_rate": round(w / len(grp), 4),
                "avg_pct": round(sum(float(t.get("pnl_pct") or 0) for t in grp) / len(grp), 2),
                "pnl": round(sum(float(t.get("pnl") or 0) for t in grp), 2),
            })
        pops_p = config.BASE_DIR / "data" / f"shadow_pops_{day}.json"
        today = []
        if pops_p.exists():
            try:
                today = (json.loads(pops_p.read_text(encoding="utf-8")) or {}).get("rows") or []
            except Exception:
                today = []
        sell_p = config.BASE_DIR / "reports" / f"shadow_sell_plan_{day}.json"
        sell_plan = []
        if sell_p.exists():
            try:
                sell_plan = (json.loads(sell_p.read_text(encoding="utf-8")) or {}).get("items") or []
            except Exception:
                sell_plan = []
        return jsonify({
            "ok": True, "day": day, "asof": datetime.now().strftime("%H:%M:%S"),
            "stats": stats, "bands": bands,
            "today": today[-30:], "sell_plan": sell_plan,
            "recent": [t for t in sorted(
                trades, key=lambda x: (x.get("open_date") or "", x.get("open_ts") or ""))[-40:]][::-1],
            "rule": sb.SELL_RULE,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}", "stats": {},
                        "bands": [], "today": [], "recent": []})


@app.route("/api/pulse")
def api_pulse():
    """盘中指令台（2026-12-12）：每只涨停票一条可执行结论。

    回答三件事：凭什么涨（题材几家/快讯几条/昨日龙虎榜谁买）、现在能不能打
    （几板/封得多早/封单多厚/板块地位）、打完盯什么（触发价/止损/失效条件）。
    输入全是已就绪的内存快照 + 本地龙虎榜缓存，单次组装毫秒级，面板可 30s 轮询。
    """
    try:
        snap = md.snapshot()
        brank_snap = brank.snapshot()
        groups_theme = _build_zt_theme_groups(snap, brank_snap)
        groups_ind = _build_zt_board_groups(snap, brank_snap)
        stage = None
        try:
            stage = (mood_engine.cycle_judge(md) or {}).get("stage")
        except Exception as e:
            print(f"[pulse] 情绪阶段判定失败，指令台不叠阶段闸门: {type(e).__name__}: {e}")
        cap = None
        try:
            import review_gate
            cap = (review_gate._POLICY.get(stage) or (None,))[0]
        except Exception as e:
            print(f"[pulse] 复盘闸门仓位 cap 读取失败，按不限额处理: {type(e).__name__}: {e}")
        prev_map, prev_date = pulse.load_prev_counts()
        payload = pulse.build(snap, groups_theme, groups_ind,
                              heat=nc.heat(), lhb=pulse.load_lhb(),
                              stage=stage, cap=cap,
                              prev_map=prev_map, prev_date=prev_date,
                              top=999)   # 全量算：结论缓存要覆盖「放弃」档，前端只展示前 12
        # 卖出侧：在 position_watch 的个股结论上叠一层板块环境裁决
        try:
            pw = pwatch.snapshot() or {}
            payload["positions"] = pulse.build_positions(
                pw.get("rows") or [], groups_theme, groups_ind, prev_map, prev_date)
            payload["positions_asof"] = pw.get("asof")
        except Exception as e:
            payload["positions"] = []
            payload["positions_err"] = f"{type(e).__name__}: {e}"
        # 可打 → 直接落待确认买入单（盘中每票每天一次，幂等）
        try:
            n, codes = _pulse_auto_confirm(payload)
            payload["auto_confirmed"] = n
            payload["auto_confirm_codes"] = sorted(set(codes) | set(
                getattr(api_pulse, "_codes_today", set())))
            api_pulse._codes_today = set(payload["auto_confirm_codes"])
        except Exception as e:
            payload["auto_confirmed"] = 0
            payload["auto_confirm_err"] = f"{type(e).__name__}: {e}"
        # 2026-12-15：把指令台结论落成紧凑缓存，给封板通道（intel_sentinel.sealed_tick）出单前查。
        # 此前两条通道各判各的：确认台给「放弃」的二六三出排队单，指令台同时说放弃，用户无从判断。
        try:
            _pvf = config.BASE_DIR / "data" / f"pulse_verdicts_{datetime.now().strftime('%Y-%m-%d')}.json"
            _pvf.parent.mkdir(parents=True, exist_ok=True)
            # 2026-12-15：改成当日累积合并，不做覆盖写。
            # 原因：炸板/回落的票会从涨停池消失，覆盖写就把它的分数一起抹掉 ——
            # 影子账本要按分数段校准确认台质量，样本缺一半就没法判断阈值该不该调。
            try:
                _old = json.loads(_pvf.read_text(encoding="utf-8")) or {}
            except Exception:
                _old = {}
            if not isinstance(_old, dict):
                _old = {}
            _old.update({
                str(i.get("code")): {
                    "name": i.get("name"), "verdict": i.get("verdict"),
                    "score": i.get("score"), "reason": i.get("reason"),
                    "theme_zt": i.get("theme_zt"),
                    "seen_at": datetime.now().strftime("%H:%M:%S"),
                } for i in (payload.get("items") or [])
            })
            _pvf.write_text(json.dumps(_old, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            print(f"[pulse] 结论缓存写入失败: {type(e).__name__}: {e}")
        payload["items_total"] = len(payload.get("items") or [])
        if len(payload.get("items") or []) > 12:
            payload["items"] = payload["items"][:12]   # 前端仍只展示前 12，全量已进缓存
            # 截断后必须重算 hidden：此前 build 按全量算出 hidden=0，截断后界面就说
            # "另有 0 只未展示"，实际有 20 只没露脸，用户想核价都没地方点（2026-12-16）
            payload["items_hidden"] = max(0, payload["items_total"] - len(payload["items"]))
        return jsonify(payload)
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}",
                        "items": [], "fade": [], "hot": [], "counts": {}})


@app.route("/api/pulse/confirm", methods=["POST"])
def api_pulse_confirm():
    """把「可打」变成待确认买入单（2026-12-12）。

    用户口径：可打不再止步于排单池，要直接落一张待确认买入单，
    确认台点「买入」即写 50 万模拟盘。这里只写本地 pending 文件，不碰任何外部通道。
    """
    d = request.get_json(silent=True) or {}
    code = str(d.get("code") or "").strip()
    name = str(d.get("name") or "").strip()
    if not code:
        return jsonify({"ok": False, "error": "code 必填"})
    try:
        px = float(d.get("price") or 0)
    except Exception:
        px = 0.0
    if px <= 0:
        return jsonify({"ok": False, "error": "price 无效"})
    item, err = intel_sentinel.build_confirm_items(
        code=code, name=name or theme_index.instance().name_of(code) or code,
        price=px, theme=str(d.get("theme") or ""), why=str(d.get("why") or "指令台可打"),
        source="盘中指令台", lots=d.get("lots"))
    if err:
        return jsonify({"ok": False, "error": err})
    return jsonify({"ok": True, "item": item,
                    "hint": "已生成待确认买入单，确认台点「买入」写库"})


@app.route("/api/intel")
def api_intel():
    """情报哨兵（2026-12-12）：消息流 / 题材线索 / 关注池 / 今日加速信号。"""
    try:
        return jsonify(intel_sentinel.instance().snapshot(md))
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}",
                        "items": [], "clues": [], "watch": [], "signals": []})


@app.route("/api/intel/watch", methods=["POST"])
def api_intel_watch():
    """手动维护关注池：action=add / remove。"""
    d = request.get_json(silent=True) or {}
    action = d.get("action")
    code = str(d.get("code") or "").strip()
    if not code or action not in ("add", "remove"):
        return jsonify({"ok": False, "error": "参数缺失或 action 非法"})
    try:
        s = intel_sentinel.instance()
        if action == "add":
            ok, msg = s.watch_add(code, str(d.get("name") or ""),
                                  str(d.get("theme") or ""), md)
        else:
            ok, msg = s.watch_remove(code), "已移出关注"
        return jsonify({"ok": bool(ok), "msg": msg})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"})


@app.route("/api/intel/sealed/run", methods=["POST"])
def api_intel_sealed_run():
    """手动触发一次竞价一字/封板扫描（正常情况下 _loop 09:25-09:45 自动跑一次）。

    用于盘中补跑/复盘验证：已封板票 → 涨停价排队单 + 同题材替代观察。
    """
    try:
        intel_sentinel.instance().sealed_tick(md, force=True)
        snap = intel_sentinel.instance().snapshot(md)
        seal = [x for x in (snap.get("signals") or []) if x.get("kind") == "seal"]
        return jsonify({"ok": True, "seal_signals": len(seal),
                        "subs": [w.get("name") for w in (snap.get("watch") or [])
                                 if w.get("state") == "sub"]})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"})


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


@app.route("/api/lhb_track")
def api_lhb_track():
    """游资存续追踪（2026-12-14 新增）：谁还在拿、谁走了、这个人的买点靠不靠谱。

    数据由 lhb_track.py 在 17:35 复盘链里落盘。缺失时返回 ok=False 而不抛错，
    避免没跑龙虎榜的日子整块面板报红。
    """
    p = config.BASE_DIR / "data" / "lhb_track.json"
    if not p.exists():
        return jsonify({"ok": False, "message": "今日尚未生成游资追踪（17:35 复盘后产出）"})
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        d["ok"] = True
        d["stale"] = d.get("date") != datetime.now().strftime("%Y-%m-%d")
        return jsonify(d)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "message": "游资追踪读取失败: %s" % e})


@app.route("/api/auction_live")
def api_auction_live():
    """竞价晋级台（2026-12-14）：昨收封单 TOP10 在 9:15-9:35 的实时晋级研判。

    数据由 auction_watch.py --watch 每 15 秒原子写 data/auction_live.json，
    这里只读不写 —— 复盘看的是「昨天谁封得最死」，这里看的是「今天谁真的晋级」，
    两头接上才算闭环。页面 10 秒轮询一次。
    """
    p = config.BASE_DIR / "data" / "auction_live.json"
    if not p.exists():
        return jsonify({"ok": False, "message": "竞价台尚未启动（9:14 自动开抓，9:35 收工）"})
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        d["ok"] = True
        d["stale"] = d.get("date") != datetime.now().strftime("%Y-%m-%d")
        return jsonify(d)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "message": "竞价台读取失败: %s" % e})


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


def _mark_pending_weak(buy):
    """出单后跌破出单价 2% → 标「已走弱」（2026-12-16 C 项）。

    为什么要在确认台标：09:36–09:43 弹出的 8 单弹出后全部走弱（双杰电气 -4.96%、
    长盈精密 -3.14%），但确认台上那 8 行一直是"建议价 7.86"的样子，看不出已经跌破。
    用户点「买入」那一刻，其实是在买一张已经失效的单。
    """
    if not buy:
        return buy
    px_map = {}
    try:
        with md.lock:
            for r in list(getattr(md, "full_rows", []) or []):
                px_map[str(r.get("code"))] = float(r.get("price") or 0)
    except Exception as e:
        print(f"[confirm] 走弱判定取价失败，跳过标记: {type(e).__name__}: {e}")
        return buy
    if not px_map:
        return buy
    weak = 0
    for it in buy.get("items") or []:
        code = str(it.get("symbol") or "").split(".")[0]
        ref = float(it.get("suggest_price") or 0)
        now = px_map.get(code) or 0.0
        if ref <= 0 or now <= 0:
            continue
        it["now_price"] = round(now, 2)
        it["now_pct"] = round((now / ref - 1) * 100, 2)
        if now <= ref * 0.98:
            it["weak"] = True
            weak += 1
    if weak:
        buy["weak_count"] = weak
    return buy


@app.route("/api/confirm/pending")
def api_confirm_pending():
    """返回今日待处理确认单：{buy: {...}|null, sell: {...}|null, cash: {...}}。
    为兼容可能被内置浏览器缓存的旧前端，存在买入单时同时把其字段平铺到顶层。"""
    try:
        buy = _mark_pending_weak(_read_pending("buy"))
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


@app.route("/api/timeline")
def api_timeline():
    """确认台卡片用：一只票的当日分时 + 5 日线位置（2026-12-16）。

    卡片上只有建议价和建议手数，看不到「现在是往上还是往下、有没有破 5 日线」。
    这个接口把这两件事一次算完给前端画：分时点、均价、昨收、5 日线临界价。
    """
    sym = str(request.args.get("code") or "").strip()
    if not sym:
        return jsonify({"ok": False, "error": "缺少 code"})
    code = sym.split(".")[0]
    if not (code.isdigit() and len(code) == 6):
        return jsonify({"ok": False, "error": "code 必须是 6 位数字或带 .SZ/.SS 后缀"})
    try:
        return jsonify(timeline.build(sym))
    except Exception as e:
        return jsonify({"ok": False, "code": code, "sym": sym,
                        "error": "%s: %s" % (type(e).__name__, e)})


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
                # 2026-12-16：这一行已经被跳过/删掉了，前端还留着旧 DOM 时点「买入」会走到这里。
                # 不是真的错，标 stale 让前端刷新重绘，而不是弹一个吓人的报错。
                return jsonify({"ok": False, "kind": "stale",
                                "error": "这一项已不在这张确认单里（可能刚被跳过），刷新一下再看"})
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
        if not items:
            # 整单全被跳过：文件要收口，否则会留一个 items:[] 的 pending 文件——
            # _read_pending 已忽略它（要求 items 非空），但 15:00 兜底流程还会扫到，
            # 而界面上又表现为"待确认单突然变空"（2026-12-16 用户报的现象）。
            # 语义上这张单已经处理完，直接落 .confirmed.json，与"已写库"同口径不再弹。
            data["status"] = "skipped"
            data["all_skipped_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            dst = f.parent / (f.name[:-5] + ".confirmed.json")
            tmp = f.parent / (f.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(dst)
            if f.exists():
                f.unlink()
            return jsonify({
                "ok": True, "status": "skipped", "remaining": 0, "items": [],
                "all_done": True, "db_written": None,
                "db_message": "整单已全部跳过，不写库", "db_detail": "",
                "date": data.get("date"), "session": data.get("session"),
                "deadline": data.get("deadline"),
            })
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
        # 已知降级单独列出（如当日确认单缺失 → 卖出建议漏执行检测本期不完整）。
        # 混在 suppressed_exceptions 计数里只能看到数字，看不出是哪项能力失效了。
        out["degraded"] = log_util.degraded_state()
    except Exception as e:
        out["degraded"] = {"error": f"{type(e).__name__}: {e}"}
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
    if getattr(config, "ADVISOR_AUTO", False):
        adv.start()   # ADR-0020：盘中自动跑 advisor（窗口不依赖用户打开工作台触发）
    else:
        print("[boot] advisor 盘中线程已关闭（ADVISOR_AUTO=False）：复盘改从 pulse/pwatch 取数")
    if getattr(config, "MULTI_MARKET_ENABLED", True):
        hk.start()
        us.start()
    else:
        print("[boot] 多市场线程已关闭（MULTI_MARKET_ENABLED=False）")
    _rotate_logs()
    if getattr(config, "FUTURES_ENABLED", False):
        fut.start()
        fut_strategy.start()   # M5：期货策略（K线缓存线程）
    else:
        print("[boot] 期货线程已关闭（FUTURES_ENABLED=False）：界面无入口，省 3 个常驻线程")
    threading.Thread(target=_hk_core_worker, name="hk-core", daemon=True).start()
    threading.Thread(target=_auction_worker, name="auction", daemon=True).start()
    _pan_hist_load()
    threading.Thread(target=_pan_sample_worker, name="pan-sample", daemon=True).start()
    threading.Thread(target=_evo_close_worker, name="evo-close", daemon=True).start()
    lk.start()
    if getattr(config, "FUTURES_ENABLED", False):
        fadv.start()   # M6：期货超短顾问（主力探测+实时/分时+快讯线程）
    brank.start()  # M7：板块榜（腾讯官方涨速 → 短线精灵板块/概念涨速事件）
    board_watch.instance().start()  # 2026-12-01：排单打板盯盘线程（无排单时空转，零开销）
    tboard.start()  # M10：细分题材反向索引（缓存命中则跳过，失败降级行业兜底）
    start_strategy()  # 首板雷达 v2：趋势题材 / 昨日涨停基线 / 快讯催化（后台低频）
    bottom_radar.instance().warm()  # 体检剩余项：预热慢接口，首个请求不再阻塞 13s
    pwatch.start() # M9：持仓实时跟踪（交易时段逐帧评估 50 万模拟盘持仓 → 分层建议+异动）
    gjd.start()    # 2026-11-06：GJD 宽基 ETF 资金面（国家队是否放量买入）
    theme_index.instance().start()          # 2026-12-12：题材索引（缓存过期才重建）
    intel_sentinel.instance().start(md)     # 2026-12-12：情报哨兵（消息→关注池→加速→确认单）
    app.run(host=config.HOST, port=config.PORT,
            debug=False, threaded=True, use_reloader=False)
