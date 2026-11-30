#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作台登录与放行判定（完整台公网化专用）。

为什么单独一个模块：app.py 一被 import 就会拉起行情/板块/持仓那一堆后台线程，
测试跑起来要几十秒还联网。这里只放**纯逻辑**——口令哈希、会话签名、限速、
以及最关键的「这个请求该不该放行」——副作用（读写 cookie、渲染页面）留在 app.py。

三个必须搞对的地方（踩过就知道疼）：

1. 隧道/反代会把公网请求伪装成本机。
   cloudflared、nginx 从 127.0.0.1 连进来，remote_addr 全是 127.0.0.1。
   只按 remote_addr 判回环，等于把整个互联网当成"本机直连"放行。
   所以：**只要带了代理头（CF-Connecting-IP / X-Forwarded-For / X-Real-IP），
   一律按远端处理**，IP 取头里第一个。伪造这些头只会让自己更严格，不会绕过。

2. 会话不能有状态。
   单机小系统不引入数据库：cookie 里放 "用户名|过期时间戳" 再附一段 HMAC，
   签名密钥由**口令哈希**派生 —— 换密码的那一刻，所有旧会话自动作废。

3. 登录接口必须限速。
   口令是唯一一道门，暴力破解成本必须抬高：连续失败锁 IP，锁定时长指数退避。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

# ---- 口令哈希 ---------------------------------------------------------------

ALGO = "pbkdf2_sha256"
PBKDF2_ROUNDS = 260_000        # OWASP 2023 对 PBKDF2-HMAC-SHA256 的建议量级


def hash_password(password: str, *, rounds: int = PBKDF2_ROUNDS,
                  salt: str | None = None) -> str:
    """生成 `pbkdf2_sha256$轮数$盐$base64摘要`，可直接写进 secrets.env。"""
    if not password:
        raise ValueError("口令不能为空")
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             salt.encode("utf-8"), rounds)
    return "%s$%d$%s$%s" % (ALGO, rounds, salt,
                            base64.b64encode(dk).decode("ascii"))


def verify_password(password: str, encoded: str) -> bool:
    """常数时间比对；格式不对一律 False（不要抛异常给攻击者看）。"""
    if not password or not encoded:
        return False
    try:
        algo, rounds_s, salt, want = encoded.split("$", 3)
        rounds = int(rounds_s)
    except (ValueError, TypeError):
        return False
    if algo != ALGO or rounds <= 0:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             salt.encode("utf-8"), rounds)
    return hmac.compare_digest(base64.b64encode(dk).decode("ascii"), want)


# ---- 会话 -------------------------------------------------------------------

SESSION_TTL = 7 * 24 * 3600     # 7 天
COOKIE_SESSION = "wb_sess"


def _sign_key(encoded_hash: str) -> bytes:
    return hashlib.sha256(("wb-session-v1|" + encoded_hash).encode("utf-8")).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def make_session(user: str, encoded_hash: str, *, ttl: int = SESSION_TTL,
                 now: int | None = None) -> str:
    """`base64(user|exp).hmac` —— 无状态，不落盘。"""
    now = int(time.time() if now is None else now)
    payload = "%s|%d" % (user, now + ttl)
    mac = hmac.new(_sign_key(encoded_hash), payload.encode("utf-8"),
                   hashlib.sha256).digest()
    return _b64e(payload.encode("utf-8")) + "." + _b64e(mac)


def check_session(token: str, encoded_hash: str, *, now: int | None = None) -> str | None:
    """校验通过返回用户名，否则 None。签名、过期、格式任一不过都算无效。"""
    if not token or "." not in token or not encoded_hash:
        return None
    body, sig = token.rsplit(".", 1)
    try:
        payload = _b64d(body).decode("utf-8")
        got_sig = _b64d(sig)
    except (ValueError, UnicodeDecodeError):
        return None
    want_sig = hmac.new(_sign_key(encoded_hash), payload.encode("utf-8"),
                        hashlib.sha256).digest()
    if not hmac.compare_digest(got_sig, want_sig):
        return None
    try:
        user, exp_s = payload.rsplit("|", 1)
        exp = int(exp_s)
    except ValueError:
        return None
    if exp < int(time.time() if now is None else now):
        return None
    return user


# ---- 谁在访问 ---------------------------------------------------------------

LOOPBACK_PREFIXES = ("127.0.0.1", "::1", "localhost")
PROXY_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip")


def is_loopback(addr: str) -> bool:
    return bool(addr) and addr.startswith(LOOPBACK_PREFIXES)


def client_ip(remote_addr: str, headers) -> tuple[str, bool]:
    """返回 (客户端 IP, 是否经由代理)。

    带代理头 → 视为远端（哪怕 remote_addr 是 127.0.0.1）。这是整层安全的关键：
    隧道会把全网流量都送成本机连接。
    """
    lower = {}
    try:
        lower = {str(k).lower(): str(v) for k, v in headers.items()}
    except AttributeError:
        # 传进来的不是 headers 映射（测试里偶尔给 dict 的子类）→ 当没有代理头
        return (remote_addr or ""), False
    for name in PROXY_HEADERS:
        val = lower.get(name)
        if val:
            return val.split(",")[0].strip(), True
    return (remote_addr or ""), False


def via_https(headers) -> bool:
    """是否已经跑在 HTTPS 后面（决定 cookie 要不要带 Secure）。"""
    try:
        lower = {str(k).lower(): str(v) for k, v in headers.items()}
    except AttributeError:
        return False
    proto = lower.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto:
        return proto == "https"
    return lower.get("cf-visitor", "").find('"scheme":"https"') >= 0


# ---- 放行判定 ---------------------------------------------------------------

ALLOW = "allow"
DENY_401 = "deny_401"          # 接口：未登录
TO_LOGIN = "to_login"          # 页面：跳登录
NEED_KEY = "need_key"          # 没配口令：回落到 ?k=访问密钥


def decide(*, path: str, trusted_local: bool, auth_enabled: bool,
           has_session: bool, has_key: bool, is_api: bool) -> str:
    """纯函数，好测。顺序就是安全边界，不要随意调换。"""
    if trusted_local:                       # 本机直连（无代理头）—— 运维不用登
        return ALLOW
    if path.startswith("/static/") or path in ("/login", "/api/login",
                                               "/favicon.ico", "/healthz"):
        return ALLOW
    if has_session or has_key:
        return ALLOW
    if not auth_enabled:
        return NEED_KEY
    return DENY_401 if is_api else TO_LOGIN


# ---- 登录限速 ---------------------------------------------------------------


class LoginThrottle:
    """按 IP 记失败次数，锁定时长指数退避。进程内即可——单实例部署够用。"""

    def __init__(self, limit: int = 5, base_delay: int = 30, max_delay: int = 900):
        self.limit = limit
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._state: dict[str, dict] = {}

    def retry_after(self, ip: str, *, now: float | None = None) -> int:
        """还需要等多少秒；0 = 可以试。"""
        now = time.time() if now is None else now
        s = self._state.get(ip)
        if not s or not s.get("locked_until"):
            return 0
        left = int(s["locked_until"] - now)
        return left if left > 0 else 0

    def note_failure(self, ip: str, *, now: float | None = None) -> int:
        """记一次失败，返回本次需要锁多少秒（0 = 还没触发锁定）。"""
        now = time.time() if now is None else now
        s = self._state.setdefault(ip, {"fails": 0, "locked_until": 0.0})
        s["fails"] = int(s["fails"]) + 1
        if s["fails"] < self.limit:
            return 0
        over = s["fails"] - self.limit
        delay = min(self.base_delay * (2 ** over), self.max_delay)
        s["locked_until"] = now + delay
        return int(delay)

    def reset(self, ip: str) -> None:
        self._state.pop(ip, None)

    def prune(self, *, now: float | None = None, keep: int = 5000) -> None:
        """表太长了就清掉早就解锁的，防止被人用海量源 IP 撑爆内存。"""
        if len(self._state) <= keep:
            return
        now = time.time() if now is None else now
        for ip in [k for k, v in self._state.items()
                   if v.get("locked_until", 0) < now - 3600]:
            self._state.pop(ip, None)
