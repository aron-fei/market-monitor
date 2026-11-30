# 安全说明

## 默认姿态：只绑回环，且默认不信任任何外部请求

工作台是一个**单实例个人工具**：接口能读模拟盘账本、能触发"确认买入/卖出"。
所以默认 `WORKBENCH_HOST=127.0.0.1`，只有本机能访问。

**不要把默认配置直接暴露到公网。** 要公开访问，两种方式二选一：

### 方式一：完整台 + 登录（功能全开）

```bash
python3 scripts/set_workbench_password.py      # 交互设口令，写 config/secrets.env（600）
```

`WORKBENCH_PASSWORD_HASH` 一旦配置，访问就分三类：

| 来源 | 结果 |
| --- | --- |
| 本机直连（无任何代理头） | 直接放行，不用登录 |
| 公网/隧道来的页面请求 | 302 → `/login` |
| 公网/隧道来的 `/api/*` | 401 `{"need_login": true}` |

登录成功后拿到 `wb_sess` cookie（`HttpOnly` + `SameSite=Strict`，HTTPS 下自动加 `Secure`，
有效期 7 天）。会话是"用户名|过期时间 + HMAC"的无状态令牌，签名密钥**由口令哈希派生** ——
换口令等于一键踢掉所有人。

### 方式二：只读演示（给看不给动）

```bash
# config/local.env
PUBLIC_MODE=1
```

放行只读 GET；拒绝一切非 GET；拒绝 `/api/confirm/*`、`/api/portfolio`、`/api/watchlist`、
`/api/review_deep` 等会改状态的接口；拒绝带 `archive/force/apply/sell/buy` 等写参数的请求。
详见 `app.py` 的 `_public_readonly_block()`。两种模式同时开时只读优先。

## 已实现的安全边界

| 边界 | 实现 | 位置 |
| --- | --- | --- |
| 隧道不能伪装成本机 | 带 `CF-Connecting-IP`/`X-Forwarded-For`/`X-Real-IP` 一律按远端处理 | `workbench_auth.client_ip()` |
| 口令不落盘 | PBKDF2-HMAC-SHA256，26 万轮，随机盐，常数时间比对 | `workbench_auth.hash_password()` |
| 会话不可伪造 | HMAC-SHA256 签名，密钥由口令哈希派生；篡改载荷/签名一律无效 | `workbench_auth.make_session/check_session()` |
| 暴力破解 | 按 IP 计失败次数，5 次后锁定，30s 起指数退避上限 15min | `workbench_auth.LoginThrottle` |
| CSRF | session cookie `SameSite=Strict` + 非本机写请求校验 `Origin/Referer` 同源 | `app.py access_gate()` |
| 点击劫持 / 嗅探 / 泄露 Referer | `X-Frame-Options: SAMEORIGIN`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer` | `app.py no_cache()` |
| 随机猝死 | V8（py_mini_racer）并发建上下文必 fatal，已用进程级 RLock 串行化 | `v8_guard.py` |

## 访问密钥（旧方式，保留兼容）

没配口令时，非本机访问需要密钥：首次访问 `http://<ip>:8765/?k=<key>`，之后种 30 天 cookie。
密钥自动生成在 `data/access_key.json`，也可用 `WORKBENCH_KEY` 指定。

- `data/access_key.json` **已 gitignore**，不要提交、不要贴到截图里
- 403 页面**不会回显密钥**（体检 P0-1 修过，别再改回去）

## 还没做到的（别高估这层防护）

- **单账号、无角色**：登录后能做本机能做的一切，包括确认买卖
- **无操作审计表**：谁在什么时候点了什么，日志里只有请求行
- **无 2FA**：口令泄露即失守 → 公网部署建议叠 Cloudflare Access（免费，邮箱 OTP）
- **限速在进程内存**：重启归零，多副本部署各算各的；被大量源 IP 撞口令时靠反代层限流兜底

## 报告漏洞

请用仓库的 **GitHub Security Advisory**（Security → Report a vulnerability）私下报告，
不要开公开 issue。请附：复现步骤、影响范围、你的环境（OS / Python 版本）。

确认后修复并在 CHANGELOG 里致谢（除非你要求匿名）。

## 不在范围内

- 你本机的 `config/local.env`、`config/secrets.env`、`reports/` 内容泄露（这些本来就不该进版本控制）
- 行情数据源本身的错误与延迟
- 你自行关闭 `PUBLIC_MODE`、也不设口令，然后被公网写入账本 —— 这是配置问题，不是漏洞
