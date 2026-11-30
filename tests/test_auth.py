# -*- coding: utf-8 -*-
"""登录层单测。

只测 workbench_auth 的纯逻辑，不 import app（那会拉起行情线程、要联网）。
重点覆盖三件要命的事：
  1. 口令哈希可验证、错误口令不通过、格式损坏不炸；
  2. 会话签名不可伪造、过期失效、换口令后旧会话全废；
  3. 隧道把公网流量伪装成 127.0.0.1 时，绝不能被判成本机直连。
"""
import time

import workbench_auth as wa


# ---- 口令 -------------------------------------------------------------------

def test_hash_and_verify_roundtrip():
    h = wa.hash_password("correct horse battery", rounds=1000)
    assert h.startswith("pbkdf2_sha256$1000$")
    assert wa.verify_password("correct horse battery", h)
    assert not wa.verify_password("wrong", h)
    assert not wa.verify_password("", h)


def test_hash_is_salted():
    a = wa.hash_password("same", rounds=1000)
    b = wa.hash_password("same", rounds=1000)
    assert a != b, "同口令两次哈希必须不同（盐）"
    assert wa.verify_password("same", a) and wa.verify_password("same", b)


def test_verify_survives_garbage():
    for bad in ("", "not-a-hash", "md5$1$x$y", "pbkdf2_sha256$abc$x$y", None):
        assert wa.verify_password("pwd", bad) is False


def test_empty_password_rejected():
    for bad in ("", None):
        try:
            wa.hash_password(bad)
        except ValueError:
            continue
        raise AssertionError("空口令应拒绝")


# ---- 会话 -------------------------------------------------------------------

def test_session_roundtrip():
    h = wa.hash_password("pwd-123456", rounds=1000)
    tok = wa.make_session("admin", h)
    assert wa.check_session(tok, h) == "admin"


def test_session_rejects_tamper():
    h = wa.hash_password("pwd-123456", rounds=1000)
    tok = wa.make_session("admin", h)
    body, sig = tok.rsplit(".", 1)
    # 改成别的用户 → 签名对不上
    forged = wa._b64e(b"root|%d" % (int(time.time()) + 3600)) + "." + sig
    assert wa.check_session(forged, h) is None
    # 动一个字符的签名
    assert wa.check_session(body + "." + ("A" if sig[0] != "A" else "B") + sig[1:], h) is None
    assert wa.check_session("", h) is None
    assert wa.check_session("garbage", h) is None


def test_session_expires():
    h = wa.hash_password("pwd-123456", rounds=1000)
    tok = wa.make_session("admin", h, ttl=60, now=1000)
    assert wa.check_session(tok, h, now=1030) == "admin"
    assert wa.check_session(tok, h, now=1061) is None


def test_changing_password_kills_sessions():
    old = wa.hash_password("old-password", rounds=1000)
    tok = wa.make_session("admin", old)
    new = wa.hash_password("new-password", rounds=1000)
    assert wa.check_session(tok, new) is None, "换口令后旧会话必须立刻失效"


# ---- 客户端识别（最关键的一条）----------------------------------------------

def test_proxy_headers_never_count_as_loopback():
    # cloudflared / nginx 从 127.0.0.1 打进来，但带着真实客户端 IP 头
    ip, via = wa.client_ip("127.0.0.1", {"CF-Connecting-IP": "203.0.113.9"})
    assert via is True and ip == "203.0.113.9"
    assert not wa.is_loopback(ip)

    ip, via = wa.client_ip("127.0.0.1", {"X-Forwarded-For": "198.51.100.7, 10.0.0.1"})
    assert via is True and ip == "198.51.100.7"

    # 直接本机 curl，没有任何代理头 → 才算本机
    ip, via = wa.client_ip("127.0.0.1", {})
    assert via is False and wa.is_loopback(ip)


def test_https_detection():
    assert wa.via_https({"X-Forwarded-Proto": "https"}) is True
    assert wa.via_https({"X-Forwarded-Proto": "http"}) is False
    assert wa.via_https({"CF-Visitor": '{"scheme":"https"}'}) is True
    assert wa.via_https({}) is False


# ---- 放行判定 ---------------------------------------------------------------

def test_local_direct_always_allowed():
    assert wa.decide(path="/api/confirm/buy", trusted_local=True, auth_enabled=True,
                     has_session=False, has_key=False, is_api=True) == wa.ALLOW


def test_remote_without_session_needs_login():
    kw = dict(trusted_local=False, auth_enabled=True, has_session=False,
              has_key=False)
    assert wa.decide(path="/", is_api=False, **kw) == wa.TO_LOGIN
    assert wa.decide(path="/api/dashboard", is_api=True, **kw) == wa.DENY_401
    # 危险接口同样挡住——登录之后才谈得上能不能点
    assert wa.decide(path="/api/confirm/buy", is_api=True, **kw) == wa.DENY_401


def test_login_page_and_static_open():
    kw = dict(trusted_local=False, auth_enabled=True, has_session=False,
              has_key=False, is_api=False)
    assert wa.decide(path="/login", **kw) == wa.ALLOW
    assert wa.decide(path="/static/app.css", **kw) == wa.ALLOW
    kw_api = dict(kw, is_api=True)
    assert wa.decide(path="/api/login", **kw_api) == wa.ALLOW


def test_session_or_key_grants_access():
    kw = dict(trusted_local=False, auth_enabled=True, is_api=True)
    assert wa.decide(path="/api/dashboard", has_session=True, has_key=False, **kw) == wa.ALLOW
    assert wa.decide(path="/api/dashboard", has_session=False, has_key=True, **kw) == wa.ALLOW


def test_no_password_falls_back_to_key():
    kw = dict(trusted_local=False, auth_enabled=False, has_session=False,
              has_key=False, is_api=True)
    assert wa.decide(path="/api/dashboard", **kw) == wa.NEED_KEY


# ---- 限速 -------------------------------------------------------------------

def test_throttle_locks_after_limit():
    t = wa.LoginThrottle(limit=3, base_delay=60, max_delay=600)
    assert t.retry_after("1.2.3.4", now=0) == 0
    t.note_failure("1.2.3.4", now=0)
    t.note_failure("1.2.3.4", now=0)
    assert t.retry_after("1.2.3.4", now=0) == 0, "未到阈值不该锁"
    assert t.note_failure("1.2.3.4", now=0) == 60
    assert t.retry_after("1.2.3.4", now=10) == 50
    assert t.retry_after("1.2.3.4", now=61) == 0


def test_throttle_backoff_grows_and_caps():
    t = wa.LoginThrottle(limit=1, base_delay=60, max_delay=600)
    assert t.note_failure("ip", now=0) == 60      # 第 1 次超限
    assert t.note_failure("ip", now=0) == 120     # 翻倍
    for _ in range(10):
        last = t.note_failure("ip", now=0)
    assert last == 600, "退避必须封顶"


def test_throttle_reset_and_isolation():
    t = wa.LoginThrottle(limit=1, base_delay=60)
    t.note_failure("a", now=0)
    assert t.retry_after("a", now=1) > 0
    assert t.retry_after("b", now=1) == 0, "不同 IP 互不影响"
    t.reset("a")
    assert t.retry_after("a", now=1) == 0
